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
5. **Not verified yet:** whether the Product Fees API answers for amazon.in (India is not named on the
   fees page), pricing answers on a live India account, report processing time for the merchant
   listings report, and whether an old refresh token keeps its earlier roles after a role is added.

## Developer-profile request

No profile change is needed for Week 1. Adding **Brand Analytics** is the only open request, and it
is only useful once a brand has Brand Registry. A person with Seller Central access files it.

| Request | Filed by | Date | Request id | Status |
|---|---|---|---|---|
| Add Brand Analytics role | (owner or Yash) | | | not filed: waits on the founder's Brand Registry answer |
