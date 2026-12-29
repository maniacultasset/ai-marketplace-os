"""The v2-6 competitor API models (W3CA-07; frozen for Week 3; optional fields added in 3.1.0).

- `MarketAmount {amount, currency}`: a price exactly as the marketplace gave it. `amount` is
  decimal text (no sign, no exponent, at most 6 decimals) and `currency` an ISO 4217 code. Until
  the money question (A3a) is answered nothing is converted, rounded or turned into paise, so a
  non-INR amount is kept as given and the logic reports `cannot_measure: currency`.
- `ComparableItem {asin, title, brand?, product_type?, sales_rank?, browse_node?, price?,
  attributes[], cannot_measure[]}`: one comparable product (or the seller's own, as `own`). It
  carries no seller id, offer id or SKU: those never leave the reader.
- `FactSourceOut {source, at}` (3.1.0): where a fact comes from and when it was read or saved.
  `source` is documented text, not a closed list. An item carries `facts_source` (all but its
  price) and `price_source`, null when it is not known (never guessed). They are added when the
  answer is made and never stored inside an item: an older image refuses an unknown key there.
- `PriceRangeOut {min, median, max}` (3.1.0, `ComparableSetOut.price_range`): the comparables'
  prices alone, so a product with no price of its own still gets them.
- `PricePositionOut {min, median, max, own, own_price?, own_source?}`: the plain min/median/max of
  the comparables' prices and where the seller's own price sits (`below`, `within`, `above`), with
  that price and its source. No band, no fee. All use one currency and hold min <= median <= max (compared as Decimal, text kept).
- `ComparableSetOut {id, fetched_at, anchor_asin?, query[], own?, items[] (max 10), pricing,
  partial, price_range?, price_position?, cannot_measure[]}`: one stored refresh. Neither when
  `pricing` is `role_missing` (every comparable price comes from the Pricing role). `items` never
  repeat an ASIN and never hold `own.asin` or `anchor_asin` (the anchor is the seller's own item).
- `ResearchInsightsOut` (3.1.0, `ComparableSetOut.insights`): what the products show (`facts`,
  `usual_images`, `words`), what the seller's product lacks beside them (`gaps`), the `advice` and
  the `brief`, each row with its products, its source and its time. Worked out at each read, never
  stored. No value, sentence or picture of another product is in it, only counts and ASINs.
- `CompetitorsOut {listing_id, comparables?, cannot_measure[], last_refresh?}`: the listing's
  latest set, or null before the first refresh.
- `ProductResearchOut {product_id, comparables?, cannot_measure[], last_refresh?}` (3.1.0): the same
  for a product, with no listing needed. A size or colour answers with its style's research.
- `CompetitorRefreshOut {job_id, status, stopped?, finished_at?}`: the listing's newest refresh, so
  a client never calls a stopped or cancelled one finished.

Every model refuses unknown keys. Third-party text is capped (title 500, product type 64, other
text 200, at most 20 attributes with unique names). The attributes of an item are the facts Amazon's
catalog gives of it and its image count (V2 week 2 T20; the names: `adapters.market.FACT_NAMES`). `cannot_measure` is a closed list: a member added later is a MAJOR change
(RULES §11).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Final, Literal, Self, get_args
from uuid import UUID

from mkos_schemas.base import NonBlankStr, WireModel
from mkos_schemas.enums import JobState
from pydantic import AfterValidator, AwareDatetime, ConfigDict, Field, model_validator

__all__ = [
    "MAX_ADVICE",
    "MAX_ATTRIBUTES",
    "MAX_COMPARABLES",
    "MAX_QUERY_TERMS",
    "MAX_WORDS",
    "PRODUCT_TYPE_MAX",
    "TEXT_MAX",
    "TITLE_MAX",
    "AdviceOut",
    "BriefFactOut",
    "BriefOut",
    "BriefRefusedOut",
    "CannotMeasure",
    "ComparableAttribute",
    "ComparableItem",
    "ComparableSetOut",
    "CompetitorRefreshOut",
    "CompetitorsOut",
    "FactSourceOut",
    "GapOut",
    "MarketAmount",
    "PricePositionOut",
    "PriceRangeOut",
    "PricingState",
    "ProductResearchOut",
    "ResearchInsightsOut",
    "SeenFactOut",
    "SpecialFactOut",
    "TitleWordOut",
    "UsualImagesOut",
]

MAX_COMPARABLES: Final = 10
MAX_QUERY_TERMS: Final = 3
MAX_ATTRIBUTES: Final = 20
TITLE_MAX: Final = 500
TEXT_MAX: Final = 200
NAME_MAX: Final = 100
SOURCE_MAX: Final = 64  # as services/market_data/own_price.py (pinned by test)
# Amazon product types fit `^[A-Z0-9_]{1,64}$` (amazon/constants.py PRODUCT_TYPE_PATTERN), which
# also fits the engine's ComparableRef cap (100), so a stored value can always be passed on.
PRODUCT_TYPE_MAX: Final = 64
SENTENCE_MAX: Final = 1000
MAX_WORDS: Final = 20  # as services/market_data/title_words.py (pinned by test)
MAX_ADVICE: Final = 10

# Why a value could not be measured. `reviews` and `ratings` are always listed (no scraping);
# `product_type`: the anchor's product type is unknown, so the same-type filter was not applied;
# `sales_rank` / `price`: the marketplace gave none for the item; `currency`: a price is not in
# the listing's currency (kept as given, not compared); `too_few_prices`: fewer than 2 priced
# comparables, so no position; `pricing_role_missing`: the account did not grant the pricing
# read; `marketplace_unsupported`: the needed capability (`catalog_search` or `read_offer`) has
# access `no` or status `unsupported`; `marketplace_access_pending`: its access is `role_pending`
# (the same split as `unsupported_reason` in adapters/capabilities.py), or the marketplace refused
# a catalog read for the account's role.
CannotMeasure = Literal[
    "reviews",
    "ratings",
    "product_type",
    "sales_rank",
    "price",
    "currency",
    "too_few_prices",
    "pricing_role_missing",
    "marketplace_unsupported",
    "marketplace_access_pending",
]
PricingState = Literal["ok", "partial", "role_missing"]
PricePlace = Literal["below", "within", "above"]

Asin = Annotated[str, Field(pattern=r"^[A-Z0-9]{10}$")]
Title = Annotated[NonBlankStr, Field(max_length=TITLE_MAX)]
Text = Annotated[NonBlankStr, Field(max_length=TEXT_MAX)]
QueryTerm = Annotated[NonBlankStr, Field(max_length=TEXT_MAX)]


def _unique(values: list[str]) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError("values must be unique")
    return values


Reasons = Annotated[
    list[CannotMeasure],
    Field(max_length=len(get_args(CannotMeasure))),
    AfterValidator(_unique),
]


class _Out(WireModel):
    model_config = ConfigDict(extra="forbid")


class MarketAmount(_Out):
    amount: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,6})?$")]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ComparableAttribute(_Out):
    name: Annotated[NonBlankStr, Field(max_length=NAME_MAX)]
    value: Text


class FactSourceOut(_Out):
    source: Annotated[NonBlankStr, Field(max_length=SOURCE_MAX)] = Field(
        description=(
            "Where the fact comes from. `amazon_catalog`: Amazon's catalog. `amazon_price`: "
            "Amazon's price read. `amazon_listing`: the seller's own live offer on Amazon. "
            "`kuinn`: the value saved on the product in Kuinn. More can be added later: show an "
            "unknown one with a neutral text."
        )
    )
    at: AwareDatetime = Field(description="When the fact was read, or saved in Kuinn.")


class ComparableItem(_Out):
    asin: Asin
    title: Title
    brand: Text | None = None
    product_type: Annotated[NonBlankStr, Field(max_length=PRODUCT_TYPE_MAX)] | None = None
    sales_rank: Annotated[int, Field(ge=1)] | None = None
    browse_node: Text | None = None
    price: MarketAmount | None = None
    attributes: Annotated[list[ComparableAttribute], Field(max_length=MAX_ATTRIBUTES)] = Field(
        default_factory=list,
        description=(
            "What Amazon's catalog says of this product, each name at most once: `gender`, `fit`, "
            "`fabric`, `sleeve`, `pattern`, `gsm` (the fabric weight, a number), `neck`, `color` "
            "and `image_count` (how many pictures it has, without the swatch). A missing name is "
            "not known: never show it as 0 or as different. Always empty for `own` and in an "
            "older research. More names can be added later: leave an unknown one out."
        ),
    )
    cannot_measure: Reasons = Field(default_factory=list)
    facts_source: FactSourceOut | None = Field(
        default=None,
        description=(
            "The source of the title, brand, product type, sales rank, browse node and "
            "attributes. Null when it is not known."
        ),
    )
    price_source: FactSourceOut | None = Field(
        default=None,
        description="The source of `price`. Null when there is no price or it is not known.",
    )

    @model_validator(mode="after")
    def _a_price_source_has_its_price(self) -> Self:
        if self.price_source is not None and self.price is None:
            raise ValueError("price_source needs a price")
        return self

    @model_validator(mode="after")
    def _unique_attribute_names(self) -> Self:
        # Exact names: the engine's ComparableRef takes them as a name -> value map.
        names = [attribute.name for attribute in self.attributes]
        if len(names) != len(set(names)):
            raise ValueError("attribute names must be unique")
        return self


class PriceRangeOut(_Out):
    min: MarketAmount
    median: MarketAmount
    max: MarketAmount

    @model_validator(mode="after")
    def _one_currency_in_order(self) -> Self:
        if len({self.min.currency, self.median.currency, self.max.currency}) != 1:
            raise ValueError("min, median and max must use one currency")
        # Compared as Decimal only; the stored text is never rewritten (A3a).
        if not Decimal(self.min.amount) <= Decimal(self.median.amount) <= Decimal(self.max.amount):
            raise ValueError("prices must satisfy min <= median <= max")
        return self


class PricePositionOut(PriceRangeOut):
    own: PricePlace
    own_price: MarketAmount | None = Field(
        default=None, description="The seller's own price that was placed. Null when not kept."
    )
    own_source: FactSourceOut | None = Field(
        default=None, description="The source of `own_price`. Null when it is not known."
    )

    @model_validator(mode="after")
    def _own_price_is_in_the_range_currency(self) -> Self:
        if self.own_price is None:
            if self.own_source is not None:
                raise ValueError("own_source needs an own_price")
        elif self.own_price.currency != self.min.currency:
            raise ValueError("own_price must use the currency of min, median and max")
        return self


# What a research says beside the products (3.1.0; V2 week 2 T22, T24, T30, T31, T32), worked out
# when the page is read. The names of a state, result, kind, action or reason are documented texts.
Name = Annotated[NonBlankStr, Field(max_length=NAME_MAX)]
Sentence = Annotated[NonBlankStr, Field(max_length=SENTENCE_MAX)]
ProductCount = Annotated[int, Field(ge=1, le=MAX_COMPARABLES)]
Products = Annotated[list[Asin], Field(max_length=MAX_COMPARABLES), AfterValidator(_unique)]
FACT_NAME: Final = "`fit`, `fabric`, `sleeve`, `pattern`, `gsm`, `neck` or `color`."


class SeenFactOut(_Out):
    name: Name = Field(description=FACT_NAME)
    label: Name = Field(description="The fact in the seller's words, as `sleeve length`.")
    products: Products = Field(description="The ASINs of `items` that show it.")
    of: ProductCount = Field(description="How many products were looked at: `4 of 5`.")
    state: Name = Field(
        description=(
            "How it is with the seller's product. `in_text`: the listing text says it. `no_text`: "
            "the seller told it, and there is no listing text yet. `varies`: it differs between "
            "sizes or colours. `not_in_text`, `not_told`, `not_applicable`: see `gaps`. Show an "
            "unknown one as no state."
        )
    )
    source: FactSourceOut


class UsualImagesOut(_Out):
    count: Annotated[int, Field(ge=1)] = Field(
        description="The usual number of pictures: the middle one of the known counts."
    )
    products: Products = Field(description="The ASINs whose number of pictures is known.")
    of: ProductCount
    source: FactSourceOut


class TitleWordOut(_Out):
    text: Text
    products: Products = Field(description="The ASINs whose title uses it.")
    of: ProductCount
    in_facts: bool = Field(
        description=(
            "True: the word is true for the seller's product. False: it is not in the seller's "
            "facts. That does not mean that it is wrong."
        )
    )
    source: FactSourceOut


class GapOut(_Out):
    name: Name = Field(description=FACT_NAME)
    label: Name
    result: Name = Field(
        description=(
            "`not_in_text`: the seller told it, and the title, bullets and description do not say "
            "it. `not_told`: the seller did not tell it, or not for sure. `not_applicable`: it "
            "does not apply to this product, so there is nothing to do."
        )
    )
    text: Sentence
    products: Products
    of: ProductCount
    source: FactSourceOut


class AdviceOut(_Out):
    kind: Name = Field(
        description=(
            "`price`, `facts`, `photos`, `words` or `stand_out`. `facts` can come up to three "
            "times. Show an unknown one with its text alone."
        )
    )
    text: Sentence = Field(description="A fixed sentence in plain English, ready to show.")
    products: Products = Field(description="The ASINs of `items` it rests on.")
    action: Name | None = Field(
        default=None,
        description=(
            "Where the seller can act: `product_facts` (edit the product), `listing_text` (edit "
            "the listing) or `photos`. Null when there is nothing to open."
        ),
    )
    sources: Annotated[list[FactSourceOut], Field(min_length=1, max_length=3)]


class BriefFactOut(_Out):
    name: Name = Field(description=FACT_NAME)
    label: Name
    value: Text | None = Field(
        default=None,
        description=(
            "The seller's own value. Null: not told, so it is not to be written. It is never the "
            "value of another product."
        ),
    )
    value_source: FactSourceOut | None = None
    products: Products = Field(description="The ASINs that show this fact.")
    of: ProductCount
    source: FactSourceOut

    @model_validator(mode="after")
    def _a_value_has_its_source(self) -> Self:
        if (self.value is None) != (self.value_source is None):
            raise ValueError("a value and its source come together")
        return self


class SpecialFactOut(_Out):
    name: Name = Field(description=FACT_NAME)
    label: Name
    value: Text
    products: Products = Field(description="The ASINs that show the same value; often none.")
    source: FactSourceOut


class BriefOut(_Out):
    products: ProductCount = Field(description="How many similar products it rests on.")
    price_range: PriceRangeOut | None = None
    price_source: FactSourceOut | None = None
    usual_images: UsualImagesOut | None = None
    gaps: Annotated[list[GapOut], Field(max_length=MAX_ATTRIBUTES)] = Field(default_factory=list)
    facts_first: Annotated[list[BriefFactOut], Field(max_length=MAX_ATTRIBUTES)] = Field(
        default_factory=list,
        description="For the writer: the facts to show first, most shown first.",
    )
    allowed_words: Annotated[list[TitleWordOut], Field(max_length=MAX_WORDS)] = Field(
        default_factory=list,
        description="For the writer: words of similar titles that are true for this product.",
    )
    special: Annotated[list[SpecialFactOut], Field(max_length=MAX_ATTRIBUTES)] = Field(
        default_factory=list,
        description="For the writer: what the seller's product has and few of the others show.",
    )
    photo_advice: AdviceOut | None = None


class BriefRefusedOut(_Out):
    field: Name = Field(description="`facts_first`, `allowed_words` or `special`.")
    name: Text = Field(description="The fact, or the word, that stopped the brief.")
    why: Name = Field(
        description=(
            "`another_brand`: it holds the name of a brand of the research. `copied_text`: it has "
            "the same words as the title of another product."
        )
    )
    text: Sentence


class ResearchInsightsOut(_Out):
    facts: Annotated[list[SeenFactOut], Field(max_length=MAX_ATTRIBUTES)] = Field(
        default_factory=list,
        description="The facts that more than half of the products show, most shown first.",
    )
    usual_images: UsualImagesOut | None = Field(
        default=None,
        description="Null when fewer than 2 counts are known. Null is not known, never 0.",
    )
    words: Annotated[list[TitleWordOut], Field(max_length=MAX_WORDS)] = Field(
        default_factory=list,
        description=(
            "Words that products of at least 2 brands use in their titles, most used first. No "
            "brand of the research is among them."
        ),
    )
    text_note: Sentence | None = Field(
        default=None,
        description=(
            "Set when the product has no listing text yet. Then no gap is `not_in_text`. Null "
            "when there is a text."
        ),
    )
    gaps: Annotated[list[GapOut], Field(max_length=MAX_ATTRIBUTES)] = Field(default_factory=list)
    advice: Annotated[list[AdviceOut], Field(max_length=MAX_ADVICE)] = Field(default_factory=list)
    brief: BriefOut | None = Field(
        default=None, description="Null when it was refused: `brief_refused` says why."
    )
    brief_refused: BriefRefusedOut | None = None

    @model_validator(mode="after")
    def _a_brief_or_why_not(self) -> Self:
        if (self.brief is None) == (self.brief_refused is None):
            raise ValueError("exactly one of brief and brief_refused is set")
        return self


class ComparableSetOut(_Out):
    id: UUID
    fetched_at: AwareDatetime
    anchor_asin: Asin | None = None
    query: Annotated[list[QueryTerm], Field(max_length=MAX_QUERY_TERMS)] = Field(
        default_factory=list
    )
    own: ComparableItem | None = None
    items: Annotated[list[ComparableItem], Field(max_length=MAX_COMPARABLES)] = Field(
        default_factory=list
    )
    pricing: PricingState = Field(
        description=(
            "`role_missing`: Amazon refused the price read for this account, so no prices are "
            "shown. Connecting the same Amazon account again may help: it can be done while the "
            "account is still active, and a new refresh is not held for the long wait. "
            "`partial`: some prices could not be read."
        )
    )
    partial: bool
    price_range: PriceRangeOut | None = Field(
        default=None,
        description=(
            "The lowest, middle and highest price of `items`, with no own price needed. Null when "
            "too few items have a price, or when it was not worked out."
        ),
    )
    price_position: PricePositionOut | None = None
    cannot_measure: Reasons = Field(default_factory=list)
    insights: ResearchInsightsOut | None = Field(
        default=None,
        description=(
            "What the products show, what the seller's product lacks beside them, the advice and "
            "the brief. Worked out at each read from this research and the product as it is now. "
            "Null when `items` is empty or the product is gone."
        ),
    )

    @model_validator(mode="after")
    def _no_position_without_the_pricing_role(self) -> Self:
        if self.pricing == "role_missing" and (self.price_position or self.price_range):
            raise ValueError("no price_position or price_range when the pricing role is missing")
        return self

    @model_validator(mode="after")
    def _items_are_other_products_once(self) -> Self:
        asins = [item.asin for item in self.items]
        if len(asins) != len(set(asins)):
            raise ValueError("items must not repeat an ASIN")
        own = {a for a in (self.anchor_asin, self.own.asin if self.own else None) if a}
        if own & set(asins):
            raise ValueError("items must not hold the seller's own or anchor ASIN")
        return self


class CompetitorRefreshOut(_Out):
    job_id: UUID
    status: JobState
    stopped: Literal["no_item", "switch_off"] | None = Field(
        default=None,
        description=(
            "Set on a `succeeded` refresh that read nothing, so `comparables` is an earlier set "
            "or null. `no_item`: the listing has no item on Amazon yet. `switch_off`: competitor "
            "reads were turned off."
        ),
    )
    finished_at: AwareDatetime | None = None


class CompetitorsOut(_Out):
    listing_id: UUID
    comparables: ComparableSetOut | None = None
    cannot_measure: Reasons = Field(default_factory=list)
    last_refresh: CompetitorRefreshOut | None = Field(
        default=None,
        description=(
            "The newest refresh of this listing; null when there was none. After a `cancelled`, "
            "`failed` or `dead_letter` refresh, or one with `stopped` set, `comparables` is still "
            "the earlier set."
        ),
    )


class ProductResearchOut(_Out):
    product_id: UUID = Field(
        description=(
            "The product this research is about. For a size or a colour it is its style: a family "
            "has one research."
        )
    )
    comparables: ComparableSetOut | None = Field(
        default=None,
        description=(
            "The newest research; null before the first one. `anchor_asin` and `own` are always "
            "null. An empty `items` means that Amazon showed no similar product for the words in "
            "`query`, unless `partial` is true or its `cannot_measure` has "
            "`marketplace_unsupported` or `marketplace_access_pending`: then the search could not "
            "be done."
        ),
    )
    cannot_measure: Reasons = Field(
        default_factory=list,
        description=(
            "Why a new research cannot start now. `product_type`: the product has no category, or "
            "one that Kuinn cannot match to an Amazon type yet. Choose a category on the product."
        ),
    )
    last_refresh: CompetitorRefreshOut | None = Field(
        default=None,
        description=(
            "The newest refresh of this product; null when there was none. After a `cancelled`, "
            "`failed` or `dead_letter` refresh, or one with `stopped` set, `comparables` is still "
            "the earlier research."
        ),
    )
