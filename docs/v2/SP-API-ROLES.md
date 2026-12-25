# V2: Amazon SP-API operations, roles and status

Task M1-05 (roles half) of the V2 Week 1 plan. One row per Selling Partner API operation that V2
calls now or will call later, the developer-profile role that is enough for it, and whether the
Kuinn application holds that role today.

- Marketplace: amazon.in, marketplace id `A21TJRUUN4KGV` (served by the EU regional endpoint). The
  code already uses this id (`apps/api/app/core/config.py:346`).
- Roles held today (approved 5 Nov 2026): **Product Listing**, **Pricing**, **Inventory and Order
  Tracking**. **Brand Analytics is not held.**
- Sources: Amazon's public SP-API documentation (role mappings for operations and report types, the
  deprecation schedule, the reauthorisation page), read on 4 Dec 2026, and the V1 go-live record.

## Operations

| V2 task | Operation | Version | Rate (burst) | Role that is enough | Held | Brands connected before 5 Nov must re-authorise |
|---|---|---|---|---|---|---|
| Snapshot read (M2-02) | `getListingsItem` (includedData: summaries, attributes, issues, offers) | 2021-08-01 | 5/s (10) | Product Listing | yes | no |
| Listing Health check C04 (category and brand approval) | `getListingsRestrictions` (by the listing's own ASIN, condition `new_new`) | 2021-08-01 | 5/s (10) | Product Listing | yes | no |
| Catalog import (Week 2) | `searchListingsItems` (by SKU, 20 per page) | 2021-08-01 | 5/s (5) | Product Listing | yes | no |
| Catalog import (Week 2) | `createReport` / `getReport` / `getReportDocument` for `GET_MERCHANT_LISTINGS_ALL_DATA` | 2021-06-30 | per Reports API | Product Listing (report type) | yes | no |
| Competitors (Weeks 3-4) | `searchCatalogItems` (keywords, classification), `getCatalogItem` | 2022-04-01 | 2/s (2) | Product Listing | yes | no |
| Competitors (Weeks 3-4) | `getItemOffersBatch` | v0 | 0.1/s (1) | Pricing or Product Listing | yes | no |
| Competitors (Weeks 3-4) | `getCompetitivePricing`, `getPricing` | v0 | 0.5/s (1) | Pricing or Product Listing | yes | no |
| Competitors (Weeks 3-4) | `getCompetitiveSummary` | 2022-05-01 | 0.033/s (1) | **Pricing only** | yes | **yes** |
| Profit calculator (Weeks 3-4) | `getMyFeesEstimateForSKU`, `getMyFeesEstimateForASIN` | v0 | 1/s (2) | Product Listing | yes | no |
| Profit calculator (Weeks 3-4) | `getMyFeesEstimates` (batch) | v0 | 0.5/s (1) | Product Listing | yes | no |
| Keyword demand (stretch) | Brand Analytics reports: Search Query Performance, Search Catalog Performance | 2021-06-30 | per Reports API | **Brand Analytics** + Brand Registry per brand | **no** | **yes, every brand**, after the role is added |

## What this means

1. **Week 1 needs no new role.** The snapshot read uses `getListingsItem`, which Product Listing
   already covers.
2. **Listing search stops at 1,000 SKUs.** An unfiltered `searchListingsItems` cannot enumerate a
   larger catalog, so the catalog import lists SKUs from the merchant listings report first, then
   reads content by SKU, 20 per call.
3. **Pricing-only calls need re-authorisation.** Amazon asks a seller to reauthorise "anytime you add
   a role". Brands that connected before 5 Nov granted only the older roles, so they must reconnect
   before `getCompetitiveSummary` works for them. The other competitor and fee calls work on Product
   Listing alone.
4. **Brand Analytics is not held.** Keyword search volumes need the role on the developer profile,
   Brand Registry for each brand, and every brand to re-authorise. Until then V2 keywords are
   content-based only.
5. **C04 asks Amazon by ASIN.** A scan that reads the live listing asks `getListingsRestrictions`
   for the ASIN Amazon gave it (a family's parent: its first size's). Only an empty list is a
   pass; `APPROVAL_REQUIRED` and `NOT_ELIGIBLE` fail; anything else, and every error, is "not
   measured". A draft has no ASIN, so C04 does not apply to it. Amazon documents the answer for
   creating a listing on the ASIN; how it answers for one the seller already lists is not verified
   on a live amazon.in account. Read 25 Dec 2026: the public model
   `listingsRestrictions_2021-08-01.json`, `/docs/get-listings-restrictions` (updated 2026-09-30)
   and `/docs/role-mappings` (updated 2026-10-28).
6. **Not verified yet:** whether the Product Fees API answers for amazon.in (India is not named on the
   fees page), pricing answers on a live India account, report processing time for the merchant
   listings report, and whether an old refresh token keeps its earlier roles after a role is added.

## Competitor reads in Week 3 (W3CA-02)

Which of the competitor operations above Week 3 calls, and on what terms. Week 3 calls only the
two GET reads; every POST pricing operation stays out (the publish kill switch's POST allow-list
stays exactly `report_create`, `apps/api/app/adapters/amazon/constants.py` `POST_READ_ROUTES`).

| Operation | Version | Method and path | Kuinn op | Amazon rate (burst) | Kuinn rate per account | Role that is enough | Re-authorise | Week 3 |
|---|---|---|---|---|---|---|---|---|
| `searchCatalogItems` (keywords) | 2022-04-01 | `GET /catalog/2022-04-01/items` | `catalog_keyword_search` (v2-1) | 2/s (2) | 1/s | Product Listing | no | used (comparable search) |
| `getCatalogItem` | 2022-04-01 | `GET /catalog/2022-04-01/items/{asin}` | `catalog_item_get` | 2/s (2) | 1/s | Product Listing | no | used (the anchor ASIN's product type and browse node) |
| `getCompetitivePricing` | v0 | `GET /products/pricing/v0/competitivePrice` | `pricing_competitive_get` | 0.5/s (1) | 1 call per 3 s, sent at its window end | Pricing or Product Listing | no | used (Kuinn sends at most 20 ASINs a call, W3CA-17; Amazon's per-call maximum is not recorded here) |
| `getCompetitiveSummary` | 2022-05-01 | `POST /batches/products/pricing/2022-05-01/items/competitiveSummary` | none | 0.033/s (1) | none | **Pricing only** | **yes**, brands connected before 5 Nov | left out: a POST, needs its own owner OK (breakdown Q4) |
| `getItemOffersBatch` | v0 | `POST /batches/products/pricing/v0/itemOffers` | none | 0.1/s (1) | none | Pricing or Product Listing | no | not used |

Sources, with the dates they were read:

- Rates, paths and parameters: the public SP-API models (`amzn/selling-partner-api-models`, branch
  `main`, commit `d2f82d9afd`, 2026-12-03), files `catalogItems_2022-04-01.json`,
  `productPricingV0.json` and `productPricing_2022-05-01.json`, as recorded in the local research
  note `docs/plans/v2-research/SP-API-FACTS.md` sections 2.3 and 2.4 (read 2026-12-04; that note
  is kept outside git).
- Roles: Amazon's "Role Mappings for SP-API Operations" page (developer-docs.amazon.com/sp-api,
  `/docs/role-mappings`, page updated 2026-10-28), read 2026-12-04.
- Re-authorisation: Amazon's "Reauthorize Applications" page (`/docs/reauthorize-applications`,
  page updated 2026-11-18), read 2026-12-04, and the V1 go-live record (roles approved 5 Nov).
- Deprecation: the SP-API Deprecation Schedule (`/docs/sp-api-deprecations`, page updated
  2026-09-09), checked 2026-12-04, lists no v0 pricing operation. The v0 Catalog `getCatalogItem`
  was removed on 2025-04-24, so only the 2022-04-01 version is used. A fresh check needs a person.
- Kuinn rates: the outbound limiter counts whole calls, so each Kuinn rate is at or below Amazon's
  published rate (`apps/api/app/adapters/amazon/constants.py` `RATES`).

**Not verified:**

- that `getCompetitivePricing` and `getCatalogItem` answer on a live amazon.in account (the role
  rows name the EU region, which serves India; no live India call has been made);
- whether an old refresh token keeps its earlier roles after a role is added;
- the per-ASIN reply shapes on amazon.in (currency, missing prices). Until the money question
  (A3a) is answered, Kuinn keeps Amazon's amount exactly as given, with its currency.

Flipkart and the three staged marketplaces: their competitor reads are pending MKT-07 (the single
public-docs evidence task); nothing is claimed for them here.

## Developer-profile request

No profile change is needed for Week 1. Adding **Brand Analytics** is the only open request, and it
is only useful once a brand has Brand Registry. A person with Seller Central access files it.

| Request | Filed by | Date | Request id | Status |
|---|---|---|---|---|
| Add Brand Analytics role | (owner or Yash) | | | not filed: waits on the founder's Brand Registry answer |
