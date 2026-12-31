"""The marketplace adapter interface (spec L6516-6538, L10529-10533; invariant 4; S14b T10, S20 T1).

Marketplace logic lives only in adapters: each takes the canonical listing and answers per field.
An adapter owns its auth, rate limits, idempotency and error mapping, and returns a
`ListingResult` from every listing call: never a bool. A partial result keeps each failed field's
raw marketplace code and text (`ErrorItem.raw_code`, `message`).

- `AdapterListing`: what a listing call carries: the canonical listing, its seller SKU, the
  idempotency key and attempt (1-3, passed in, never incremented here), the items it publishes
  (one standalone, or a parent then its children: a family is one unit, ADR-0007 §3; or the
  children only for a marketplace with no parent row, S22 C9), the
  neutral variation theme, the pinned category template and the image locators.
- `AdapterItem`: one marketplace item of a listing (`standalone|parent|child`); a child may
  carry its colourway key and colour SKU (S22 C1).
- `AdapterTemplate`: the pinned template with its adapter-only columns (`product_type`).
- `AdapterPreview`: what `preview()` would send, per item, plus the mapping report; network-free.
- Ports the adapter is built with: `TokenSource`, `OutboundLimiter`, `RawResponseSink`.
- `AdapterError` and its subclasses carry the one `ErrorReport` and the items applied before the
  failure (`completed`); their text is the class name only, so no marketplace text, token or
  value reaches a log line or a Sentry event through `str(exc)`.
- `submitted_fields(listing)`: the field paths one submission answers for, each a legal
  `FieldResult` path (`images[<i>]`, `keywords.<list>`; never the rule-only `images`).
- SI2: `SellerFacts` are the seller's own factual values one item sends (price, MRP, currency,
  country, manufacturer, composition), keyed by product id in `AdapterListing.unit_facts`; they
  are reported at `facts.<key>` (`fact_paths`). `composition_text`, `money`, `locator_ok` and
  `nearest_values` are the pure helpers both adapters share. `party_secrets(listing)` lists the
  manufacturer and packer strings an issue text must never carry, and `issue_text` replaces any
  issue on an attribute that carries one of them with a fixed text (DPDP, `db/models/facts.py:88`).
- SI8: `SellerFacts` also carry the style-owned identity facts (`brand_name`, `gender`,
  `style_number`; `STYLE_FACT_KEYS`), reported at `facts.<key>` for every role. `unit_images`
  is the one rule for which version images an item sends: a colour child sends its own
  colourway's images (main first), then the style-level images, never another colourway's.
- `SellerFacts` also carry the packed box (`package_*`, cm and g). Each adapter decides whether
  it sends them: Amazon does on sellable items, Flipkart never in v1.
- Week 1 item 6 (DOC 2.11; design section 6): the contract gains four concrete methods, each with
  a typed, fail-closed default, so an adapter without a V2 read is never a crash:
  `capabilities(source)` (the `marketplace_capabilities` matrix, a missing cell unsupported),
  `read_snapshot(seller_sku)` (a `SnapshotResult`: the neutral snapshot with its per-field digests
  and normalised errors, or `not_found`, `unsupported`, `unavailable`), `validate(item)` (a
  `MarketplaceValidation` around the contract's `FixCheck` for the `marketplace` step: the local
  mapping and schema check, then the marketplace's dry run where it has one) and
  `normalise_error(raw)` (the contract's `NormalisedError`; the default maps nothing, so every
  issue is `unknown` for staff; Amazon, Flipkart and the fake map through their error map).
- v2-6 W3CA-20: three market reads, each a concrete GET-only method taking the marketplace's
  `capabilities` matrix (required, as `validate`) and answering a neutral `MarketRead`:
  `read_catalog_item(asin)` and `search_comparables(keywords)` need the `catalog_search` cell,
  `read_competitive_pricing(asins)` the `read_offer` cell. `market_gate(marketplace,
  capabilities, capability)` (the method form `self.market_gate(capabilities, capability)`)
  decides before any call: a matrix of another marketplace or an unusable cell answers
  `marketplace_access_pending` (access `role_pending`) or `marketplace_unsupported`. The default
  (Flipkart, the fake, any staged marketplace) reads nothing and answers that gate's reason, or
  `marketplace_unsupported` when the cell says usable but the adapter has no such read.
"""

from __future__ import annotations

import difflib
import functools
import math
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Literal,
    Protocol,
    get_args,
    runtime_checkable,
)
from uuid import UUID

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorClass, ImageSlot, Marketplace, RetryClass, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import FixCheck, FixCheckOutcome
from mkos_schemas.jobs import CategoryTemplate
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.marketplace_config import Capability, NormalisedError
from mkos_schemas.paths import is_valid_field_path
from mkos_schemas.publish import ItemResult, ListingResult
from pydantic import SecretStr

from app.adapters.capabilities import CapabilityMatrix, CapabilitySource, read_capabilities
from app.adapters.error_map import adapter_source
from app.adapters.market import CatalogItemRead, MarketRead, MarketReadReason, PriceRead
from app.adapters.snapshots import (
    CatalogExport,
    ExportStatus,
    ListingsBatch,
    ReadBudget,
    SnapshotRead,
    field_digests,
)
from app.core.redaction import REDACTED

if TYPE_CHECKING:
    from app.adapters.family import Plan, Steps

ItemRole = Literal["standalone", "parent", "child"]
ITEM_ROLES: Final = frozenset(get_args(ItemRole))
MAX_ATTEMPTS: Final = 3
DIGEST_BYTES: Final = 32
_EMPTY: Final[Mapping[Any, Any]] = MappingProxyType({})
FACT_SPEC_KEYS: Final = ("country_of_origin", "fiber_composition", "manufacturer")
"""The seller facts an adapter maps through the template spec of the same canonical key."""
COMPLIANCE_FACT_KEYS: Final = ("hsn_code", "packer")
"""The seller facts an adapter sends only where the marketplace's stored definition has a field."""
STYLE_FACT_KEYS: Final = ("brand_name", "gender", "style_number")
"""SI8: the style-owned identity facts every item answers for at `facts.<key>` (a child's are
always its style's, `ck_products_style_owned`)."""
PRICE_PATHS: Final = ("facts.mrp", "facts.selling_price")
# Client item 15: the packed box, answered for by every sellable item (`fact_paths`) so a live
# listing's update scope carries it; an adapter that does not send it reports it skipped.
PACKAGE_PATHS: Final = ("facts.package_dimensions", "facts.package_weight")
_CENT: Final = Decimal("0.01")
_HUNDRED: Final = Decimal(100)
# scheme :// authority rest (adapters import no URL or socket library, `test_fake_adapter`)
_URL: Final = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)(.*)", re.DOTALL)
_PORT: Final = re.compile(r":[0-9]*$")


@dataclass(frozen=True)
class SellerFacts:
    """The seller's own factual values one item sends (SI2 design 2.1). Money is quantized to
    0.01. `__repr__` leaves out the party addresses (DPDP, `db/models/facts.py:88`)."""

    mrp: Decimal | None = None
    selling_price: Decimal | None = None
    currency: str | None = None
    country_of_origin: str | None = None
    manufacturer_name: str | None = None
    manufacturer_address: str | None = field(default=None, repr=False)
    fiber_composition_text: str | None = None
    fiber_composition_parts: object | None = None
    brand_name: str | None = None
    """SI8: the effective brand (own, style, brand profile, tenant name)."""
    gender: str | None = None
    """SI8: the audience (`products.gender`, style-owned)."""
    style_number: str | None = None
    """SI8: the style number (style-owned)."""
    # SI5 B1: the item's barcode (`products.identifier_*`), or the seller's GTIN exemption
    identifier_type: str | None = None
    identifier_value: str | None = None
    identifier_exempt: bool = False
    # The packed box as shipped (`products.package_*`, a variant's own else its style's): the
    # three sides in cm, all or none (`ck_products_dims_all_or_none`), and the weight in grams.
    package_length_cm: Decimal | None = None
    package_breadth_cm: Decimal | None = None
    package_height_cm: Decimal | None = None
    package_weight_g: int | None = None
    # Client item 15 bullet 1 (12 Nov): the product itself, beside the packed box. The sides come
    # from the `product_dimensions` fact when it is written as `item_dimensions_text` (else None:
    # a free-text value still travels as the template maps it); the weight is
    # `products.product_weight_g` (own, else the style's).
    item_length_cm: Decimal | None = None
    item_breadth_cm: Decimal | None = None
    item_height_cm: Decimal | None = None
    product_weight_g: int | None = None
    # Client item 8 bullet 5 (12 Nov): this item's size and its row of the style's saved size chart
    # (`size_measurements`, matched by size label ignoring case and spaces): the unit (`cm`/`in`),
    # the basis (`garment`/`body`) and measurement -> value. Empty with no chart or no row.
    size: str | None = None
    size_chart_unit: str | None = None
    size_chart_basis: str | None = None
    size_measures: Mapping[str, Decimal] = field(default_factory=lambda: _EMPTY)
    # The seller's own HSN code and packer, never the suggested heading and never the manufacturer
    # in the packer's place (`COMPLIANCE_FACT_KEYS`).
    hsn_code: str | None = None
    packer_name: str | None = None
    packer_address: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AdapterItem:
    product_id: UUID
    seller_sku: str
    item_role: ItemRole
    variant_attributes: Mapping[str, str] = field(default_factory=lambda: _EMPTY)
    colour_key: str | None = None
    """The child's colourway key (`product_colourways.colour_key`, S22 C1); None otherwise."""
    colour_sku: str | None = None
    """The colourway's seller colour SKU, when the seller gave one (S22 C1)."""

    def __post_init__(self) -> None:
        if self.item_role not in ITEM_ROLES:
            raise ValueError("item_role must be standalone, parent or child")
        if not isinstance(self.seller_sku, str) or not self.seller_sku.strip():
            raise ValueError("seller_sku must be a non-blank string")
        object.__setattr__(
            self, "variant_attributes", MappingProxyType(dict(self.variant_attributes))
        )


@dataclass(frozen=True)
class PrecheckResult:
    """SI13: what one catalog and restriction pre-check found: the issue items, the (sku, asin)
    pairs the marketplace already lists under the seller's brand, and the SKUs whose check failed
    (never blocking)."""

    items: tuple[ErrorItem, ...] = ()
    matched: tuple[tuple[str, str], ...] = ()
    failed: tuple[str, ...] = ()
    checked: int = 0
    """How many units were searched."""
    scope: tuple[str, ...] = ()
    """The identifier paths of the units checked with an answer, so the next check closes a row
    it no longer finds; a unit whose check failed keeps its rows."""


@dataclass(frozen=True)
class AdapterTemplate:
    """The listing version's pinned template. `product_type` NULL means the category is not
    mapped for this marketplace."""

    product_type: str | None
    external_category_id: str | None
    template: CategoryTemplate


@dataclass(frozen=True)
class ProductTypeSchema:
    """The current Amazon Product Type Definition a listing is checked against (DW2). A light row:
    it never holds the schema JSON (C6). `validator` is an opaque handle set only by
    `app.adapters.amazon.schema_check.prepare()`; None means not prepared (the check then fails
    closed with one `SCHEMA_INVALID`)."""

    definition_id: UUID
    product_type: str
    product_type_version: str
    requirements: str
    enforced: bool
    """`requirementsEnforced == "ENFORCED"`: a missing required attribute is then an error."""
    digest: bytes
    """sha256 of the canonical schema JSON, 32 bytes: the validator cache key."""
    validator: object | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.product_type, str) or not self.product_type.strip():
            raise ValueError("product_type must be a non-blank string")
        if not isinstance(self.product_type_version, str) or not self.product_type_version.strip():
            raise ValueError("product_type_version must be a non-blank string")
        if not isinstance(self.digest, bytes) or len(self.digest) != DIGEST_BYTES:
            raise ValueError("digest must be 32 bytes")


@dataclass(frozen=True)
class PreviewItem:
    """One item `preview()` would send (the wire `PreviewItem` once the contract has it)."""

    product_id: UUID
    seller_sku: str
    item_role: ItemRole
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class AdapterPreview:
    product_type: str | None
    items: tuple[PreviewItem, ...]
    report: ErrorReport


@dataclass(frozen=True)
class AdapterRepair:
    """SI11 (ADR-0028): one stored adapter-side repair of one marketplace attribute. The adapter
    applies it to a unit only while `sha256` of that unit's source value at `field_path` still
    equals `source_digest` (the seller has not changed it since); `value` None drops the
    attribute (`drop_locked`). `seller_sku` None means every unit of the listing."""

    id: UUID
    field_path: str
    attribute: str
    rule: str
    source_digest: bytes
    to_digest: bytes
    value: tuple[Mapping[str, Any], ...] | None
    seller_sku: str | None = None


@dataclass(frozen=True)
class Held:
    """What a change of one item leaves as the marketplace has it (`amazon.held`)."""

    names: frozenset[str] = frozenset()
    """The marketplace's attributes that are not in the request."""
    paths: frozenset[str] = frozenset()
    """The field paths the request says nothing about: no row and no closed issue for them."""
    beside: Mapping[str, Decimal] = field(default_factory=lambda: _EMPTY)
    """Price path -> the marketplace's own amount, which goes beside the one that changed."""


@dataclass(frozen=True)
class AdapterListing:
    listing_id: UUID
    seller_sku: str
    idempotency_key: str
    listing: CanonicalListing
    items: tuple[AdapterItem, ...] = ()
    variation_theme: str | None = None
    template: AdapterTemplate | None = None
    attempt: int = 1
    image_refs: Mapping[UUID, str] = field(default_factory=lambda: _EMPTY)
    colour_image_ids: Mapping[str, tuple[UUID, ...]] = field(default_factory=lambda: _EMPTY)
    """colour_key -> the ids of that colourway's images found in the version (S22 C1; SI8
    CP-D6); `unit_images` sends each child its own colour's images plus the style-level ones."""
    product_type_schema: ProductTypeSchema | None = None
    """DW2: the stored Amazon definition to check each item against; None = no check (AC10).
    SI2: the `LISTING` definition, for sellable items (standalone, child)."""
    unit_facts: Mapping[UUID, SellerFacts] = field(default_factory=lambda: _EMPTY)
    """SI2: product id -> the seller facts that item sends; a unit with none fails closed."""
    parent_type_schema: ProductTypeSchema | None = None
    """SI2: the `LISTING_PRODUCT_ONLY` definition, for a family's parent; None = no check."""
    allow_http_images: bool = False
    """SI2: let an `http://` image locator through (APP_ENV=local only; the caller sets it)."""
    live: bool = False
    """SI9 B4 with SI5 CP-D14: the listing has a published version, so its next full send is an
    update; a preview or check of it does not refuse an item with no barcode (an update never
    does), so the pre-approval check agrees with what publish will send."""
    repairs: tuple[AdapterRepair, ...] = ()
    """SI11: the listing's live adapter-side repairs (`listing_repairs`), applied while their
    source value is unchanged; a stale one is reported, never applied."""
    current_template: CategoryTemplate | None = None
    """Prod feedback 18 Nov: the category's current template when the version pinned an older
    one, read only to place a marketplace issue on an attribute the pinned template does not map
    (so the seller can answer it); never used to build a payload."""
    held: Mapping[str, Held] = field(default_factory=lambda: _EMPTY)
    """Seller SKU -> what a change of it leaves out; empty for every other send."""

    def __post_init__(self) -> None:
        attempt = self.attempt
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise ValueError("attempt must be an int from 1 to 3")
        if not 1 <= attempt <= MAX_ATTEMPTS:
            raise ValueError("attempt must be an int from 1 to 3")
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "image_refs", MappingProxyType(dict(self.image_refs)))
        object.__setattr__(
            self,
            "colour_image_ids",
            MappingProxyType({k: tuple(v) for k, v in self.colour_image_ids.items()}),
        )
        object.__setattr__(self, "unit_facts", MappingProxyType(dict(self.unit_facts)))
        object.__setattr__(self, "repairs", tuple(self.repairs))
        _check_items(self.seller_sku, self.items)

    def units(self) -> tuple[AdapterItem, ...]:
        """The items this listing publishes: its own, or one standalone item of `seller_sku`."""
        if self.items:
            return self.items
        return (AdapterItem(self.listing.product_id, self.seller_sku, "standalone"),)

    @property
    def is_family(self) -> bool:
        return any(i.item_role == "parent" for i in self.items)

    @property
    def is_parentless_family(self) -> bool:
        """Children only, no parent row: a marketplace whose families have no parent item
        (Flipkart, S22 C9; `registry.family_has_parent`)."""
        return bool(self.items) and all(i.item_role == "child" for i in self.items)


def _check_items(seller_sku: str, items: tuple[AdapterItem, ...]) -> None:
    if not items:
        return
    skus = [i.seller_sku for i in items]
    if len(set(skus)) != len(skus):
        raise ValueError("duplicate seller_sku in items")
    roles = [i.item_role for i in items]
    if "standalone" in roles:
        if len(items) != 1 or items[0].seller_sku != seller_sku:
            raise ValueError("a standalone listing has exactly one item, its own seller_sku")
        return
    if all(role == "child" for role in roles):
        return  # a parentless family (S22 C9): the children only, the style SKU stays the key
    if roles[0] != "parent" or items[0].seller_sku != seller_sku:
        raise ValueError("a family's first item is the parent, with the listing's seller_sku")
    if roles.count("parent") != 1:
        raise ValueError("a family has exactly one parent")


@dataclass(frozen=True)
class PerformanceDay:
    date: date
    impressions: int
    clicks: int
    orders: int
    returns: int
    revenue: Decimal | None


# ---- ports ----


class TokenSource(Protocol):
    """The marketplace access token for one account. `refresh()` forces one refresh."""

    async def get(self) -> SecretStr: ...

    async def refresh(self) -> SecretStr: ...


class OutboundLimiter(Protocol):
    """Admits one call of `operation`; returns the admitted window start (epoch seconds)."""

    async def acquire(self, operation: str) -> float: ...


class RawResponseSink(Protocol):
    """Keeps a raw marketplace body (S21 stores it; S20 passes `NullSink`)."""

    def put(self, seller_sku: str, operation: str, body: bytes) -> None: ...


class NullSink:
    def put(self, seller_sku: str, operation: str, body: bytes) -> None:
        return None


# ---- outcomes ----


class ListingNotFound(Exception):  # noqa: N818 - the plan's name (S14b T10)
    """The marketplace holds no listing for this seller SKU."""


class AdapterError(Exception):
    """A marketplace call failed as a whole. `report` is the one ErrorReport; `completed` holds
    the items the marketplace applied before the failure. `str()` is the class name only."""

    def __init__(self, report: ErrorReport, completed: Sequence[ItemResult] = ()) -> None:
        super().__init__()
        self.report = report
        self.completed: tuple[ItemResult, ...] = tuple(completed)

    def __str__(self) -> str:
        return type(self).__name__

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class RateLimited(AdapterError):  # noqa: N818 - the plan's name (S20 C2)
    """429 past the retry budget, or the outbound limiter never admitted the call."""


class AuthExpired(AdapterError):  # noqa: N818 - the plan's name (S20 C2)
    """The token was refused after the one forced refresh, or the refresh was refused."""


class PermissionDenied(AdapterError):  # noqa: N818 - the plan's name (S20 C2)
    """403 with a fresh token: the seller did not grant the needed role."""


class MarketplaceUnavailable(AdapterError):  # noqa: N818 - the plan's name (S20 C2)
    """Definitive: nothing was sent or nothing was applied (connect error, a failed GET)."""


class CatalogItemNotFound(MarketplaceUnavailable):
    """v2-6 W3CA-26: the marketplace answered that the catalog item does not exist (Amazon's 404
    on getCatalogItem). Still a `MarketplaceUnavailable`, so every older caller is unchanged; the
    competitor refresh tells it from an outage and stores a set that says the anchor is gone
    instead of retrying."""


class MarketplaceDisabled(AdapterError):  # noqa: N818 - the plan's name (S22 C4)
    """The marketplace is switched off here (`FLIPKART_ENABLED=false`): nothing was unsealed or
    sent. The report is the 501 NOT_IMPLEMENTED refusal (source `system`)."""


class PublishingPaused(MarketplaceDisabled):
    """The publish kill switch is off (`AMAZON_PUBLISH_ENABLED=false`): a write call was refused
    before the limiter, the token or the network, so nothing was sent. The report is the 501
    NOT_IMPLEMENTED pause (`app.core.flags.publishing_paused_report`)."""


class MarketplaceAmbiguous(AdapterError):  # noqa: N818 - the plan's name (S20 C2)
    """A write was sent and its outcome is unknown (5xx, timeout, a body we cannot read):
    read the listing before any retry (DATABASE.md:871)."""


# ---- helpers ----

RETRY_AFTER_HEADER: Final = "retry-after"
RETRY_AFTER_MAX_S: Final = 10.0
"""The longest 429 `Retry-After` a client waits; a longer ask ends the call `RateLimited` at
once, so the job's own retry policy (not a sleep inside its timeout) handles it."""
THROTTLE_BUDGET_S: Final = 20.0
"""The most a client sleeps on 429s across one request (V1's longest no-header backoff is about
8.5 s, so a reply without `Retry-After` is never cut short)."""


def retry_after_s(value: str | None) -> float | None:
    """A 429's `Retry-After` in seconds (the delta-seconds form only); None when absent or
    unreadable (an HTTP-date, a negative or non-finite number), so the caller keeps its own
    backoff."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def throttle_wait(backoff: float, retry_after: str | None, *, waited: float) -> float | None:
    """The sleep before the next try after a 429: the longer of the client's backoff and the
    reply's `Retry-After`. None means stop now and raise `RateLimited`: the reply asked for more
    than `RETRY_AFTER_MAX_S`, or the sleep would take the request past `THROTTLE_BUDGET_S`
    (`waited` is what it has slept on 429s so far). Without the header the wait is exactly
    `backoff`, as in V1."""
    asked = retry_after_s(retry_after)
    if asked is not None and asked > RETRY_AFTER_MAX_S:
        return None
    delay = backoff if asked is None else max(backoff, asked)
    if waited + delay > THROTTLE_BUDGET_S:
        return None
    return delay


def marketplace_failure(
    marketplace: Marketplace | str, code: ErrorCode, message: str
) -> ErrorReport:
    """A whole-call failure as the one ErrorReport, from `<marketplace>_adapter` (invariant 8;
    `system` for a staged marketplace, MKT-04):
    one `listing` item with the code's class and retry class (S22: the limiter and the Flipkart
    client; the Amazon client keeps its own identical `failure`)."""
    market = Marketplace(marketplace)
    meta = ERROR_CODE_META[code]
    retryable = meta.retry_class in (RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT)
    item = ErrorItem(
        field="listing",
        error_code=code,
        message=message,
        source=adapter_source(market),
        retryable=retryable,
        marketplace=market,
        error_class=meta.error_class,
        retry_class=meta.retry_class,
    )
    return ErrorReport(status="failed", error_code=code, retryable=retryable, errors=[item])


def submitted_fields(listing: CanonicalListing) -> list[str]:
    """The sorted field paths a submission of `listing` answers for."""
    fields = ["content.title", "content.bullets", "content.description"]
    if listing.keywords.search_terms:
        fields.append("keywords.search_terms")
    if listing.keywords.hidden_terms:
        fields.append("keywords.hidden_terms")
    fields += [f"attributes.{key}" for key in listing.attributes]
    fields += [f"images[{i}]" for i in range(len(listing.images))]
    bad = [f for f in fields if not is_valid_field_path(f)]
    if bad:
        raise ValueError(f"illegal field path(s) {bad}")
    return sorted(fields)


def money(value: str | None) -> Decimal | None:
    """A decimal string as Decimal quantized to 0.01; None for None. Raises ValueError for NaN,
    Infinity or a non-number."""
    if value is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("not a number") from None
    if not number.is_finite():
        raise ValueError("not a finite number")
    return number.quantize(_CENT)


def _percent(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal | str):
        raise ValueError("a percent must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("a percent must be finite")
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("a percent must be a number") from None
    if not number.is_finite() or number <= 0 or number > _HUNDRED:
        raise ValueError("a percent is above 0 and at most 100")
    return number


def _parts(parts: object) -> list[tuple[str, Decimal]]:
    """SI1 seam S-c: a non-empty list of `{"fiber"|"fibre": str, "percent": number}` summing
    to exactly 100, or ValueError."""
    if not isinstance(parts, list) or not parts:
        raise ValueError("the composition must be a non-empty list")
    out: list[tuple[str, Decimal]] = []
    for part in parts:
        if not isinstance(part, Mapping):
            raise ValueError("each composition part is an object")
        name = part.get("fiber", part.get("fibre"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a fibre name is blank")
        out.append((name, _percent(part.get("percent"))))
    if sum((p for _, p in out), Decimal(0)) != _HUNDRED:
        raise ValueError("the percents must add up to 100")
    return out


def _title(name: str) -> str:
    words = unicodedata.normalize("NFKC", name).split()
    return " ".join(w[:1].upper() + w[1:] for w in words)


def _percent_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


_DIM: Final = r"(\d{1,5}(?:\.\d{1,2})?)"
_TIMES: Final = "[x\u00d7]"  # an ASCII x or the multiplication sign
_ITEM_DIMS: Final = re.compile(
    rf"\s*{_DIM}\s*{_TIMES}\s*{_DIM}\s*{_TIMES}\s*{_DIM}\s*cm\s*", re.IGNORECASE
)


def item_dimensions_text(length: Decimal, breadth: Decimal, height: Decimal) -> str:
    """Client item 15: the `product_dimensions` text a structured product size is stored as,
    `30 x 15 x 12.5 cm` (length x breadth x height, cm, no trailing zeros)."""
    return " x ".join(_plain(Decimal(v)) for v in (length, breadth, height)) + " cm"


def parse_item_dimensions(text: object) -> tuple[Decimal, Decimal, Decimal] | None:
    """The (length, breadth, height) in cm of a `product_dimensions` value written as
    `L x B x H cm` (case and spaces free, the multiplication sign too); None for any other text or a zero side.
    """
    if not isinstance(text, str):
        return None
    found = _ITEM_DIMS.fullmatch(text)
    if found is None:
        return None
    sides = tuple(Decimal(found.group(i)) for i in (1, 2, 3))
    if any(side <= 0 for side in sides):
        return None
    return sides[0], sides[1], sides[2]


def _plain(value: Decimal) -> str:
    text = format(value.quantize(_CENT).normalize(), "f")
    return text


def composition_text(text: str | None, parts: object | None) -> str | None:
    """The composition one item sends: the seller's raw text (trimmed) when present, else the
    parts written as `60% Cotton, 40% Polyester`. `parts`, when given, is always checked first
    (ValueError on a bad shape or a sum other than 100)."""
    checked = None if parts is None else _parts(parts)
    if isinstance(text, str) and text.strip():
        return text.strip()
    if checked is None:
        return None
    return ", ".join(f"{_percent_text(p)}% {_title(n)}" for n, p in checked)


def _clean_locator(ref: str) -> bool:
    return bool(ref) and not any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in ref)


def locator_ok(ref: str, *, preview: bool, allow_http: bool) -> bool:
    """An image locator an item may send: an absolute https URL with a host; `http://` only when
    `allow_http` (local); the preview tag `image:<uuid>` only in a preview."""
    if not isinstance(ref, str) or not _clean_locator(ref):
        return False
    if ref.startswith("image:"):
        if not preview:
            return False
        try:
            UUID(ref.removeprefix("image:"))
        except ValueError:
            return False
        return True
    match = _URL.fullmatch(ref)
    if match is None:
        return False
    scheme = match.group(1).casefold()
    host = _PORT.sub("", match.group(2).rsplit("@", 1)[-1])
    if not host:
        return False
    return scheme == "https" or (scheme == "http" and allow_http)


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def nearest_values(value: str, allowed: Sequence[str], n: int = 5) -> list[str]:
    """Up to `n` allowed values close to `value` (deterministic); the first `n` when none is."""
    folded = {_fold(a): a for a in reversed(list(allowed))}
    close = difflib.get_close_matches(_fold(value), list(folded), n=n, cutoff=0.5)
    if close:
        return [folded[c] for c in close]
    return list(allowed)[:n]


@dataclass(frozen=True)
class UnitImage:
    """One image an item sends: its position in the version's `images` (the `images[<i>]` path)
    and its locator (None when the image has none)."""

    index: int
    locator: str | None


def unit_images(listing: AdapterListing, unit: AdapterItem) -> tuple[UnitImage, ...]:
    """The version images one item sends, in send order (SI8 T1; pure, no cut: each adapter
    cuts at its own maximum).

    - Not a child, or a child with no colourway key: every version image, in order.
    - A colour child: `own` = its colourway's images (`colour_image_ids`) in version order with
      the `main` slot first; `style` = the images in no colourway at all.
      - `own` empty: `style`, the style main included;
      - `own` with a main: `own`, then `style` without its `main` images;
      - `own` without a main (CP-D5): the style `main` images, then `own`, then the rest.
    - Never an image of another colourway; each image at most once.
    """
    images = listing.listing.images
    refs = listing.image_refs
    if unit.item_role != "child" or unit.colour_key is None:
        return tuple(UnitImage(i, refs.get(img.image_id)) for i, img in enumerate(images))
    own_ids = set(listing.colour_image_ids.get(unit.colour_key, ()))
    coloured = {i for ids in listing.colour_image_ids.values() for i in ids}
    own = sorted(
        (i for i, img in enumerate(images) if img.image_id in own_ids),
        key=lambda i: images[i].slot is not ImageSlot.MAIN,
    )
    style = [i for i, img in enumerate(images) if img.image_id not in coloured]
    style_main = [i for i in style if images[i].slot is ImageSlot.MAIN]
    style_rest = [i for i in style if images[i].slot is not ImageSlot.MAIN]
    if not own:
        order = style
    elif images[own[0]].slot is ImageSlot.MAIN:
        order = own + style_rest
    else:
        order = style_main + own + style_rest
    seen: set[UUID] = set()
    out: list[UnitImage] = []
    for i in order:
        image_id = images[i].image_id
        if image_id in seen:
            continue
        seen.add(image_id)
        out.append(UnitImage(i, refs.get(image_id)))
    return tuple(out)


def fact_paths(unit: AdapterItem) -> tuple[str, ...]:
    """The `facts.*` paths one item answers for: the compliance and style identity facts for
    every item, the price and package paths for a sellable one (standalone, child)."""
    paths = {f"facts.{k}" for k in (*FACT_SPEC_KEYS, *COMPLIANCE_FACT_KEYS, *STYLE_FACT_KEYS)}
    if unit.item_role != "parent":
        paths |= {*PRICE_PATHS, *PACKAGE_PATHS}
    return tuple(sorted(paths))


PARTY_PATH: Final = "facts.manufacturer"
PARTY_REJECTED_MESSAGE: Final = "The manufacturer contact was rejected"
"""The fixed issue text for any marketplace issue on an attribute that carries the manufacturer
contact: a reformatted echo (other separators or case) beats substring scrubbing, so the raw text
stays only in the private raw response log (DPDP, `db/models/facts.py:88`)."""
PACKER_PATH: Final = "facts.packer"
PACKER_REJECTED_MESSAGE: Final = "The packer contact was rejected"
_CONTACT_MESSAGES: Final = (
    (PARTY_PATH, PARTY_REJECTED_MESSAGE),
    (PACKER_PATH, PACKER_REJECTED_MESSAGE),
)
_PART_MIN: Final = 4  # shorter address parts ("IN", "GJ") would redact unrelated text
_ADDRESS_SPLIT: Final = re.compile(r"\s*[,\n]\s*")


def party_secrets(listing: AdapterListing) -> tuple[str, ...]:
    """Every manufacturer and packer string an issue text must never carry, longest first: each
    unit's name, address and combined `"<name>, <address>"`, plus every run of consecutive address
    parts (split on commas) of at least 4 characters, so a truncated echo is scrubbed too."""
    found: set[str] = set()
    for raw_name, raw_address in (
        party
        for facts in listing.unit_facts.values()
        for party in (
            (facts.manufacturer_name, facts.manufacturer_address),
            (facts.packer_name, facts.packer_address),
        )
    ):
        name = (raw_name or "").strip()
        address = (raw_address or "").strip()
        if address:
            found.add(address)
            parts = [p for p in _ADDRESS_SPLIT.split(address) if p]
            for i in range(len(parts)):
                for j in range(i + 1, len(parts) + 1):
                    run = ", ".join(parts[i:j])
                    if len(run) >= _PART_MIN:
                        found.add(run)
        if name:
            found.add(name)
        if name and address:
            found.add(f"{name}, {address}")
    return tuple(sorted(found, key=lambda s: (-len(s), s)))


_WORD: Final = re.compile(r"[^\W_]+")


@functools.lru_cache(maxsize=64)
def _loose_patterns(parties: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    out: list[re.Pattern[str]] = []
    for party in parties:
        words = _WORD.findall(party)
        if words and len(party) >= _PART_MIN:
            out.append(re.compile(r"[\W_]+".join(map(re.escape, words)), re.IGNORECASE))
    return tuple(out)


def party_patterns(parties: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    """Loose matchers for the `party_secrets` strings (same order, longest first): the words
    of each string of at least 4 characters, case-insensitive, joined by any run of
    non-alphanumerics, so `"TEST MILLS PVT LTD; 1 MILL ROAD / SURAT"` still matches."""
    return _loose_patterns(tuple(parties))


def issue_text(
    raw: str,
    names: Sequence[str],
    index: Mapping[str, Sequence[str]],
    parties: Sequence[str] = (),
) -> str:
    """The marketplace text to keep for one issue: `PARTY_REJECTED_MESSAGE` when any attribute
    it names feeds `facts.manufacturer` (in scope or not), `PACKER_REJECTED_MESSAGE` for
    `facts.packer`, else `raw` with every loose echo of the manufacturer and packer strings
    (`parties`, from `party_secrets`) redacted, whatever it names."""
    for path, message in _CONTACT_MESSAGES:
        if any(path in index.get(n, ()) for n in names):
            return message
    for pattern in party_patterns(parties):
        raw = pattern.sub(REDACTED, raw)
    return raw


UpdateFields = Sequence[str] | Mapping[str, Sequence[str]]


def whole_item(sku: str, paths: Iterable[str]) -> bool:
    """A failed path that names no field: `listing`, or an item's own `variants[<sku>]`. A retry
    of it is this whole item again."""
    return any(p in ("listing", f"variants[{sku}]") for p in paths)


def fields_by_sku(item: AdapterListing, fields: UpdateFields) -> dict[str, list[str]]:
    """`update_listing`'s `fields` as {seller_sku: sorted unique paths}. A plain sequence names
    the listing's own seller SKU (D4)."""
    raw: Mapping[str, Sequence[str]] = (
        {item.seller_sku: fields} if not isinstance(fields, Mapping) else fields
    )
    if not raw:
        raise ValueError("fields must be a non-empty mapping of seller_sku to field paths")
    known = {u.seller_sku for u in item.units()}
    out: dict[str, list[str]] = {}
    for sku, paths in raw.items():
        if sku not in known:
            raise ValueError("unknown seller_sku in fields")
        if isinstance(paths, str):
            raise ValueError("fields must be legal field paths, not a string")
        wanted = sorted(set(paths))
        if not wanted:
            raise ValueError("fields must be a non-empty list of legal field paths")
        if not all(isinstance(p, str) and is_valid_field_path(p) for p in wanted):
            raise ValueError("fields must be a non-empty list of legal field paths")
        out[sku] = wanted
    return out


RemoteStatus = Literal["clean", "issues", "failed"]


@dataclass(frozen=True)
class RemotePreview:
    """The marketplace's dry-run verdict on what a create would send (SI11; Amazon
    `VALIDATION_PREVIEW`, which saves nothing). `status`: `clean` (every item VALID), `issues`
    (an item INVALID: `errors` holds the mapped, scrubbed items) or `failed` (nothing judged: a
    local ERROR sent nothing, a 4xx, or a reply the adapter could not read). `applied` is True
    only when the marketplace answered as if it stored the item (an invariant-1 alarm: the
    caller opens the account breaker). `scope` holds every non-image path the items carried;
    `per_sku` the raw verdict per seller SKU (`VALID`, `INVALID`, or what came back)."""

    status: RemoteStatus
    applied: bool = False
    errors: tuple[ErrorItem, ...] = ()
    per_sku: Mapping[str, str] = field(default_factory=lambda: _EMPTY)
    scope: tuple[str, ...] = ()


# ---- Week 1 item 6: typed results of the V2 contract methods ----

NO_RAW_CODE: Final = "none"
"""The raw code of an issue the marketplace sent without one (the contract needs a non-blank)."""
RAW_TEXT_MAX: Final = 2000
UNKNOWN_TEXT: Final = "The marketplace refused this listing for a reason Kuinn does not know yet."
UNKNOWN_NEXT_STEP: Final = (
    "Read what the marketplace said and correct the listing if you can, or ask Kuinn support."
)
"""The two review texts of an unmapped code; equal to the error catalogue's
(`app.services.resolution.catalog`, a unit test keeps them equal)."""
MAX_REASONS: Final = 20
REASON_MAX: Final = 300
_RETRYABLE_CLASSES: Final = frozenset({RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT})


@dataclass(frozen=True)
class RawIssue:
    """One raw marketplace issue as an adapter read it. `field` is the Kuinn path the adapter
    placed it on (None: the listing as a whole); `severity` the marketplace's own word."""

    code: str | None
    message: str = ""
    severity: str | None = None
    categories: tuple[str, ...] = ()
    field: str | None = None


def unknown_error(
    marketplace: Marketplace | str, raw: RawIssue, *, severity: Severity = Severity.ERROR
) -> NormalisedError:
    """An issue no map row knows: `unknown`, for staff to review (DOC:402); total."""
    code = raw.code.strip()[:128] if isinstance(raw.code, str) else ""
    path = raw.field if isinstance(raw.field, str) and is_valid_field_path(raw.field) else None
    unknown = ErrorCode.MARKETPLACE_UNKNOWN_ERROR
    return NormalisedError(
        marketplace=Marketplace(marketplace),
        raw_code=code or NO_RAW_CODE,
        raw_text=raw.message.strip()[:RAW_TEXT_MAX] if isinstance(raw.message, str) else "",
        error_code=unknown,
        error_class=ErrorClass.UNKNOWN,
        severity=severity,
        blocking=severity is Severity.ERROR,
        retryable=ERROR_CODE_META[unknown].retry_class in _RETRYABLE_CLASSES,
        field_hint=path,
        actor="staff",
        text=UNKNOWN_TEXT,
        next_step=UNKNOWN_NEXT_STEP,
    )


SnapshotOutcome = Literal["read", "not_found", "unsupported", "unavailable"]


@dataclass(frozen=True)
class SnapshotResult:
    """What `read_snapshot` found (DOC 2.11, M2-02). `read`: `snapshot` is set, with its per-field
    digests (`field_digests`, None when too large to record) and normalised errors (on the
    snapshot); `not_found`: the marketplace holds no such SKU; `unsupported`: this marketplace has
    no live read; `unavailable`: the read failed (`error_code` says why). Never a bare bool."""

    outcome: SnapshotOutcome
    snapshot: SnapshotRead | None = None
    field_digests: Mapping[str, str] | None = None
    reason: str | None = None
    error_code: ErrorCode | None = None

    def __post_init__(self) -> None:
        if (self.outcome == "read") != (self.snapshot is not None):
            raise ValueError("a snapshot is set exactly when the outcome is read")


def snapshot_read(snapshot: SnapshotRead) -> SnapshotResult:
    return SnapshotResult("read", snapshot=snapshot, field_digests=field_digests(snapshot))


SNAPSHOT_UNSUPPORTED: Final = "This marketplace has no live listing read yet."
SNAPSHOT_UNREADABLE: Final = "The marketplace returned a listing that could not be read."
SNAPSHOT_REFUSED: Final = "The seller SKU cannot be sent to the marketplace."
SNAPSHOT_FAILED: Final = "The marketplace could not be read just now."
UNMAPPABLE: Final = "The version could not be mapped for this marketplace."


@dataclass(frozen=True)
class MarketplaceValidation:
    """`validate()`'s typed result (DOC 2.13 step 2): `check` is the contract's `FixCheck` for
    the `marketplace` step (`passed`, `failed`, or `not_validated` where the marketplace has no
    dry run), as it goes into `fix_events.validation`. `errors` are the blocking items behind a
    `failed`; `dry_run` says whether the marketplace itself judged the version; `applied` is the
    dry run's invariant-1 alarm (the marketplace answered as if it stored the item: the caller
    opens the account breaker). `could_not_run`: the `failed` is not the marketplace's verdict
    but a dry run that could not run (an outage, a throttle, the paused kill switch), so the
    caller may try again later; the contract allows `unavailable` on the `rescore` step only
    (`FixValidation`), so the check itself stays `failed` (fail closed). `schema_checked` is False
    when the marketplace has a schema source but the item carried no stored schema, so the local
    step could not check it; the check then says so in a reason."""

    check: FixCheck
    errors: tuple[ErrorItem, ...] = ()
    dry_run: bool = False
    applied: bool = False
    could_not_run: bool = False
    schema_checked: bool = True

    @property
    def outcome(self) -> FixCheckOutcome:
        return self.check.outcome

    @property
    def passed(self) -> bool:
        return self.check.outcome in ("passed", "not_validated")


def _reasons(texts: Sequence[str]) -> list[str]:
    out: list[str] = []
    for text in texts:
        one = " ".join(str(text).split())[:REASON_MAX]
        if one and one not in out:
            out.append(one)
        if len(out) == MAX_REASONS:
            break
    return out


def marketplace_check(
    outcome: Literal["passed", "failed", "not_validated"],
    reasons: Sequence[str] = (),
    *,
    errors: Sequence[ErrorItem] = (),
    dry_run: bool = False,
    applied: bool = False,
    could_not_run: bool = False,
    schema_checked: bool = True,
) -> MarketplaceValidation:
    """One `marketplace` FixCheck: the reasons, then each error's message (deduplicated, at
    most 20 of 300 characters), then `SCHEMA_NOT_CHECKED` when the stored schema was not
    checked; a `failed` one always carries at least one reason."""
    tail = [] if schema_checked else [SCHEMA_NOT_CHECKED]
    found = _reasons([*reasons, *(e.message for e in errors)][: MAX_REASONS - len(tail)] + tail)
    if outcome == "failed" and not found:
        found = ["The marketplace check failed."]
    return MarketplaceValidation(
        check=FixCheck(check="marketplace", outcome=outcome, reasons=found),
        errors=tuple(errors),
        dry_run=dry_run,
        applied=applied,
        could_not_run=could_not_run,
        schema_checked=schema_checked,
    )


NO_DRY_RUN: Final = (
    "This marketplace has no validation dry run; the version is not marketplace-validated."
)
DRY_RUN_OFF: Final = (
    "The marketplace's validation dry run is not available; the version is not marketplace-validated."
)
DRY_RUN_FAILED: Final = "The marketplace's validation dry run could not run."
DRY_RUN_INVALID: Final = "The marketplace's validation dry run refused this version."
DRY_RUN_UNREAD: Final = "The marketplace's validation dry run gave an answer Kuinn could not read."
DRY_RUN_APPLIED: Final = (
    "The marketplace answered the validation dry run as if it had stored the listing; the account"
    " is paused for review."
)
SCHEMA_NOT_CHECKED: Final = (
    "No stored product schema was loaded, so the version was not checked against it."
)


class RemotePreviewer(Protocol):
    """The one call the dry-run job may make (SI11): a preview, never a write."""

    async def preview_remote(self, item: AdapterListing) -> RemotePreview: ...


class MarketplaceReader(Protocol):
    """The one call the status sync may make (DATABASE.md:890; S21 T19): a read, never a write.
    `with_snapshot` (v2-1 T16): the caller (the worker, which knows the tenant) asks for the
    listing snapshot too; an adapter without a snapshot read ignores it."""

    async def get_listing(
        self, seller_sku: str, *, listing_id: UUID | None = None, with_snapshot: bool = False
    ) -> ListingResult: ...


class CatalogExportUnreadable(AdapterError):  # noqa: N818 - the plan's name (v2-1 T17)
    """The seller's catalog export is not the expected report (not UTF-8, another locale)."""


@runtime_checkable
class CatalogReader(Protocol):
    """v2-1 T17 (AC8; D11, D12; PLAN B9): the catalog import's reads, never a write. An adapter
    that cannot read a seller's whole catalog (Flipkart) does not implement it. The types are
    the neutral ones of `app.adapters.snapshots`."""

    async def start_catalog_export(self) -> str: ...

    async def catalog_export_status(self, export_id: str) -> ExportStatus: ...

    async def read_catalog_export(self, document_id: str) -> CatalogExport: ...

    async def read_listings(self, skus: Sequence[str], *, budget: ReadBudget) -> ListingsBatch: ...


class MarketplaceAdapter(ABC):
    """One marketplace. Every listing method returns a `ListingResult`; the Week 1 methods
    return their own typed results (module docstring)."""

    marketplace: Marketplace
    makes_missing: ClassVar[bool] = False
    """`update_listing` of a `whole_item` makes an item the marketplace never had."""
    one_by_one: ClassVar[bool] = False
    """A family goes out one item per call, and `send_family` keeps a record of each item."""
    keeps_outside: ClassVar[bool] = False
    """An update is judged against a fresh read first, and carries only what changed in Kuinn
    (`amazon.held`)."""

    @abstractmethod
    async def get_listing(
        self, seller_sku: str, *, listing_id: UUID | None = None, with_snapshot: bool = False
    ) -> ListingResult: ...

    @abstractmethod
    async def create_listing(self, item: AdapterListing) -> ListingResult: ...

    @abstractmethod
    async def update_listing(
        self, item: AdapterListing, *, fields: UpdateFields
    ) -> ListingResult: ...

    @abstractmethod
    async def publish_listing(self, item: AdapterListing) -> ListingResult: ...

    async def send_family(self, item: AdapterListing, plan: Plan, steps: Steps) -> ListingResult:
        """The items of `plan`, one call each (`adapters.family`); only where `one_by_one`."""
        raise NotImplementedError

    @abstractmethod
    async def get_performance(
        self, listing_id: UUID, from_date: date, to_date: date
    ) -> list[PerformanceDay]: ...

    @abstractmethod
    def preview(self, item: AdapterListing) -> AdapterPreview:
        """What a create would send, per item, and the mapping report. No I/O."""

    # ---- Week 1 item 6 (DOC 2.11): concrete, typed and fail closed by default ----

    async def capabilities(self, source: CapabilitySource) -> CapabilityMatrix:
        """This marketplace's capability matrix (a missing cell reads as unsupported). It gates
        V2 Listing Health only, never a V1 path."""
        return await read_capabilities(source, self.marketplace)

    async def read_snapshot(
        self, seller_sku: str, *, listing_id: UUID | None = None
    ) -> SnapshotResult:
        """The live listing as a neutral snapshot. Default: this marketplace has no live read."""
        return SnapshotResult("unsupported", reason=SNAPSHOT_UNSUPPORTED)

    async def _snapshot_via_get_listing(
        self, seller_sku: str, *, listing_id: UUID | None
    ) -> SnapshotResult:
        """`read_snapshot` over the V1 read (`get_listing(with_snapshot=True)`): the status
        mapping is today's; a failed read is `unavailable`, never a raise."""
        try:
            got = await self.get_listing(seller_sku, listing_id=listing_id, with_snapshot=True)
        except ListingNotFound:
            return SnapshotResult("not_found")
        except AdapterError as exc:
            code = exc.report.error_code or ErrorCode.MARKETPLACE_UNAVAILABLE
            return SnapshotResult("unavailable", reason=SNAPSHOT_FAILED, error_code=code)
        except ValueError:  # the client refused the SKU before any call (e.g. `.` or `..`)
            return SnapshotResult(
                "unavailable", reason=SNAPSHOT_REFUSED, error_code=ErrorCode.VALIDATION_FAILED
            )
        snapshot = getattr(got, "snapshot", None)
        if not isinstance(snapshot, SnapshotRead):
            return SnapshotResult(
                "unavailable",
                reason=SNAPSHOT_UNREADABLE,
                error_code=ErrorCode.MARKETPLACE_UNAVAILABLE,
            )
        return snapshot_read(snapshot)

    async def _dry_run(self, item: AdapterListing) -> RemotePreview | None:
        """The marketplace's own validation dry run, or None when it has none (the default)."""
        return None

    async def validate(
        self, item: AdapterListing, *, capabilities: CapabilityMatrix
    ) -> MarketplaceValidation:
        """DOC 2.13 step 2 on one version: the local mapping and stored schema check
        (`preview()`), then the marketplace's dry run where it has one. `capabilities` is this
        marketplace's matrix (`capabilities(source)`), required so the gate is never skipped.
        Any blocking local or marketplace error fails; no dry run (or the `validate_dry_run` cell
        not usable) is `not_validated`; a dry run that could not run or could not be read fails
        (fail closed; `could_not_run` tells an outage from a refusal). A marketplace with a
        schema source and no stored schema on the item says so (`schema_checked` False and a
        reason). Never raises for a marketplace failure, and never writes (a dry run stores
        nothing)."""
        schema_checked = not (
            capabilities.usable("schema_source") and item.product_type_schema is None
        )

        def check(
            outcome: Literal["passed", "failed", "not_validated"],
            reasons: Sequence[str] = (),
            **kw: Any,
        ) -> MarketplaceValidation:
            return marketplace_check(outcome, reasons, schema_checked=schema_checked, **kw)

        try:
            report = self.preview(item).report
        except ValueError:
            return check("failed", [UNMAPPABLE])
        blocking = [e for e in report.errors if e.severity is Severity.ERROR]
        if blocking or report.status == "failed":
            return check("failed", errors=blocking)
        if not capabilities.usable("validate_dry_run"):
            return check("not_validated", [DRY_RUN_OFF])
        try:
            remote = await self._dry_run(item)
        except AdapterError as exc:  # nothing was judged: outage, throttle, pause, auth
            return check(
                "failed",
                [DRY_RUN_FAILED],
                errors=exc.report.errors,
                dry_run=True,
                could_not_run=True,
            )
        except ValueError:  # the client refused the SKU before any call: it can never be sent
            return check("failed", [SNAPSHOT_REFUSED])
        if remote is None:
            return check("not_validated", [NO_DRY_RUN])
        if remote.applied:
            return check(
                "failed", [DRY_RUN_APPLIED], errors=remote.errors, dry_run=True, applied=True
            )
        if remote.status == "issues":
            # a warning never blocks; an INVALID verdict blocks even with no error item read
            found = [e for e in remote.errors if e.severity is not Severity.WARNING]
            if found or "INVALID" in remote.per_sku.values():
                return check("failed", [DRY_RUN_INVALID], errors=found, dry_run=True)
            return check("passed", dry_run=True)
        if remote.status == "clean":
            return check("passed", dry_run=True)
        # `failed` with no verdict: a local refusal before any call is the version's own fault;
        # a refused or unreadable call (only MARKETPLACE_UNAVAILABLE items, or none) could not run
        judged = [e for e in remote.errors if e.error_code is not ErrorCode.MARKETPLACE_UNAVAILABLE]
        return check(
            "failed",
            [DRY_RUN_FAILED],
            errors=remote.errors,
            dry_run=True,
            could_not_run=not judged,
        )

    def normalise_error(self, raw: RawIssue) -> NormalisedError:
        """One raw issue in the common shape (DOC 2.14). Default: this adapter maps no code, so
        every issue is `unknown` for staff."""
        return unknown_error(self.marketplace, raw)

    # ---- v2-6 W3CA-20: the market reads (GET only), gated by the capability matrix ----

    def market_gate(
        self, capabilities: CapabilityMatrix, capability: Capability
    ) -> MarketReadReason | None:
        """None when this marketplace's matrix makes `capability` usable, else the reason."""
        return market_gate(self.marketplace, capabilities, capability)

    async def read_catalog_item(
        self, asin: str, *, capabilities: CapabilityMatrix
    ) -> MarketRead[CatalogItemRead]:
        """One catalog item by its marketplace id. Default: no catalog read."""
        return MarketRead(
            reason=self.market_gate(capabilities, "catalog_search") or MARKET_UNSUPPORTED
        )

    async def search_comparables(
        self,
        keywords: Sequence[str],
        *,
        capabilities: CapabilityMatrix,
        classification_id: str | None = None,
        rank_node: str | None = None,
    ) -> MarketRead[tuple[CatalogItemRead, ...]]:
        """One bounded page of catalog items for `keywords`. Default: no catalog search."""
        return MarketRead(
            reason=self.market_gate(capabilities, "catalog_search") or MARKET_UNSUPPORTED
        )

    async def read_competitive_pricing(
        self, asins: Sequence[str], *, capabilities: CapabilityMatrix
    ) -> MarketRead[dict[str, PriceRead]]:
        """Each item's competitive price, exactly as given. Default: no price read."""
        return MarketRead(reason=self.market_gate(capabilities, "read_offer") or MARKET_UNSUPPORTED)


MARKET_UNSUPPORTED: Final[MarketReadReason] = "marketplace_unsupported"
MARKET_ACCESS_PENDING: Final[MarketReadReason] = "marketplace_access_pending"
PRICING_ROLE_MISSING: Final[MarketReadReason] = "pricing_role_missing"


def market_gate(
    marketplace: Marketplace, capabilities: CapabilityMatrix, capability: Capability
) -> MarketReadReason | None:
    """W3CA-20: None when `capabilities` is `marketplace`'s matrix and `capability` is usable;
    `marketplace_access_pending` when its access is `role_pending`; else
    `marketplace_unsupported` (fail closed: another marketplace's matrix, no cell, access `no`,
    status `unsupported`). The same split as `capabilities.unsupported_reason`."""
    if capabilities.marketplace is not marketplace:
        return MARKET_UNSUPPORTED
    if capabilities.usable(capability):
        return None
    row = capabilities.rows.get(capability)
    return (
        MARKET_ACCESS_PENDING
        if row is not None and row.access == "role_pending"
        else MARKET_UNSUPPORTED
    )
