# V2: staged marketplaces (Myntra, Meesho, Nykaa)

Week 3 task MKT-01. Myntra, Meesho and Nykaa are **staged**: they are in the contract and in
the capability matrix, but Kuinn has no adapter, account, listing or error map for them. This
page lists where they appear today, how far the database takes them, what adding one needs, and
what is blocked. References were checked on the Week 3 integration head (14 Dec 2026).

"Staged" means a member of `Marketplace` that is not in `ADAPTER_MARKETPLACES`. Amazon and
Flipkart are the adapter marketplaces.

## 1. Inventory

References name the symbol; files are under `apps/api/app` unless a path is given.

| Where | What it does for a staged marketplace | Reference |
|---|---|---|
| Contract enum | `Marketplace` has 5 members; `ADAPTER_MARKETPLACES` is Amazon and Flipkart only | `packages/schemas/src/mkos_schemas/enums.py` |
| Switches | `marketplace_enabled` and `publish_enabled` are False, so every gate that asks them refuses | `core/flags.py` |
| Refusal text | The one 501 `NOT_IMPLEMENTED` answer, worded "<Name> is not supported in Kuinn yet" by `not_enabled_message` and `publishing_paused_message` (Flipkart keeps "Flipkart is not enabled") | `core/flags.py` (`NOT_SUPPORTED_MESSAGE`) |
| Connect | `ConnectRequest` refuses a staged name with 422 "Kuinn cannot connect this marketplace yet." | `api/v1/schemas/marketplaces.py` (`_has_adapter`) |
| Bulk draft | The batch body refuses a staged name with 422 "Kuinn cannot draft for this marketplace yet." | `api/v1/schemas/batches.py` (`_unique_marketplaces`) |
| OAuth callback | 409 `OAUTH_STATE_INVALID`: no state is ever issued for a staged marketplace | `api/v1/routers/marketplaces.py` (`marketplaces_callback`) |
| Pure previewer | `registry.previewer` raises `MarketplaceNotEnabled`, the typed 501, for a staged name | `adapters/registry.py` (`previewer`) |
| Previewer callers | The listing preview lets that refusal reach the 501 handler; the pre-approval check skips the listing | `services/listing_preview.py` (`preview_listing`), `services/adapter_check.py` (`check_source`) |
| Registry defaults | `family_has_parent` (True), `snapshot_currency` (None), `variation_role` (`standalone`) and the other snapshot helpers answer a neutral default, not a refusal | `adapters/registry.py` |
| Error source | `adapter_source` gives `system` for a staged name (`ErrorSource` has no staged member), so `ErrorMapper.to_item` and `marketplace_failure` never raise | `adapters/error_map.py` (`adapter_source`), `adapters/base.py` (`marketplace_failure`) |
| Seed loaders | Template rows and error-map rows (`ErrorMapIn._load_gate`) for a staged marketplace are refused before any write; `ErrorMapShape` checks a row's shape without the gate | `db/platform_loads.py` (`_adapter_marketplace`) |
| Capability seed | 27 cells (3 x 9), all `no / unsupported`, each with a dated restrictions note | `db/seed_data/marketplace_capabilities.json`; `docs/v2/CAPABILITY-MATRIX.md` |
| Capability reader | A cell that is not usable gives "Not measured: <Name> ... (it is not supported yet)" | `adapters/capabilities.py` (`unsupported_reason`) |
| Launch matrix | Staged columns: 14 `unsupported` and 2 `unknown` per marketplace | `docs/v2/launch-matrix.json` |
| Server lists | Home, analytics, catalog categories and the photo checks iterate `ADAPTER_MARKETPLACES`, so staged names never show there | `services/home.py`, `analytics.py`, `catalog_categories.py`, `photo_views.py` |

## 2. Database frontier

0046 widened four tables and the capability table to the 5 names; every other `marketplace`
CHECK still allows only Amazon and Flipkart.

| Allows all 5 | Allows Amazon and Flipkart only |
|---|---|
| `marketplace_capabilities` (0046 step 02), `agent_runs`, `listing_snapshots`, `evaluation_dimensions`, `evaluation_checks` (0046 phase A1, `MARKETPLACES` at `apps/api/alembic/versions/0046_v2_week1_v11.py:111`) | `marketplace_accounts`, `oauth_states`, `listings`, `listing_items`, `listing_submissions`, `listing_issues`, `listing_repairs`, `validation_runs`, `performance`, `rules`, `category_templates`, `marketplace_error_map`, `marketplace_error_proposals`, `batch_items`; `product_type_definitions` is Amazon only |

So no account, listing, template, rule or error-map row can name a staged marketplace. The only
staged rows today are the 27 capability cells. The 0046 downgrade refuses once a widened table
holds a staged value (`0046_v2_week1_v11.py:262-274`), so a staged row written after a release
blocks a rollback of 0046.

## 3. Adding a marketplace (checklist)

Each item is a separate reviewed change; none is started for the three staged marketplaces.

1. Evidence first: public API documentation for each of the 9 capabilities (section 5), and the
   owner's go to integrate. No capability cell changes without a cited source.
2. Credentials: a seller or partner API account in the owner's name; the access cells move from
   `no` to `role_pending`, then to `yes` once Kuinn holds the access.
3. Contract (a new MAJOR, as 3.0.0 is final; MKT-10): an `ErrorSource` member `<name>_adapter`, and the
   name added to `ADAPTER_MARKETPLACES`.
4. Migration (expand only): widen each "Amazon and Flipkart only" CHECK in section 2 that the
   marketplace needs, with the downgrade guard pattern of 0046.
5. Adapter package `apps/api/app/adapters/<name>/` (client, mapping, preview), the registry
   entries in `registry.py`, and an OAuth client if the marketplace uses OAuth.
6. A switch in `flags.py`, off everywhere, with its env and deploy wiring.
7. Error-map seed `error_map.<name>.json`, rows copied from published documentation only, with
   `policy_ref` naming the page (format and evidence rule: `docs/v2/ERROR-MAP-SEEDS.md`).
8. Capability cells and launch-matrix cells raised only with the evidence above; never
   `live_tested` without a live-test record.
9. The fake marketplace routes and the e2e script, then the web (the Connect tile appears only
   for a marketplace with an adapter).

## 4. Blocked

| Item | Blocked on |
|---|---|
| Any adapter, skeleton or client for Myntra, Meesho or Nykaa | Q34 (default: no skeleton classes) and section 5 (no official public API reference found) |
| Raising any staged capability cell above `no / unsupported` | Q35 (default: `no` with a restrictions note) and a seller or partner account |
| A staged `ErrorSource` member | MKT-10: decided with 3.0.0, no member until the first real adapter, then a new MAJOR |
| Error-map rows for a staged marketplace | The load gate refuses them until the migration in item 4 lands |
| Connect, bulk draft and publish for a staged marketplace | All of the above |

## 5. Public-docs evidence (MKT-07)

Checked on 14 Dec 2026 with public web search and public pages only (no login, no seller panel).
A cell has a source only when a public page says something about that capability; each quote is
copied from the page and was checked against its raw text. "none found (2026-12-14)" means no public page was found, not that the
marketplace has no such API. None of the three marketplaces publishes an official public API
reference that we found: every source below is an integrator's or an API directory's page, so
none of it raises a capability cell (Q35: access stays `no`, with a restrictions note).

Sources:

- [M1] Vin e-Retail, "Myntra PPMP Integration", https://docs.vineretail.com/myntra-integration/
  (2026-12-14): "SKU Pull is not available in Myntra PPMP as Myntra do not have any API for
  this"; "Client must get in touch with his account manager to enable the APIs for the seller."
- [M2] Increff, "Migration Process for Sellers from V3 to V4",
  https://support.increff.com/support/solutions/articles/36000389666-migration-of-sellers-from-myntrappmp-v3-to-v4-version-api
  (2026-12-14): "Supports Inventory v2 API which can allow you to keep absolute Inventory for
  SKUs"; "Seller has to ask their Myntra Account Manager to move them to V4 from V3".
- [E1] APIs.io, "Meesho", https://apis.io/providers/meesho/ (2026-12-14): "a partner-gated
  Supplier / Order-Management API"; "Partner-gated API for onboarded Meesho suppliers and
  integration partners to sync catalog and inventory".
- [N1] Base, "Nykaa Marketplace integration",
  https://base.com/en-EN/help/knowledgebase/nykaa-marketplace-integration/ (2026-12-14): "Your
  Nykaa API credentials can be found in your Nykaa seller panel under API integration
  settings."; "New Nykaa orders will now automatically fetch into your Base order manager." (an
  order integration; no capability below is about orders).
- [F1] Flipkart, "Listing Management API Reference",
  https://seller.flipkart.com/api-docs/listing-api-docs/LMAPIRef.html (2026-12-14):
  `POST /listings/v3/details` "This call fetches detailed listing information for the specified
  SKUs." and "Maximum 10 SKU IDs are supported per request.", its response carries `price` with
  `mrp`, `flipkart_selling_price` and `currency`; `POST /listings/v3/search` "It lets the
  seller/partner to fetch all of the seller's listings along with FSN and SKU in a batch of 500."
- [F2] Flipkart, "Flipkart Marketplace Seller APIs", https://seller.flipkart.com/api-docs/FMSAPI.html
  (2026-12-14): the API groups are Listing Management, Order Management, Report Management and
  the Seller FTP.

### Staged marketplaces x 9 capabilities

| Capability | Myntra | Meesho | Nykaa |
|---|---|---|---|
| `read_listing` | [M1] (no SKU pull API, per the integrator) | none found (2026-12-14) | none found (2026-12-14) |
| `read_issues` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| `read_offer` | none found (2026-12-14); [M2] is an inventory write, not a read | none found (2026-12-14) | none found (2026-12-14) |
| `write` | none found (2026-12-14); [M2] is an inventory update, not a listing create or update | [E1] (partner-gated catalog and inventory sync) | none found (2026-12-14) |
| `validate_dry_run` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| `schema_source` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| `search_terms_field` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| `catalog_search` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| `reports` | none found (2026-12-14) | none found (2026-12-14) | none found (2026-12-14) |
| Access | per seller through the account manager [M1] | partner-gated [E1] | credentials in the seller panel [N1] |

Counts: 27 cells, 2 with a source (Myntra `read_listing`, which says there is no such API, and
Meesho `write`) and 25 "none found (2026-12-14)" (Myntra `read_offer` and `write` note why [M2]
does not count). Flipkart: 2 cells, each with a source for the seller's own data and "none
found" for competitor data.

Search depth: 6 web searches and about 10 page reads on 14 Dec 2026, public pages only; one
integrator page answered 404. Every quote above was checked against the raw page text. "none
found" is the result of that search, not a proof that no API exists.

### Flipkart competitor reads (single source for W3CA-02)

| Cell | Evidence |
|---|---|
| Flipkart `read_offer` | Own offer: [F1] `POST /listings/v3/details` returns `price` (`mrp`, `flipkart_selling_price`, `currency`), at most 10 SKUs a call. Other sellers' prices, Buy Box or competing offers: none found (2026-12-14) in [F1] or [F2]. |
| Flipkart `catalog_search` | Own listings only: [F1] `POST /listings/v3/search` ("fetch all of the seller's listings along with FSN and SKU in a batch of 500"). A search of the wider Flipkart catalog by keyword or barcode: none found (2026-12-14) in [F1] or [F2]. |

The Flipkart cells stay `role_pending / unsupported` (no seller API credentials) and neither
supports a competitor read.

### Amazon competitor reads (single source for W3CA-06)

The Amazon `read_offer` and `catalog_search` cells name SP-API operations, roles and Amazon's
published rates in their `restrictions`. The sources below are Amazon's own public SP-API pages,
read on 14 Dec 2026 as the raw page text (the `.md` form of each page; `developer-docs.amazon.com`
redirects to `developer-docs.amazon`). Rates are the default "Rate limit per account-application
pair" and burst; Amazon notes a selling partner may see higher values.

- [A1] Amazon SP-API, "getCompetitivePricing",
  https://developer-docs.amazon/sp-api/reference/getcompetitivepricing.md (2026-12-14):
  `getCompetitivePricing` "Returns competitive pricing information for a seller's offer listings
  based on seller SKU or ASIN."; Usage Plan "| 0.5 | 1 |" under "| Rate (requests per second) |
  Burst |"; the OpenAPI path `/products/pricing/v0/competitivePrice` has the method `get`.
- [A2] Amazon SP-API, "getCompetitiveSummary",
  https://developer-docs.amazon/sp-api/reference/getcompetitivesummary.md (2026-12-14):
  `getCompetitiveSummary` "Returns the competitive summary response, including featured buying
  options for the ASIN and `marketplaceId` combination."; the OpenAPI path
  `/batches/products/pricing/2022-05-01/items/competitiveSummary` has the method `post`.
- [A3] Amazon SP-API, "Role Mappings for SP-API Operations",
  https://developer-docs.amazon/sp-api/docs/role-mappings.md (2026-12-14): "Required roles (need
  at least one)" is "Pricing" and "Product Listing" for `getCompetitivePricing` (Product Pricing
  API v0); "Pricing" alone for `getCompetitiveSummary` (Product Pricing API v2022-05-01);
  "Product Listing" for `searchCatalogItems` and `getCatalogItem` (Catalog Items API
  v2022-04-01); "Inventory and Order Tracking" and "Product Listing" for `getListingsItem`
  (Listings Items API v2021-08-01).
- [A4] Amazon SP-API, "Catalog Items API Rate Limits",
  https://developer-docs.amazon/sp-api/docs/catalog-items-api-rate-limits.md (2026-12-14): under
  "Catalog Items API v2022-04-01", `getCatalogItem` "| 2 | 250 | 2 |" and `searchCatalogItems`
  "| 2 | 500 | 2 |" (columns: rate limit per account-application pair, rate limit per
  application, burst).
- [A5] Amazon SP-API, "searchCatalogItems" and "getCatalogItem",
  https://developer-docs.amazon/sp-api/reference/searchcatalogitems.md and
  https://developer-docs.amazon/sp-api/reference/getcatalogitem.md (2026-12-14): `searchCatalogItems`
  is `get` on `/catalog/2022-04-01/items` with the query parameters `identifiers`,
  `identifiersType` (enum "ASIN", "EAN", "GTIN", "ISBN", "JAN", "MINSAN", "SKU", "UPC") and
  `keywords`; `getCatalogItem` is `get` on `/catalog/2022-04-01/items/{asin}`. The `includedData`
  enum is "attributes", "classifications", "dimensions", "identifiers", "images",
  "productTypes", "relationships", "salesRanks", "summaries", "vendorDetails".
- [A6] Amazon SP-API, "getListingsItem",
  https://developer-docs.amazon/sp-api/reference/getlistingsitem.md (2026-12-14):
  `getListingsItem` is `get` on `/listings/2021-08-01/items/{sellerId}/{sku}`; its `includedData`
  enum includes "offers".
- [A7] Amazon SP-API, "Authorizing Selling Partner API Applications",
  https://developer-docs.amazon/sp-api/docs/authorizing-selling-partner-api-applications.md
  (2026-12-14): "Reauthorization is required when you add new roles." (private applications).

| Claim in the Amazon cells | Source |
|---|---|
| `read_offer`: own offer through `getListingsItem` with includedData `offers`, Listings Items 2021-08-01, Product Listing role | [A6], [A3] |
| `read_offer`: `getCompetitivePricing` v0 is a GET under the Pricing or Product Listing role | [A1], [A3] |
| `read_offer`: "Amazon publishes 0.5 req/s, burst 1 for getCompetitivePricing" | [A1] |
| `read_offer`: `getCompetitiveSummary` 2022-05-01 needs the Pricing role and is a POST | [A2], [A3] |
| `read_offer`: brands connected before the Pricing role was added must re-authorise | [A7]; the 5 Nov 2026 role date is the go-live record in `docs/v2/SP-API-ROLES.md` |
| `catalog_search`: Catalog Items 2022-04-01 under the Product Listing role; `searchCatalogItems` by barcode (`identifiers`) and by `keywords`; `getCatalogItem` for one ASIN; GET only | [A3], [A5] |
| `catalog_search`: "Amazon publishes 2 req/s, burst 2" | [A4] (per account-application pair) |
| `catalog_search`: "Catalog data carries no price or seller data" | derived from the [A5] `includedData` enum, which has no offer or price value; no page states it in one sentence |

Kuinn's own send rates (1 call per 2 s, 1 call/s per operation), the exact-amount rule and the
"not live_tested" notes are Kuinn's choices and record, not Amazon facts, so they have no source
here. Search depth: about 10 public SP-API pages read on 14 Dec 2026 from Amazon's SP-API page index;
every quote above was checked against the raw page text.
