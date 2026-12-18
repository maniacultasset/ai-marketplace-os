"""V2 v1.1 platform data (3.0.0, DOC:313-369): what each marketplace can do, the one error shape
every adapter maps raw codes into, and the versioned category pack.

These are contract types only: the `marketplace_capabilities` seed, the error-map seeds and the
packs (M1-05, M3-03) fill them. Every model refuses unknown keys.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, AwareDatetime, ConfigDict, Field, model_validator

from .base import SCHEMA_VERSION, AttrKey, NonBlankStr, Slug, WireModel
from .codes import ErrorCode
from .enums import ErrorClass, Marketplace, Severity
from .paths import is_valid_field_path

MAX_ITEMS: Final = 200
Text = Annotated[NonBlankStr, Field(max_length=1000)]
Name = Annotated[NonBlankStr, Field(max_length=200)]


class _PlatformModel(WireModel):
    model_config = ConfigDict(extra="forbid")


def _unique(what: str, values: list[str]) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"{what} must be unique")


# ---- 2.11: the API capability matrix, one row per marketplace x capability ----

Capability = Literal[
    "read_listing",
    "read_issues",
    "read_offer",
    "write",
    "validate_dry_run",
    "schema_source",
    "search_terms_field",
    "catalog_search",
    "reports",
]
CapabilityAccess = Literal["yes", "no", "role_pending"]
# Worst first; only `live_tested` lets Kuinn publish (DOC:335, 2.12).
SupportLevel = Literal[
    "unsupported", "limited", "api_validated", "schema_validated", "sandbox_tested", "live_tested"
]
# W3C-16 (DOC:335, 2.12): whether Kuinn can take a category at all, kept apart from each
# marketplace's `SupportLevel`. `not_available`: not offered; `draft`: drafted and scored from
# its V1 template; `available`: drafted and scored against a released category pack. The launch
# matrix's `unknown` is never sent: it reads as `not_available`.
CategoryAvailability = Literal["not_available", "draft", "available"]


class CapabilityRow(_PlatformModel):
    capability: Capability
    access: CapabilityAccess
    fields: Annotated[list[Name], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    restrictions: Text | None = None
    rate_limit: Name | None = None
    status: SupportLevel

    @model_validator(mode="after")
    def _no_access_is_unsupported(self) -> CapabilityRow:
        if self.access == "no" and self.status != "unsupported":
            raise ValueError(f"{self.capability}: no access means unsupported")
        return self


class MarketplaceCapabilities(_PlatformModel):
    """What one marketplace's API lets us read and write (DOC:335). A missing capability turns
    the checks that need it into `no_data` with reason `not_supported`."""

    schema_version: str = SCHEMA_VERSION
    marketplace: Marketplace
    effective_from: AwareDatetime
    capabilities: Annotated[list[CapabilityRow], Field(max_length=20)]

    @model_validator(mode="after")
    def _rules(self) -> MarketplaceCapabilities:
        _unique("capabilities", [row.capability for row in self.capabilities])
        return self


# ---- 2.14: the common marketplace error ----

Actor = Literal["kuinn", "seller", "marketplace", "staff"]


def _field_hint(value: str) -> str:
    if not is_valid_field_path(value):
        raise ValueError(f"{value!r} is not a listing field path")
    return value


class NormalisedError(_PlatformModel):
    """One marketplace error in the common shape (DOC:402). The raw code and text are kept as
    read; an unknown raw code is `error_class` `unknown` and goes to `staff` for review."""

    marketplace: Marketplace
    raw_code: Annotated[NonBlankStr, Field(max_length=128)]
    raw_text: Annotated[str, Field(max_length=2000)] = ""
    error_code: ErrorCode
    error_class: ErrorClass
    severity: Severity
    blocking: bool
    retryable: bool
    field_hint: Annotated[str, AfterValidator(_field_hint)] | None = None
    actor: Actor
    text: Text
    next_step: Text

    @model_validator(mode="after")
    def _rules(self) -> NormalisedError:
        if self.blocking and self.severity != Severity.ERROR:
            raise ValueError("a blocking error has severity error")
        if self.error_class == ErrorClass.UNKNOWN and self.actor != "staff":
            raise ValueError("an unknown error goes to staff for review")
        return self


# ---- 2.12: one versioned category pack structure for every category ----

PackSource = Literal["v1_template", "ptd", "founder_list", "hand"]
PackStatus = Literal["draft", "released"]
ClusterKind = Literal["primary", "material", "fit", "style", "wrong_intent"]
Terms = Annotated[list[Name], Field(min_length=1, max_length=MAX_ITEMS)]


class PackAttribute(_PlatformModel):
    key: AttrKey
    fact: AttrKey | None = None  # the product fact it comes from


class PackValidValues(_PlatformModel):
    key: AttrKey
    values: Terms
    synonyms: Annotated[dict[Name, Name], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=dict
    )  # synonym -> one of `values`

    @model_validator(mode="after")
    def _rules(self) -> PackValidValues:
        _unique(f"{self.key} values", self.values)
        for synonym, value in self.synonyms.items():
            if value not in self.values:
                raise ValueError(f"{self.key}: synonym {synonym!r} maps to no valid value")
        return self


# DOC:399: where each keyword comes from. Demand data is filled later by a provider (Brand
# Analytics or a vendor) without changing this shape.
KeywordSource = Literal[
    "facts", "category_seed", "keyword_writer", "seller_terms", "external_demand"
]


class KeywordTerm(_PlatformModel):
    """One keyword with its source and its search-demand fields (DOC:399).

    The demand fields exist but stay empty until a demand provider plugs in. A `volume` or
    `trend` needs the `provider` and `fetched_at` it came from."""

    term: Name
    source: KeywordSource
    volume: Annotated[int, Field(ge=0)] | None = None  # searches in the provider's window
    # the change over the provider's window as a ratio: 0.2 is +20%
    trend: Annotated[Decimal, Field(ge=-1000, le=1000)] | None = None
    provider: Name | None = None
    fetched_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _rules(self) -> KeywordTerm:
        has_demand = self.volume is not None or self.trend is not None
        if has_demand and (self.provider is None or self.fetched_at is None):
            raise ValueError(f"{self.term!r}: demand data needs its provider and fetched_at")
        return self


class PackKeywordCluster(_PlatformModel):
    kind: ClusterKind
    terms: Annotated[list[KeywordTerm], Field(min_length=1, max_length=MAX_ITEMS)]

    @model_validator(mode="after")
    def _rules(self) -> PackKeywordCluster:
        _unique(f"{self.kind} terms", [t.term for t in self.terms])
        return self


class PackBenefit(_PlatformModel):
    """fact -> permitted wording -> permitted benefit (DOC:360); a benefit not here is refused."""

    fact: AttrKey
    wording: Terms
    benefit: Name | None = None


class PackMarketplaceMapping(_PlatformModel):
    marketplace: Marketplace
    product_type: Name
    attribute_names: Annotated[dict[AttrKey, Name], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=dict
    )
    value_map: Annotated[dict[AttrKey, dict[Name, Name]], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=dict
    )
    extra_required: Annotated[list[Name], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    rule_set: Name | None = None


class CategoryPack(_PlatformModel):
    """One category's knowledge at one version (DOC:350-362). A released version never changes;
    every report records the version it used (`HealthListing.category_pack_version`)."""

    schema_version: str = SCHEMA_VERSION
    category: Slug
    name: Name
    group: Name
    version: Annotated[int, Field(ge=1)]
    effective_from: AwareDatetime
    sources: Annotated[list[PackSource], Field(min_length=1, max_length=4)]
    status: PackStatus
    mandatory: Annotated[list[PackAttribute], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    recommended: Annotated[list[PackAttribute], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    valid_values: Annotated[list[PackValidValues], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    keyword_clusters: Annotated[list[PackKeywordCluster], Field(max_length=20)] = Field(
        default_factory=list
    )
    title_attributes: Annotated[list[AttrKey], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    description_attributes: Annotated[list[AttrKey], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    benefits: Annotated[list[PackBenefit], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    marketplace_mappings: Annotated[list[PackMarketplaceMapping], Field(max_length=5)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _rules(self) -> CategoryPack:
        mandatory = [a.key for a in self.mandatory]
        recommended = [a.key for a in self.recommended]
        _unique("attributes", mandatory + recommended)
        _unique("valid_values keys", [v.key for v in self.valid_values])
        _unique("keyword cluster kinds", [c.kind for c in self.keyword_clusters])
        _unique("marketplace mappings", [m.marketplace for m in self.marketplace_mappings])
        _unique("sources", list(self.sources))
        return self
