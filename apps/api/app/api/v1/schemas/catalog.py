"""SI12: what each marketplace needs for a category (`GET /catalog/requirements`). Feedback 7:
the photo views the category's checklist asks for. Client feedback 11 Nov: the category picker
(`GET /catalog/categories`) and the suggestion before save (`POST /catalog/category-suggestions`,
`GET /catalog/category-suggestions/{suggestion_id}`). v2-7 P4 (3.0.0): the seller's own words for
a category Kuinn does not offer (`CategoryRequestIn`, `CategoryRequestOut`). 3.1.0: the photo check
before save (`POST /catalog/photo-checks`, `GET /catalog/photo-checks/{check_id}`)."""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Annotated, Final, Literal
from uuid import UUID

from mkos_schemas.base import NonBlankStr, Slug, StrictModel, WireModel
from mkos_schemas.enums import ImageRole, ImageSlot, Marketplace
from mkos_schemas.marketplace_config import CategoryAvailability, SupportLevel
from pydantic import AfterValidator, Field, StringConstraints
from pydantic_core import PydanticCustomError

from app.api.v1.schemas.common import OwnWords, StorageKey
from app.api.v1.schemas.images import PhotoMatchOut

PhotoViewName = Literal["front", "back", "close_up", "size_chart", "lifestyle", "packaging_label"]
PhotoViewRequirement = Literal["required", "recommended", "optional"]


class PhotoViewRuleOut(WireModel):
    """One photo view of a category's checklist. `requirement` is the strictest any marketplace
    gives it; `amazon` and `flipkart` are each marketplace's own (null: that marketplace's list
    leaves the view out). A photo fills the view when it is uploaded with this `slot` and
    `role`; the size chart also counts once the seller saved a chart."""

    view: PhotoViewName
    label: str
    slot: ImageSlot
    role: ImageRole | None = None
    requirement: PhotoViewRequirement
    why: str = Field(description="One plain line on why the view helps.")
    amazon: PhotoViewRequirement | None = None
    flipkart: PhotoViewRequirement | None = None


RequirementLevel = Literal["required", "conditional", "recommended", "optional", "unsupported"]


class RequirementLevelsOut(WireModel):
    """Feedback item 10: each marketplace's current category template, as the requirement level
    of every attribute it names (`required`, `conditional`, `recommended`, `optional`,
    `unsupported`). Empty when the category has no template (or is switched off)."""

    amazon: dict[str, RequirementLevel] = Field(default_factory=dict)
    flipkart: dict[str, RequirementLevel] = Field(default_factory=dict)


SizeSystem = Literal["alpha", "waist"]
SizeMeasure = Literal["chest", "waist", "hip", "length", "shoulder", "sleeve", "inseam"]
CategoryGroup = Literal["topwear", "bottomwear", "ethnic", "home", "other"]


class SizeProfileOut(WireModel):
    """Feedback 17 Nov: the category's size step. `size_system` is letter sizes (`alpha`) or
    waist inches (`waist`); `sizes` are offered in this order; `measures` are the size chart
    columns the seller fills, in display order."""

    size_system: SizeSystem
    sizes: list[Annotated[str, Field(max_length=16)]] = Field(default_factory=list)
    measures: list[SizeMeasure] = Field(default_factory=list)


class RequirementsOut(WireModel):
    """Each list is the sorted dictionary keys the marketplace needs before it accepts a listing
    of this category: its required facts, the category template's required attributes and a
    reviewed extras table (with `PHOTO_VIEWS_ENABLED` on, `size_measurements` where the size
    chart is required). Shown to the seller; the extras are never sent. `levels` is the
    template's own requirement level per attribute."""

    category: Slug
    amazon: list[str] = Field(default_factory=list)
    flipkart: list[str] = Field(default_factory=list)
    photo_views: list[PhotoViewRuleOut] = Field(
        default_factory=list,
        description=(
            "Feedback 7: the category's photo view checklist, in display order; empty while "
            "the checklist is switched off (show the fixed Front, Back, Close-up and Size chart "
            "tiles then)."
        ),
    )
    levels: RequirementLevelsOut = Field(default_factory=RequirementLevelsOut)
    size_profile: SizeProfileOut | None = Field(
        default=None,
        description=(
            "Feedback 17 Nov: the category's sizes and size chart measures; null when the "
            "category has no size step (lamps, an unknown or no category)."
        ),
    )


# ---- client feedback 11 Nov (item 5): the category picker ----


class MarketplaceCategoryOut(WireModel):
    """What one marketplace is sent for a listing of the category."""

    marketplace: Marketplace
    product_type: Annotated[str, Field(max_length=200)]
    """The marketplace's own code, as the listing sends it (Amazon `KURTA`, Flipkart `kurta`)."""
    product_type_name: Annotated[str, Field(max_length=200)]
    """Its plain name ("Kurta")."""
    external_category_id: Annotated[str, Field(max_length=200)] | None = None
    """The marketplace's browse node or category id, once mapped (null until then)."""
    template_version: int
    support_level: SupportLevel = Field(
        default="unsupported",
        description=(
            "W3C-16: how far Kuinn's listing of the category on this marketplace is proven "
            "(the launch matrix cell; an unknown cell reads as `unsupported`). Worst first: "
            "`unsupported`, `limited`, `api_validated`, `schema_validated`, `sandbox_tested`, "
            "`live_tested`."
        ),
    )
    publishable: bool = Field(
        default=False,
        description=(
            "W3C-16: true only at `live_tested` on an offered category. False means "
            '"draft and score only" by the support level; it does not by itself stop a V1 '
            "publish."
        ),
    )


class CategoryOut(WireModel):
    category: Slug
    label: Annotated[str, Field(max_length=200)]
    enabled: bool
    """False while the category is switched off (lamps while `CATEGORY_LAMPS_ENABLED` is off):
    shown on an existing product, never offered for a new one."""
    marketplaces: list[MarketplaceCategoryOut] = Field(default_factory=list)
    group: CategoryGroup = Field(
        default="other", description="Feedback 17 Nov: the picker heading the category sits under."
    )
    availability: CategoryAvailability = Field(
        default="not_available",
        description=(
            "W3C-16: whether Kuinn takes the category: `not_available`, `draft` (drafted and "
            "scored from its V1 template) or `available` (against a released category pack)."
        ),
    )


class CategoryCatalogOut(WireModel):
    """Every category with a current template, sorted by label, and whether the category
    suggestion is switched on (`CATEGORY_SUGGEST_ENABLED`)."""

    items: list[CategoryOut] = Field(default_factory=list)
    suggest_enabled: bool = False


# ---- client feedback 11 Nov (item 5): the suggestion before save ----


def _no_nul(value: str) -> str:
    # The draft is stored in the job's jsonb payload, which refuses NUL (a 500 before this,
    # found by the nightly fuzz). NUL only, as on product create: other controls still ask.
    if "\x00" in value:
        raise PydanticCustomError("mkos_invalid", "Text must not contain NUL.")
    return value


NoNul = AfterValidator(_no_nul)
DraftText = Annotated[str, StringConstraints(max_length=200), NoNul]
DraftAttributeKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class CategoryDraftIn(StrictModel):
    """What the seller typed so far. Only the name is needed."""

    title: Annotated[NonBlankStr, Field(max_length=500), NoNul]
    description: Annotated[str, StringConstraints(max_length=5000), NoNul] | None = None
    brand: DraftText | None = None
    attributes: Annotated[dict[DraftAttributeKey, DraftText], Field(max_length=60)] = Field(
        default_factory=dict
    )


class CategoryDraftCandidateOut(WireModel):
    category: Slug
    label: Annotated[str, Field(max_length=200)]
    confidence: Annotated[float, Field(ge=0, le=1)]
    rationale: Annotated[str, Field(max_length=300)]
    """One short line on why it fits."""
    unsure: bool
    """True below 0.80: show it as a guess, never as the answer."""


class CategoryDraftSuggestionOut(WireModel):
    """202 `queued` with the id to read; 200 `unavailable` while the suggestion is switched off
    (no id, nothing spent). The read answers `queued`, `suggested` (up to 3 candidates, highest
    confidence first; none when nothing fits), `unavailable` or `failed`."""

    suggestion_id: UUID | None = None
    status: Literal["queued", "suggested", "unavailable", "failed"]
    candidates: list[CategoryDraftCandidateOut] = Field(default_factory=list)
    not_listed: bool = False
    """True when the best answer is "none of the offered categories": every candidate is a
    guess."""
    looks_like: CategoryGroup | None = None
    """The group the seller's own words name when the top candidate sits in another one (the
    candidates are then guesses)."""


# ---- 3.1.0: the photo check before save ----


class PhotoCheckIn(StrictModel):
    """The Front photo and the details typed so far, on the form of a product that is not saved."""

    form_id: UUID = Field(description="One id per form: a form may ask for a few checks only.")
    storage_key: StorageKey = Field(
        description="The photo's key from `POST /images/upload-url`, after the upload."
    )
    title: Annotated[NonBlankStr, Field(max_length=500), NoNul]
    category: Slug
    colour: Annotated[NonBlankStr, Field(max_length=200), NoNul] | None = Field(
        default=None,
        description=(
            "The colour chosen so far. Left out, the one colour the title names is checked, as for "
            "a saved product; when it names none, only the product is checked."
        ),
    )
    product_type: OwnWords | None = Field(
        default=None,
        description=(
            "The seller's own words for the product, as in `ProductCreate`. With `other_clothing` "
            "the photo is checked against them; with any other category they are not read."
        ),
    )


class PhotoCheckOut(WireModel):
    """202 `queued` with the id to read; 200 `unavailable` when no check can run (switched off,
    past a limit, or the photo belongs to a product by now): no id, nothing spent. The read
    answers `queued`, `checked` with `photo_match`, `unavailable` or `failed`. Only `checked`
    says anything about the photo."""

    check_id: UUID | None = None
    status: Literal["queued", "checked", "unavailable", "failed"]
    photo_match: PhotoMatchOut | None = None


# ---- v2-7 P4 (3.0.0): "My category isn't here" ----

CATEGORY_REQUEST_WORDS_MAX: Final = 120
# Cc: every C0 and C1 control, newline and tab included; Cf: the format characters (bidi
# overrides and isolates, the zero-width space, the BOM), which would spoof a line in the staff
# read or split one key into two; Zl and Zp: the line and paragraph separators, a line break by
# another name. The zero-width non-joiner and joiner stay: Indic scripts use them inside a word
# to pick a conjunct form.
_REFUSED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zl", "Zp"})
_INDIC_JOINERS: Final = frozenset({"\u200c", "\u200d"})


def _category_words(value: str) -> str:
    """NFC first, then trimmed; 1..120 characters after both; no Cc, Cf, Zl or Zp character
    except U+200C and U+200D (the Indic joiners)."""
    words = unicodedata.normalize("NFC", value).strip()
    if any(
        unicodedata.category(ch) in _REFUSED_CATEGORIES and ch not in _INDIC_JOINERS for ch in words
    ):
        raise PydanticCustomError(
            "mkos_invalid",
            "The category name may not contain control, format or line break characters.",
        )
    if not 1 <= len(words) <= CATEGORY_REQUEST_WORDS_MAX:
        raise PydanticCustomError(
            "mkos_invalid",
            "Type the category in 1 to {max} characters.",
            {"max": CATEGORY_REQUEST_WORDS_MAX},
        )
    return words


CategoryRequestWords = Annotated[
    str,
    # a bound on the raw body before normalising (NFC never grows a string past 3x)
    StringConstraints(max_length=4 * CATEGORY_REQUEST_WORDS_MAX),
    AfterValidator(_category_words),
]


class CategoryRequestIn(StrictModel):
    """The seller's own words for a category Kuinn does not offer ("My category isn't here").
    `words` is NFC-normalised and trimmed, then must be 1 to 120 characters with no control,
    format or line separator character (newline and tab included). `product_id` names the
    product being added, or null; a second request for one product replaces the first one's
    words."""

    words: CategoryRequestWords = Field(
        description=(
            "The category as the seller would name it, 1-120 characters after trimming (NFC). "
            "Stored as typed; never sent to a model."
        )
    )
    product_id: UUID | None = None


class CategoryRequestOut(WireModel):
    """A saved category request. `updated_at` moves when a later request for the same product
    replaces the words."""

    id: UUID
    words: Annotated[str, Field(min_length=1, max_length=CATEGORY_REQUEST_WORDS_MAX)]
    product_id: UUID | None = None
    created_at: datetime
    updated_at: datetime
