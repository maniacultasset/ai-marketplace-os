# V2: API capability matrix (45 seeded cells)

Task M1-05 (capabilities half) of the V2 Week 1 plan, tech-lead doc section 2.11. What each
marketplace's API lets Kuinn read and write, and how far each capability is validated: 5
marketplaces x 9 capabilities = **45 cells**, seeded into `marketplace_capabilities` by
`python -m app.cli capabilities load` (the migrate job runs it on every deploy; prod loaded the 45
cells with migration 0046 on 8 Dec 2026). Source of truth: `apps/api/app/db/seed_data/
marketplace_capabilities.json` (contract type `MarketplaceCapabilities`,
`mkos_schemas.marketplace_config`); this page describes it, and a meta test
(`apps/api/tests/meta/test_launch_matrix.py`) keeps the table below equal to the seed.

## How a cell is read

- **access**: `yes` (Kuinn holds the role or credentials), `role_pending` (it exists but we do not
  hold it yet), `no` (Kuinn has no route to such an API: no public documentation was found, or
  the API is partner-gated and Kuinn holds no access; the cell's `restrictions` say which and the
  date checked, Q35). `no` always means `unsupported`.
- **status**: the contract's `SupportLevel`, worst first: `unsupported` · `limited` ·
  `api_validated` · `schema_validated` · `sandbox_tested` · `live_tested`. The seed is
  conservative: **no cell is `live_tested`** without a cited live-test record.
- A capability is **usable** only with access `yes` and a status above `unsupported`
  (`CapabilityMatrix.usable`, `apps/api/app/adapters/capabilities.py`). A missing row reads as
  `unsupported` (fail closed).
- **What it gates**: V2 Listing Health only. A check whose capability is not usable is sent as
  `no_data` with the reason "Not measured: ..." (C01, C02, C04, C05, K06 below). A usable cell is
  not yet a measured check: C04 is `no_data` in a scan that made no live read (see "C04" below). It
  never gates a V1 path (publish, create, update, status sync), and no cell decides whether Kuinn may
  publish.
- **Changing a cell**: edit the JSON in a PR; the next `capabilities load` inserts the changed cell
  as its next version and promotes it (audited, no deploy needed for the data itself). Unchanged
  cells are a no-op. Versions are per cell, not per file: the Week 3 seed change (MKT-08 with
  W3CA-06) gives 29 cells their version 2 and leaves the other 16 at version 1.

## The capabilities

| Capability | What it is | Check it feeds |
|---|---|---|
| `read_listing` | Read one listing (content, status). Feeds C01 and every snapshot scan. | C01 |
| `read_issues` | Read the marketplace's open issues on a listing. Feeds C02. | C02 |
| `read_offer` | Read price and offer. | - |
| `write` | Create or update a listing (publish). | - |
| `validate_dry_run` | Validate a listing without publishing (Amazon validation preview). Fix check 2. | - |
| `schema_source` | A product schema to check against (Amazon PTDs). Feeds C05. | C05 |
| `search_terms_field` | A backend search terms field. Feeds K06. | K06 |
| `catalog_search` | Search the catalog (the competitor reads). C04 also needs the restrictions read a scan makes with its live read. | C04 |
| `reports` | Bulk listing reports (catalog import, Week 2). | - |

## The matrix (access / status)

| Capability | Amazon | Flipkart | Myntra | Meesho | Nykaa |
|---|---|---|---|---|---|
| `read_listing` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `read_issues` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `read_offer` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `write` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `validate_dry_run` | yes / api_validated | no / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `schema_source` | yes / schema_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `search_terms_field` | yes / api_validated | no / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `catalog_search` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |
| `reports` | yes / api_validated | role_pending / unsupported | no / unsupported | no / unsupported | no / unsupported |

## Per marketplace

- **Amazon** (amazon.in, SP-API; roles in `docs/v2/SP-API-ROLES.md`): all 9 capabilities have
  access `yes`. `schema_source` is `schema_validated` (Product Type Definitions, stored per
  product type); the other 8 are `api_validated`. `write` and `validate_dry_run` note "no live-test
  record cited yet, so not live_tested". `read_offer` and `catalog_search` name the operations,
  roles and rates of the competitor reads in `restrictions`, and the included data in `fields`
  (W3CA-06; public SP-API URLs, quotes and the date checked in `docs/v2/STAGED-MARKETPLACES.md`
  section 5, "Amazon competitor reads"; roles held in `docs/v2/SP-API-ROLES.md`). So an Amazon
  snapshot scan measures C01, C02, C05 and K06, and C04 when the scan made a live read.
- **Flipkart**: the V1 adapter exists behind a flag, but there are no seller API credentials yet,
  so 7 capabilities are `role_pending / unsupported` and 2 are `no / unsupported`
  (`validate_dry_run`: Flipkart has no dry run, so a Flipkart fix is "not marketplace-validated";
  `search_terms_field`: no backend search terms field, which is also why K06 is
  `not_applicable` on Flipkart in the check registry). A Flipkart scan sends C01, C02, C04 and C05
  as `no_data` ("Not measured: Flipkart ...").
- **Myntra, Meesho, Nykaa**: in the contract (`Marketplace` has 5 members) and in this matrix only:
  all 27 cells are `no / unsupported`. No adapter, account or listing takes them yet. Each cell's
  `restrictions` says no official public API reference was found (checked 2026-12-14) and that
  Kuinn holds no API access (evidence in `docs/v2/STAGED-MARKETPLACES.md` section 5).

## C04 (category and brand approval)

Measured on Amazon only, by a `manual` or `bulk` scan of a published Kuinn listing, the scans that
read the live listing first (`app/workers/scan_refresh.py`). After a good read the adapter asks
`getListingsRestrictions` for the listing's own ASIN, condition new (a family's parent: its first
size's). An empty list passes; `APPROVAL_REQUIRED` and `NOT_ELIGIBLE` fail (severity medium, no hard
gate, so never Critical); any other answer, an error or no ASIN is `no_data` with "The marketplace
did not say if this listing has category and brand approval". A scan that makes no live read sends
`no_data` with "Kuinn does not check category and brand approval yet", and a draft `not_applicable`.
`HEALTH_SCAN_FRESH_READ_ENABLED` off turns the live read, and so C04, off. The dry run's own use of
the operation (`AMAZON_CATALOG_PRECHECK_ENABLED`) is separate.
A `BUYABLE` status is not used as a pass: C01 already scores that status, and it does not say that
an approval was checked.

## Competitor reads (Week 3)

The competitor reads use two existing capabilities, and every cell below rests on the evidence in
`docs/v2/SP-API-ROLES.md` ("Competitor reads in Week 3"). No new capability is added.

| Cell | Operation (method) | Role | Amazon rate (burst) | Access today | Source and date |
|---|---|---|---|---|---|
| Amazon `catalog_search` | `searchCatalogItems` and `getCatalogItem` 2022-04-01 (GET) | Product Listing | 2/s (2) | yes | SP-API models d2f82d9afd (2026-12-03); Role Mappings page (updated 2026-10-28), read 2026-12-04 |
| Amazon `read_offer` | `getCompetitivePricing` v0 (GET) | Pricing or Product Listing | 0.5/s (1) | yes | same; Deprecation Schedule (updated 2026-09-09) lists no v0 pricing operation |
| (left out) | `getCompetitiveSummary` 2022-05-01 (POST) | Pricing only, brands connected before 5 Nov re-authorise | 0.033/s (1) | not called | same; Reauthorize Applications page (updated 2026-11-18) |
| (not used) | `getItemOffersBatch` v0 (POST) | Pricing or Product Listing | 0.1/s (1) | not called | same |
| Flipkart and staged `read_offer`, `catalog_search` | no competitor read found (checked 2026-12-14); Flipkart reads the seller's own data only | | | unchanged | MKT-07, checked 2026-12-14: `docs/v2/STAGED-MARKETPLACES.md` section 5 ("Flipkart competitor reads", "Staged marketplaces x 9 capabilities") |

Not verified: a live amazon.in answer for either read. No competitor cell is `live_tested`.

**Contract decision (W3CA-03, option B, 14 Dec 2026).** The capability vocabulary stays the 9
kinds of tech-lead doc section 2.11. The competitor reads reuse `read_offer` (competitive
pricing) and `catalog_search` (catalog search and the catalog item read); there is no
`competitor_pricing` value. So:

- no migration: the `ck_marketplace_capabilities_capability` CHECK is not widened (W3CA-09 does
  not apply);
- no contract change: the contract's `Capability` type (`mkos_schemas.marketplace_config`)
  keeps its 9 members, so the capability reader needs no forward-compatible skip (W3CA-04 does
  not apply), and the matrix stays 45 cells;
- the Pricing-role and re-authorisation needs are written into the Amazon cells' `restrictions`
  and `fields` text instead (W3CA-06, in the same seed commit as MKT-08; versions are per cell, so
  that load gives 29 cells their version 2 and leaves 16 at version 1).

Option A (a new `competitor_pricing` value) would have needed both of those tasks and 50 cells.
Ashish confirms the choice at the Week 3 gate (W3CA-34).

## Counts

| | yes | role_pending | no | total |
|---|---|---|---|---|
| Amazon | 9 | 0 | 0 | 9 |
| Flipkart | 0 | 7 | 2 | 9 |
| Myntra | 0 | 0 | 9 | 9 |
| Meesho | 0 | 0 | 9 | 9 |
| Nykaa | 0 | 0 | 9 | 9 |
| **All** | 9 | 7 | 29 | 45 |

Related: the category x marketplace launch matrix is `docs/v2/LAUNCH-MATRIX.md`.
