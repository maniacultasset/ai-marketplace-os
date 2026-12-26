"""What the seller told Kuinn, for the health engine: the verified facts, the brand voice, the
brand name and the product's name.

The engine's accuracy checks (T06, S07, A04, A05) compare the copy with the seller's own facts, and
T06 also reads the brand voice. Both ride on `HealthListing` (`facts`, `brand_profile`). The brand
name rides on its `brand`, the product's name on its `product_name`.

- `facts`: the product's attribute values the seller gave or confirmed (`for_rules`: a value the AI
  read from a photo stays out until the seller confirms it), under the contract's `AttrKey`. A
  value read from the marketplace's own listing also stays out until confirmed: the copy would be
  checked against itself. `gender` and `country_of_origin` are product columns, not attributes, and
  the engine reads them by these names, so they are added. No price, barcode, package or party
  detail is sent.
- `color` and `size` of a variant live on its variant row, not in its attributes, so they are added
  too (`_variant_values`): a variant's own colour and size, or for a style the lists its available
  variants are sold in. Only an import or the size form writes them, so they are the seller's. A
  value the seller gave on the product itself is kept.
- `style`, when the seller typed none: the one Kuinn writes from the seller's own facts
  (`seller_facts.style_value`: the kurta type, the neckline, the leg style and fit), since every
  draft and live listing carries it.
- `brand_profile`: only `brand_voice`, cleaned as a generation cleans it.
- `brand`: the name the product is listed under (`ProductFacts.identity.brand_name`), on a Kuinn
  draft only. A snapshot keeps the brand the marketplace shows.
- `product_name`: the name the seller gave the product (`ProductFacts.identity.title`), so the copy
  is not charged for a word the seller wrote ("Printed" on "Printed Cotton Kurta Set"). The title
  of a listing brought in from the marketplace is stored there too (`health_adopt`), and the copy
  would vouch for itself: it stays out until the seller changes it (`load_seller_truth`). It is no
  fact: it stays out of `facts`, and the engine lets it back no claim.
- `varies_by`: what a style's variants differ in, read as the engine reads the family when it keeps
  those values out of the main title. The style's own colour stays in `facts` beside it.

The listing's own details are then sent so that the engine can compare them (`with_seller_truth`):

- a live listing shows a detail in the marketplace's words ("V-Neck"), the seller typed their own
  ("V Neck"). One rule for every detail: what Kuinn sends for the seller's value
  (`registry.snapshot_sent`) is the seller's value, and is sent in the seller's words. Anything else
  on the live listing is sent as it is, so a value that was changed there is still found.
- a detail of the seller's record that is no fact here (`NO_FACT_SENT`) is left out: the engine would
  say "your product details do not say so" of each.

They are extra evidence, never a reason to fail: a value the contract would refuse (its key, its
size, a secret-named key) is left out, and the scan runs as it did without it."""

from __future__ import annotations

import json
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.base import find_seam_secret_key
from mkos_schemas.health import (
    MAX_HEALTH_ATTRIBUTES,
    HealthListing,
)
from mkos_schemas.jobs import CategoryTemplate
from pydantic import ValidationError

from app.adapters.registry import snapshot_sent
from app.core.logging import get_logger
from app.core.resolved_facts import ProductFacts, ResolvedFact, for_rules
from app.services.brand_voice import voice_for_prompt
from app.services.composition import CompositionError, normalized, parse_composition
from app.services.listing_health.builder import (
    KEY_RE,
    MAX_BRAND,
    MAX_TITLE,
    first_value,
    json_value,
)
from app.services.seller_facts import STYLE_KEY, style_value

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "NO_FACT_SENT",
    "NO_TRUTH",
    "SellerTruth",
    "brand_name_of",
    "load_seller_truth",
    "product_name_of",
    "seller_truth_of",
    "varies_by_of",
    "with_seller_truth",
]

log = get_logger(__name__)

# far above a real product's facts (a few KiB), far below the 1 MiB listing cap
FACTS_BUDGET: Final = 64 * 1024
# no value at all: a product edit can store an empty text
_BLANK: Final[tuple[Any, ...]] = (None, "", [], {})


COMPOSITION: Final = "fiber_composition"
# the seller's record, never a fact here: a party, the packed box, the style number, and the weight (a
# bare "180" among the facts would vouch for a "180 GSM" nobody gave)
NO_FACT_SENT: Final = frozenset(
    {"manufacturer", "package_dimensions", "package_weight", "product_weight", "style_number"}
)


@dataclass(frozen=True, slots=True)
class SellerTruth:
    facts: Mapping[str, Any] | None = None
    brand_profile: Mapping[str, Any] | None = None
    brand_name: str | None = None
    product_name: str | None = None
    varies_by: tuple[str, ...] | None = None
    # fact -> (the marketplace's words for it, the seller's), for a live listing (`_shown`)
    shown: Mapping[str, tuple[tuple[Any, Any], ...]] | None = None


NO_TRUTH: Final = SellerTruth()


def _unconfirmed_marketplace(fact: ResolvedFact | None) -> bool:
    return fact is not None and fact.source == "marketplace" and fact.confirmed_at is None


def _sold(ordered: list[str], keys: set[str | None]) -> list[str]:
    """`keys` in the family's own order; one the family does not list goes last."""
    known = [key for key in ordered if key in keys]
    return [*known, *sorted(key for key in keys if key and key not in known)]


def _variant_values(facts: ProductFacts, held: Mapping[str, Any]) -> dict[str, Any]:
    """The colour and size the variant rows hold (module docstring). They never replace the
    product's own value in `held` (the attributes sent): a style whose seller says "Multicolor"
    keeps it. Only a value a variant inherits from its style gives way to the variant's own."""
    if facts.level == "variant":
        own = {"color": facts.colour_key, "size": facts.size_key}
        return {
            key: value
            for key, value in own.items()
            if value and (key not in held or facts.attributes[key].inherited_from)
        }
    family = facts.family
    if facts.level != "style" or family is None:
        return {}
    axes = family.theme or ""  # size, color or size_color
    sold = {
        "color": _sold(family.colours, {cell.colour_key for cell in family.cells}),
        "size": _sold(family.size_run, {cell.size_key for cell in family.cells}),
    }
    return {
        key: values for key, values in sold.items() if key in axes and values and key not in held
    }


def brand_name_of(facts: ProductFacts | None) -> str | None:
    """The brand the product is listed under, as the contract takes it."""
    name = None if facts is None else facts.identity.brand_name
    text = (name or "").strip()[:MAX_BRAND].strip()
    return None if not text or find_seam_secret_key({"brand": text}) else text


def product_name_of(facts: ProductFacts | None) -> str | None:
    """The seller's own name for the product, as the contract takes it."""
    text = _name_text(None if facts is None else facts.identity.title)
    return None if not text or find_seam_secret_key({"product_name": text}) else text


def _name_text(name: str | None) -> str:
    return (name or "").strip()[:MAX_TITLE].strip()


def _same_words(name: str) -> str:
    """A name without its case and spacing: changing those alone says nothing new."""
    return " ".join(name.split()).casefold()


def varies_by_of(facts: ProductFacts | None) -> tuple[str, ...] | None:
    """What a style's variants differ in: the axes of its theme, and any with two values or more."""
    family = None if facts is None or facts.level != "style" else facts.family
    if family is None:
        return None
    lists = {"color": family.colours, "size": family.size_run}
    theme = family.theme or ""
    axes = tuple(
        axis
        for axis, values in lists.items()
        if len(set(values)) >= 2 or (values and axis in theme)
    )
    return axes or None


def _facts(
    facts: ProductFacts | None, template: CategoryTemplate | None = None
) -> dict[str, Any] | None:
    if facts is None:
        return None
    values: dict[str, Any] = {
        key: value
        for key, value in for_rules(facts)["attributes"].items()
        if value not in _BLANK and not _unconfirmed_marketplace(facts.attributes.get(key))
    }
    values |= _variant_values(facts, values)
    if STYLE_KEY not in values and (style := style_value(facts, template)) is not None:
        values[STYLE_KEY] = style[0]
    for key, column in (
        ("gender", facts.identity.gender),
        ("country_of_origin", facts.compliance.country_of_origin),
    ):
        if column:
            values[key] = column
    out: dict[str, Any] = {}
    room = FACTS_BUDGET
    for key, raw in sorted(values.items()):
        if not KEY_RE.fullmatch(key):
            continue
        value = json_value(raw)
        if value in _BLANK or find_seam_secret_key({key: value}):
            continue
        size = len(json.dumps({key: value}, ensure_ascii=False).encode("utf-8"))
        if size > room:
            continue
        out[key] = value
        room -= size
        if len(out) == MAX_HEALTH_ATTRIBUTES:
            break
    return out or None


def _folded(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _shown(
    facts: Mapping[str, Any] | None, marketplace: str | None, template: CategoryTemplate | None
) -> dict[str, tuple[tuple[Any, Any], ...]] | None:
    """Per fact, each of its values as Kuinn sends it to the marketplace, beside the seller's own."""
    if not facts or marketplace is None or template is None:
        return None
    out: dict[str, tuple[tuple[Any, Any], ...]] = {}
    for key, value in facts.items():
        said = value if isinstance(value, list) else [value]
        pairs = tuple(
            (_folded(first_value(entries)), one)
            for one in said
            if not isinstance(one, dict)
            and (entries := snapshot_sent(marketplace, template, key, one))
        )
        if pairs:
            out[key] = pairs
    return out or None


def _same_fibres(live: Any, said: Any) -> bool:
    """The fibre text says the seller's own fibres, in whatever words Kuinn takes from a seller."""
    try:
        parts = normalized(parse_composition(live)) if isinstance(live, str) else live
        own = normalized(parse_composition(said)) if isinstance(said, str) else said
    except CompositionError:
        return False
    if not isinstance(parts, list) or not isinstance(own, list):
        return False
    return sorted(map(str, parts)) == sorted(map(str, own))


def _in_sellers_words(key: str, live: Any, truth: SellerTruth) -> Any:
    said = (truth.facts or {}).get(key)
    if key == COMPOSITION and said is not None and _same_fibres(live, said):
        return said
    same = [own for sent, own in (truth.shown or {}).get(key, ()) if sent == _folded(live)]
    return same[0] if same else live


def _details(listing: HealthListing, truth: SellerTruth) -> dict[str, Any]:
    """The listing's details as the engine can compare them (module docstring)."""
    kept = {key: value for key, value in listing.attributes.items() if key not in NO_FACT_SENT}
    if listing.source != "live_snapshot":
        return kept
    return {key: _in_sellers_words(key, value, truth) for key, value in kept.items()}


def seller_truth_of(
    facts: ProductFacts | None,
    raw_voice: Any,
    *,
    marketplace: str | None = None,
    template: CategoryTemplate | None = None,
) -> SellerTruth:
    """Pure: the product's resolved facts, the stored brand voice, the brand name and the product's
    name as the engine reads them."""
    voice = voice_for_prompt(raw_voice)
    if voice and find_seam_secret_key(voice):
        log.warning("health_scan.brand_voice_left_out")
        voice = None
    said = _facts(facts, template)
    return SellerTruth(
        said,
        {"brand_voice": voice} if voice else None,
        brand_name_of(facts),
        product_name_of(facts),
        varies_by_of(facts),
        _shown(said, marketplace, template),
    )


async def load_seller_truth(
    uow: TenantUnitOfWork,
    product_id: uuid.UUID | None,
    *,
    facts: ProductFacts | None = None,
    marketplace: str | None = None,
    template: CategoryTemplate | None = None,
) -> SellerTruth:
    """The truth for one Kuinn product; `NO_TRUTH` for an imported listing with no product.
    `facts`: the product's, when the caller holds newer ones than the stored. `marketplace` and
    `template` (the category's current one): what the details are sent as."""
    if product_id is None:
        return NO_TRUTH
    brand = await uow.brand_profile.for_prompt()
    if facts is None:
        facts = await uow.product_facts.resolve(product_id)
    truth = seller_truth_of(
        facts, brand.get("brand_voice"), marketplace=marketplace, template=template
    )
    if truth.product_name is None:
        return truth
    brought_in = await uow.listings.brought_in_titles(product_id)
    if _same_words(truth.product_name) in {_same_words(_name_text(t)) for t in brought_in}:
        return replace(truth, product_name=None)
    return truth


def with_seller_truth(listing: HealthListing, truth: SellerTruth) -> HealthListing:
    """`listing` with the truth attached, or `listing` itself when there is none or the contract
    refuses it (only the error's class is logged: its text may quote the seller)."""
    brand = truth.brand_name
    if brand is not None and listing.source != "kuinn_draft":
        brand = None
    sent = (truth.facts, truth.brand_profile, brand, truth.product_name, truth.varies_by)
    if all(part is None for part in sent):
        return listing
    try:
        return HealthListing.model_validate(
            {
                **listing.model_dump(),
                "attributes": (
                    listing.attributes if truth.facts is None else _details(listing, truth)
                ),
                "facts": None if truth.facts is None else dict(truth.facts),
                "brand_profile": None if truth.brand_profile is None else dict(truth.brand_profile),
                "brand": brand or listing.brand,
                "product_name": truth.product_name,
                "varies_by": None if truth.varies_by is None else list(truth.varies_by),
            }
        )
    except ValidationError as error:
        log.warning("health_scan.seller_truth_refused", error=type(error).__name__)
        return listing
