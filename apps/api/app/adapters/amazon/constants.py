"""Amazon SP-API Listings Items constants (spec L5272; S20 T6; PLAN D1-D3; SI2 T7-T8).

Every wire name here is believed from the public SP-API documentation. They stay believed until
the production definitions are fetched (DW2-P): since DW2, `app.cli templates diff` checks them
against a stored Product Type Definition. They live only in this adapter (invariant 4): the
canonical listing has none.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from app.adapters.rates import Rate
from app.core.category_registry import DEFAULT_SEND, Registry, Send, registry, rows
from app.core.category_support import needs_definition

API_VERSION: Final = "2021-08-01"
ITEMS_PATH: Final = f"/listings/{API_VERSION}/items"
LANGUAGE_TAG: Final = "en_IN"
# SI2 D3: a sellable item (standalone, child) carries the seller's offer; a parent stays
# product-only. No stock or fulfilment data (D16: DL1).
REQUIREMENTS_SELLABLE: Final = "LISTING"
REQUIREMENTS_PARENT: Final = "LISTING_PRODUCT_ONLY"

# SI2 T7 (D4): the offer. Price and MRP are the seller's own values, sent with tax.
OFFER_ATTRIBUTE: Final = "purchasable_offer"
OUR_PRICE: Final = "our_price"
MRP_FIELD: Final = "maximum_retail_price"
CONDITION_ATTRIBUTE: Final = "condition_type"
CONDITION_NEW: Final = "new_new"
CURRENCY: Final = "INR"
MAX_MONEY: Final = Decimal("9999999999.99")
REQUIRED_FACTS: Final = ("mrp", "selling_price", "manufacturer", "country_of_origin", "brand_name")
# SI12 B7 (PLAN D7, CP-D1): the other dictionary keys Amazon needs before it accepts a listing,
# shown to the seller as "Needed" (key None: every category). `identifier`: a barcode or the GTIN
# exemption (SI5, `services/product_identifier.py`); `gender`: the Kurta set and T-shirt product
# types send target_gender, department and age_range_description from it (SI8).
# Package (client item 15, 2026-11-11): the packed box as shipped, which Amazon uses for
# shipping and fees; asked of every category, sent on sellable items when given.
# W3C-07: the per-category needs are the registry rows' `extra_needs.amazon`
# (app/core/data/category_registry.json); the every-category ones stay here.
EVERY_CATEGORY_NEEDS: Final = ("identifier", "package_dimensions", "package_weight")


def extra_needs(reg: Registry) -> dict[str | None, tuple[str, ...]]:
    """`None`: every category; then each row with Amazon needs of its own, in file order."""
    return {None: EVERY_CATEGORY_NEEDS} | {
        row.slug: row.extra_needs.amazon for row in rows(reg) if row.extra_needs.amazon
    }


EXTRA_NEEDS: Final[Mapping[str | None, tuple[str, ...]]] = MappingProxyType(extra_needs(registry()))


# Client feedback 11 Nov (item 5): the plain name of each seeded Amazon product type, shown beside
# the type itself in the category picker ("On Amazon: Kurta (KURTA)"). A type missing here reads
# as words from its code. W3C-07: the registry's `product_types.amazon` names.
def product_type_names(reg: Registry) -> dict[str, str]:
    return {name: t.name for name, t in reg.product_types.amazon.items()}


PRODUCT_TYPE_NAMES: Final[Mapping[str, str]] = MappingProxyType(product_type_names(registry()))
# Client feedback item 5 (2026-11-12): the Amazon browse node a category's listings ask for. The
# node id is the category template's `external_category_id` (the mapping table of spec [71]);
# each item sends it as `recommended_browse_nodes` when it is set. A browse node id is digits
# only; anything else is never sent. No Amazon.in (A21TJRUUN4KGV) node id is in the repo yet:
# every seeded template keeps NULL until someone with Seller Central reads them, see
# docs/runbooks/PTD-REFRESH.md "Browse nodes".
BROWSE_NODE_ATTRIBUTE: Final = "recommended_browse_nodes"
BROWSE_NODE_PATTERN: Final = r"^[0-9]{1,20}$"
# SI2 T8: the second Amazon field the one manufacturer fact feeds (name and address)
MANUFACTURER_CONTACT: Final = "manufacturer_contact_information"
# 28 December: Amazon.in asks for the manufacturer contact, the packer contact and the HSN code on
# every listing. No Amazon page we read names the attributes: the names come from integration guides
# and sheet templates, so each is sent only where the stored definition declares it (`compliance`).
# The manufacturer contact is also seen under the second name; the definition says which one it is.
RTIP_MANUFACTURER_CONTACT: Final = "rtip_manufacturer_contact_information"
PACKER_CONTACT: Final = "packer_contact_information"
EXTERNAL_PRODUCT_INFORMATION: Final = "external_product_information"
COMPLIANCE_ATTRIBUTES: Final = frozenset(
    {RTIP_MANUFACTURER_CONTACT, PACKER_CONTACT, EXTERNAL_PRODUCT_INFORMATION}
)
# SI5 B2 (PLAN §2.7): a sellable item's barcode, or the seller's GTIN exemption (never both,
# never on a parent). Our identifier type -> Amazon's `type` spelling.
EXTERNAL_ID_ATTRIBUTE: Final = "externally_assigned_product_identifier"
EXEMPTION_ATTRIBUTE: Final = "supplier_declared_has_product_identifier_exemption"
IDENTIFIER_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {"ean": "ean", "upc": "upc", "gtin": "gtin"}
)

# Client item 15 (2026-11-11): the packed box as shipped, on a sellable item only (a parent is
# never shipped). `item_package_dimensions` is one entry of `length`, `width` and `height`, each
# `{value, unit}` (the same shape as the stored LAMP `item_dimensions`); our breadth is Amazon's
# width. `item_package_weight` is `{value, unit}`, the measurement shape the tshirts template
# already sends for `item_weight`. Sent only with all three sides; the weight on its own. Units
# are fixed: the products table stores cm and g. Believed until `templates diff` runs on the real
# LISTING definitions (DL-A); `drift.sellable_names` lists both.
PACKAGE_DIMENSIONS: Final = "item_package_dimensions"
PACKAGE_WEIGHT: Final = "item_package_weight"
PACKAGE_LENGTH_UNIT: Final = "centimeters"
PACKAGE_WEIGHT_UNIT: Final = "grams"

# SI8 T3: the identity attributes. Believed (names, entry shapes and the audience values) until
# the real LISTING definitions are stored and `templates diff` checks them (SI8 DL-A).
BRAND_ATTRIBUTE: Final = "brand"
MODEL_NUMBER: Final = "model_number"
PART_NUMBER: Final = "part_number"
TARGET_GENDER: Final = "target_gender"
DEPARTMENT: Final = "department"
AGE_RANGE: Final = "age_range_description"
AUDIENCE_ATTRIBUTES: Final = (TARGET_GENDER, DEPARTMENT, AGE_RANGE)
AUDIENCE: Final[Mapping[str, Mapping[str, str]]] = MappingProxyType(
    {
        gender: MappingProxyType(dict(zip(AUDIENCE_ATTRIBUTES, values, strict=True)))
        for gender, values in {
            "women": ("female", "Women", "Adult"),
            "men": ("male", "Men", "Adult"),
            "unisex": ("unisex", "Unisex", "Adult"),
            "girls": ("female", "Girls", "Kid"),
            "boys": ("male", "Boys", "Kid"),
            "baby": ("unisex", "Baby", "Baby"),
        }.items()
    }
)
"""`products.gender` -> the three Amazon audience attributes (SI8 PLAN §2.2; believed, DL-A)."""


# The two of them that do not say the gender back in the seller's words ("Adult" and "female" for
# women), so a read must not take them for the value of the `gender` fact; the department does.
AUDIENCE_NOT_THE_FACT: Final = frozenset({TARGET_GENDER, AGE_RANGE})


def audience_types(reg: Registry) -> frozenset[str]:
    """The registry's Amazon product types with `audience: true`."""
    return frozenset(name for name, t in reg.product_types.amazon.items() if t.audience)


def send_states(reg: Registry) -> Mapping[str, Send]:
    """The registry's `send` of each Amazon product type (W3C-20); `send_of` reads a type the
    registry does not name as `guarded`."""
    return MappingProxyType({name: t.send for name, t in reg.product_types.amazon.items()})


def ptd_required(reg: Registry) -> frozenset[str]:
    """The registry's Amazon product types whose `send` needs a stored definition (W3C-19: the one
    mapping, `category_support.needs_definition`; not `unguarded`)."""
    return frozenset(
        name for name, t in reg.product_types.amazon.items() if needs_definition(t.send)
    )


AUDIENCE_PRODUCT_TYPES: Final = audience_types(registry())
"""The apparel product types that send (and need) the audience (the registry's `audience`)."""
PTD_REQUIRED_PRODUCT_TYPES: Final = ptd_required(registry())
"""Feedback 17 Nov: the product types whose attribute names are believed only (the bottomwear
types today: the registry's `send` is not `unguarded`). Check and publish refuse them
(`CATEGORY_NOT_MAPPED`) until a stored LISTING definition exists for the type; draft, generate and
edit stay open. The stored definition comes from the owner's PTD refresh; making a type
`unguarded` is a reviewed registry change, no code change."""
SEND_STATES: Final[Mapping[str, Send]] = send_states(registry())
"""W3C-20: the three-state Amazon definition guard's input, per registered product type."""


def send_of(product_type: str | None) -> Send:
    """The shipped registry's send state of `product_type`; an unregistered type (or none) is
    `guarded` (`category_registry.send_state`)."""
    return SEND_STATES.get(product_type, DEFAULT_SEND) if product_type else DEFAULT_SEND


PTD_REQUIRED_MESSAGE: Final = "Kuinn can draft this category now; sending it to Amazon opens soon."
TEXT_IDENTITY: Final = frozenset({BRAND_ATTRIBUTE, DEPARTMENT, AGE_RANGE})
"""The identity attributes whose entries carry `language_tag`."""
ITEM_NAME_MAX: Final = 200
"""The child title limit when no stored definition gives `item_name.maxLength` (SI8 T5)."""

# C6: canonical content and keyword paths -> Amazon attributes
CONTENT_FIELDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "content.title": "item_name",
        "content.bullets": "bullet_point",
        "content.description": "product_description",
    }
)
KEYWORD_ATTRIBUTE: Final = "generic_keyword"
KEYWORD_PATHS: Final = ("keywords.search_terms", "keywords.hidden_terms")
MAIN_IMAGE: Final = "main_product_image_locator"
OTHER_IMAGES: Final = tuple(f"other_product_image_locator_{i}" for i in range(1, 9))
MAX_IMAGES: Final = 1 + len(OTHER_IMAGES)

# C10: the neutral variation vocabulary (DATABASE.md:416, ADR-0007:20) -> axes -> Amazon theme
NEUTRAL_THEME_AXES: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "size": frozenset({"size"}),
        "color": frozenset({"color"}),
        "size_color": frozenset({"size", "color"}),
    }
)
AMAZON_THEMES: Final[Mapping[frozenset[str], str]] = MappingProxyType(
    {
        frozenset({"size"}): "SIZE",
        frozenset({"color"}): "COLOR",
        frozenset({"size", "color"}): "SIZE/COLOR",
    }
)
# SI13 (CP-D11): the Amazon attributes a theme axis may be asked under (a child missing one is
# filled from its own variant value, `fill_variant_axis`)
AXIS_ATTRIBUTES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {"size": ("size", "size_name"), "color": ("color", "color_name")}
)
THEME_ATTRIBUTE: Final = "variation_theme"
PARENTAGE_ATTRIBUTE: Final = "parentage_level"
RELATIONSHIP_ATTRIBUTE: Final = "child_parent_sku_relationship"
VARIATION_ATTRIBUTES: Final = (THEME_ATTRIBUTE, PARENTAGE_ATTRIBUTE, RELATIONSHIP_ATTRIBUTE)

# D3: the outbound limiter's default rates, calls per second per (account, operation). Believed
# from the published Listings Items quotas (5 req/s burst 10); 1/s is the safe start. DW1.
# SI11: `put_preview` (VALIDATION_PREVIEW) has its own bucket: Amazon publishes a separate, larger
# preview quota (20 req/s per app, F:60); 1/s per account is the safe start.
# SI13 (CP-D15): `catalog_search` (Catalog Items 2022-04-01 searchCatalogItems; Amazon publishes
# 2 req/s) and `restrictions_get` (Listings Restrictions 2021-08-01 getListingsRestrictions; Amazon
# publishes 5 req/s) start at 1/s per account, the read-only pre-check inside the dry-run job.
#
# v2-1 T3 (AC5, AC9; D15; SP-API-FACTS §2.2-2.3): the read operations of the catalog import, the
# listing searches and the keyword search. Each starts at or below Amazon's published rate:
# - `listings_search`: searchListingsItems (Listings Items 2021-08-01), Amazon publishes 5 req/s
#   burst 5; 1/s per account.
# - `report_create`: createReport (Reports 2021-06-30), Amazon publishes 0.0167 req/s burst 15;
#   exactly 1 call per 60 s per account.
# - `report_get`: getReport, Amazon publishes 2 req/s burst 15; 1/s per account.
# - `report_document_get`: getReportDocument, Amazon publishes 0.0167 req/s burst 15; exactly 1
#   call per 60 s per account.
# - `catalog_keyword_search`: searchCatalogItems by keywords (Catalog Items 2022-04-01), Amazon
#   publishes 2 req/s burst 2; 1/s per account, its own bucket beside the barcode search.
#
# v2-6 W3CA-16 (SP-API-FACTS §2.3-2.4; docs/v2/SP-API-ROLES.md): the competitor reads, both GET,
# so no POST_READ_ROUTES entry. Each starts at or below Amazon's published rate:
# - `catalog_item_get`: getCatalogItem (Catalog Items 2022-04-01), Amazon publishes 2 req/s burst 2;
#   1/s per account.
# - `pricing_competitive_get`: getCompetitivePricing (Product Pricing v0), Amazon publishes
#   0.5 req/s burst 1; 1 call per 3 s per account, `spaced` (each sent at its window's end), so
#   two sends are at least 3 s apart from any phase and with some network jitter (W3CA-27).
#
# V2 week 2 T01, the staff report `ops catalog-fields` only (GET):
# - `pricing_item_offers_get`: getItemOffers (Product Pricing v0), one ASIN a call, Amazon
#   publishes 0.5 req/s burst 1; paced as `pricing_competitive_get`, in its own bucket.
OPERATIONS: Final = (
    "put",
    "patch",
    "get",
    "put_preview",
    "catalog_search",
    "restrictions_get",
    "listings_search",
    "report_create",
    "report_get",
    "report_document_get",
    "catalog_keyword_search",
    "catalog_item_get",
    "pricing_competitive_get",
    "pricing_item_offers_get",
)
RATES: Final[Mapping[str, int | Rate]] = MappingProxyType(
    {
        "put": 1,
        "patch": 1,
        "get": 1,
        "put_preview": 1,
        "catalog_search": 1,
        "restrictions_get": 1,
        "listings_search": 1,
        "report_create": Rate(1, 60),
        "report_get": 1,
        "report_document_get": Rate(1, 60),
        "catalog_keyword_search": 1,
        "catalog_item_get": 1,
        "pricing_competitive_get": Rate(1, 3, spaced=True),
        "pricing_item_offers_get": Rate(1, 3, spaced=True),
    }
)
# v2-1: the listing snapshot read is the V1 item GET plus `offers` (getListingsItem
# `includedData`); only a sync the worker asks for a snapshot sends it, on the same `get` op.
LISTINGS_INCLUDED_SNAPSHOT: Final = "summaries,attributes,issues,offers"
# V2 week 2 T43 (in place of v2-1 D3): the read of one listing asks for its stock too, so an alert
# can say "out of stock". The search read (`LISTINGS_INCLUDED_SNAPSHOT`) does not.
LISTING_INCLUDED_SNAPSHOT: Final = f"{LISTINGS_INCLUDED_SNAPSHOT},fulfillmentAvailability"
# v2-1 T3: searchListingsItems by SKU (the seller in the path, at most 20 SKUs a call, one page of
# 20; the reply carries attributes and offers, so it gets its own 4 MiB body cap)
LISTINGS_SEARCH_PATH: Final = f"{ITEMS_PATH}/{{sellerId}}"
LISTINGS_SEARCH_PAGE_SIZE: Final = 20
LISTINGS_SEARCH_MAX_IDENTIFIERS: Final = 20
LISTINGS_SEARCH_MAX_PAGES: Final = 2
LISTINGS_SEARCH_MAX_BODY: Final = 4 * 1024 * 1024
# v2-1 T3: the Reports API 2021-06-30 (the merchant-listings export of the catalog import)
REPORTS_API_VERSION: Final = "2021-06-30"
REPORTS_PATH: Final = f"/reports/{REPORTS_API_VERSION}/reports"
REPORT_DOCUMENTS_PATH: Final = f"/reports/{REPORTS_API_VERSION}/documents"
MERCHANT_LISTINGS_REPORT: Final = "GET_MERCHANT_LISTINGS_ALL_DATA"
ALLOWED_REPORT_TYPES: Final = frozenset({MERCHANT_LISTINGS_REPORT})
# v2-1 T5 (AC2; PLAN D2 (b), VD 33(c)): the publish kill switch's POST allow-list. While
# AMAZON_PUBLISH_ENABLED is false only a GET or one of these exact (operation, method, path
# template) triples, built by the client's single POST-read builder, may be sent. It holds ONLY
# createReport, whose body the client pins to `ALLOWED_REPORT_TYPES` (switch on or off). Any
# other POST read (pricing, fees) needs its own owner OK and its own entry.
POST_READ_ROUTES: Final[frozenset[tuple[str, str, str]]] = frozenset(
    {("report_create", "POST", REPORTS_PATH)}
)
REPORT_MAX_WIRE: Final = 32 * 1024 * 1024
REPORT_MAX_DECODED: Final = 64 * 1024 * 1024
REPORT_POLL_S: Final = 15
REPORT_WAIT_S: Final = 600
# v2-1 T3: the catalog import's bounds (NAMES; PLAN B9 cost bounds)
MAX_CATALOG_SKUS: Final = 10_000
MAX_SINGLE_GETS: Final = 200
MAX_EXTRA_SEARCH_CALLS: Final = 200
CATALOG_IMPORT_BUDGET_S: Final = 2_400
CATALOG_IMPORT_COOLDOWN_S: Final = 86_400
# v2-1 T11: searchCatalogItems by keywords (v2-6 market data)
CATALOG_KEYWORD_INCLUDED: Final = "summaries,classifications,salesRanks,attributes"
# W3CA-18: the `includedData` names searchCatalogItems and getCatalogItem document (SP-API-FACTS
# §2.3); a caller's own `included` for the keyword search may name only these
CATALOG_INCLUDED_DATA: Final = frozenset(
    {
        "attributes",
        "classifications",
        "dimensions",
        "identifiers",
        "images",
        "productTypes",
        "relationships",
        "salesRanks",
        "summaries",
        "vendorDetails",
    }
)
CATALOG_MAX_KEYWORDS: Final = 20
CATALOG_MAX_CLASSIFICATIONS: Final = 20
CATALOG_API_VERSION: Final = "2022-04-01"
CATALOG_PATH: Final = f"/catalog/{CATALOG_API_VERSION}/items"
# v2-6 W3CA-16: getCatalogItem for one ASIN, and getCompetitivePricing (Product Pricing v0). The
# product type is read only from `productTypes`, never from `summaries` (SP-API-FACTS §2.3).
# No `attributes`: the own item's facts are the seller's own, never read back from the catalog.
CATALOG_ITEM_PATH: Final = f"{CATALOG_PATH}/{{asin}}"
CATALOG_ITEM_INCLUDED: Final = "summaries,classifications,salesRanks,productTypes"
# V2 week 2 T12: the comparable search also asks which family an item belongs to, in the same
# call. In Amazon's own sample this is about 0.2 KB more on about 1.4 KB an item (4 KB on a page
# of 20). A parent lists its children, about 13 bytes each: a page of 20 parents with 2,000
# children each stays under 1 MiB (pinned by test).
# V2 week 2 T20: and the attributes and images, still in the one call (searchCatalogItems takes
# these names together; Amazon's own sample answers so). In that sample they are about 10 KB more
# an item, 200 KB on a page of 20, and long texts make it more, so the keyword search has its own
# reply cap, as the listings search has: about 200 KB an item. Not seen on amazon.in yet: when it
# refuses the call with them, or its reply passes the cap, the search is made once more without.
CATALOG_SEARCH_PLAIN: Final = f"{CATALOG_ITEM_INCLUDED},relationships"
CATALOG_SEARCH_INCLUDED: Final = f"{CATALOG_SEARCH_PLAIN},attributes,images"
CATALOG_SEARCH_MAX_BODY: Final = 4 * 1024 * 1024
PRICING_V0_VERSION: Final = "v0"
COMPETITIVE_PRICE_PATH: Final = f"/products/pricing/{PRICING_V0_VERSION}/competitivePrice"
# W3CA-17: Kuinn's own bound on the ASINs one getCompetitivePricing call carries (the reply's
# `payload` is a PriceList of at most 20, CODE-PLAN MX-2; Amazon's per-call maximum for `Asins` is
# not recorded in docs/v2/SP-API-ROLES.md). The item type is always `Asin`: no SKU is ever sent.
COMPETITIVE_PRICE_MAX_ASINS: Final = 20
COMPETITIVE_PRICE_ITEM_TYPE: Final = "Asin"
# V2 week 2 T01: getItemOffers for one ASIN, new condition
# https://developer-docs.amazon.com/sp-api/reference/getitemoffers (read 2026-12-28)
ITEM_OFFERS_PATH: Final = f"/products/pricing/{PRICING_V0_VERSION}/items/{{asin}}/offers"
ITEM_OFFERS_CONDITION: Final = "New"
RESTRICTIONS_PATH: Final = f"/listings/{API_VERSION}/restrictions"
CATALOG_MAX_IDENTIFIERS: Final = 20  # searchCatalogItems takes up to 20 identifiers per call
CATALOG_INCLUDED: Final = "summaries,identifiers"
# searchCatalogItems pages: pageSize default 10, max 20; `pagination.nextToken` -> `pageToken`
# https://developer-docs.amazon.com/sp-api/reference/searchcatalogitems
CATALOG_PAGE_SIZE: Final = 20
CATALOG_MAX_PAGES: Final = 5  # one EAN can match several ASINs; past this the search is partial
RESTRICTION_CONDITION: Final = "new_new"
# The Amazon connection check (`app.workers.amazon_check`): Sellers API v1
# getMarketplaceParticipations, a read with no query and no seller in the path. Believed from the
# public docs (Amazon publishes 0.016 req/s, burst 15).
# https://developer-docs.amazon.com/sp-api/reference/getmarketplaceparticipations
PARTICIPATIONS_PATH: Final = "/sellers/v1/marketplaceParticipations"

# The issue severities and the summary states SP-API answers with.
ACCEPTED: Final = "ACCEPTED"
INVALID: Final = "INVALID"
BUYABLE: Final = "BUYABLE"
DISCOVERABLE: Final = "DISCOVERABLE"

# DW2: the Product Type Definitions API (2020-09-01). Only `getDefinitionsProductType` is used.
PTD_API_VERSION: Final = "2020-09-01"
PTD_PATH: Final = f"/definitions/{PTD_API_VERSION}/productTypes"
PTD_LOCALE: Final = "en_IN"
# decision 2: store and validate what is sent. SI2 D3: two definitions per product type, the
# `LISTING` one for sellable items (the `templates refresh|diff` default) and the PRODUCT_ONLY
# one for a family's parent.
PTD_REQUIREMENTS: Final = REQUIREMENTS_SELLABLE
PTD_PARENT_REQUIREMENTS: Final = REQUIREMENTS_PARENT
PTD_REQUIREMENTS_VALUES: Final = ("LISTING", "LISTING_PRODUCT_ONLY", "LISTING_OFFER_ONLY")
PTD_OPERATIONS: Final = ("ptd_get",)
# Believed: Amazon publishes 5 req/s; 1/s is the safe start for a one-shot staff command.
PTD_RATES: Final[Mapping[str, int]] = MappingProxyType({"ptd_get": 1})
PRODUCT_TYPE_PATTERN: Final = r"^[A-Z0-9_]{1,64}$"
SCHEMA_MAX_BODY: Final = 16 * 1024 * 1024
MAX_SCHEMA_ERRORS: Final = 50
