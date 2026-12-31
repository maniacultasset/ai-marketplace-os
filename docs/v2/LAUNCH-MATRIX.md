# V2: launch matrix (16 categories x 5 marketplaces)

Task M1-05 (launch-matrix half) of the V2 Week 1 plan, tech-lead doc section 2.12. The data is
`docs/v2/launch-matrix.json`; this table is the same data (a meta test keeps them equal:
`apps/api/tests/meta/test_launch_matrix.py`). As of 31 Dec 2026. **Every level here is provisional
until the founder approves the support levels (DOC 10.3, A3).**

## Two things, kept apart

- **Category availability** (Kuinn side): `not_available` · `draft` · `available`. `available`
  means a **released** category pack exists, so Kuinn can draft and score content for it. The 7
  packs of the current categories (M3-03) are released with engine 0.13.0. A row stays `draft` until
  a person has looked at that category's keywords and first scores.
- **Marketplace listing support** (one per marketplace x category), the contract's `SupportLevel`
  (`mkos_schemas.marketplace_config`), worst first: `unsupported` · `limited` · `api_validated` ·
  `schema_validated` · `sandbox_tested` · `live_tested`. The V2 target rule is that only
  `live_tested` lets Kuinn publish to that marketplace in that category, and elsewhere the screen
  says "draft and score only". **This matrix does not gate V1 publishing.** Prod publishes Amazon
  T-shirts and kurta sets today (`AMAZON_PUBLISH_ENABLED=true` in `scripts/deploy/gcp/prod.env`,
  the owner's call of 16 Nov), and this table marks them
  `api_validated`, so wiring it in as a publish gate before those cells are `live_tested` would
  switch live Amazon publishing off.
- `unknown` marks a cell we cannot fill yet. It is never read as a level.

Rules for this table: no cell is `live_tested` without a cited live-test record (the same rule as
the capability seed, `docs/v2/CAPABILITY-MATRIX.md`); a cell moves up only with evidence, through
a PR that edits the JSON and this table together. The meta test checks the evidence is written
down: a level above `unsupported` has a support note, a `live_tested` note contains
`Live-test record:` and what it is, an `available` category's note contains `Released pack:`, and
listing support needs the marketplace's `write` capability in the capability seed.

## The matrix

| Category | Id | Group | Availability | Amazon | Flipkart | Myntra | Meesho | Nykaa |
|---|---|---|---|---|---|---|---|---|
| T-shirts | `tshirts` | current | draft | api_validated | unsupported | unsupported | unsupported | unsupported |
| Kurta sets | `ethnic_wear_kurta_sets` | current | draft | api_validated | unsupported | unsupported | unsupported | unsupported |
| Jeans | `jeans` | current | draft | unsupported | unsupported | unsupported | unsupported | unsupported |
| Trousers | `trousers` | current | draft | unsupported | unsupported | unsupported | unsupported | unsupported |
| Track pants | `track_pants` | current | draft | unsupported | unsupported | unsupported | unsupported | unsupported |
| Shorts | `shorts` | current | draft | unsupported | unsupported | unsupported | unsupported | unsupported |
| Skirts | `skirts` | current | draft | unsupported | unsupported | unsupported | unsupported | unsupported |
| Shirts | `shirts` | agreed | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Tops | `tops` | agreed | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Kurtis | `kurtis` | agreed | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Dresses | `dresses` | candidate | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Sarees | `sarees` | candidate | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Sweatshirts | `sweatshirts` | candidate | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Leggings | `leggings` | candidate | not_available | unsupported | unsupported | unsupported | unsupported | unsupported |
| Unnamed category 1 | `unnamed_1` | unknown | unknown | unknown | unknown | unknown | unknown | unknown |
| Unnamed category 2 | `unnamed_2` | unknown | unknown | unknown | unknown | unknown | unknown | unknown |

Groups: **current** = today's 7 pickable V1 categories (lamps stays hidden and is not in V2's 16);
**agreed** = the 3 new categories agreed for V2 (V2-DECISIONS 33(d)); **candidate** = the rest of
the V2 plan's Phase 2 list (Q1), not agreed; **unknown** = the doc's 16 needs 9 additional
categories and only 3 are agreed, so with the 4 candidates 2 slots are still unnamed.

## Why each cell says what it says

- **Availability of the 7 current categories is `draft`**: V1 drafts them today from its V1
  templates. Their V2 category packs are released since engine 0.13.0 (M3-03; the 7 files are in
  `apps/api/app/core/data/category_packs/category_packs.lock.json`). A released pack alone moves no
  row: the first section says what a row still waits for.
- **Amazon T-shirts and kurta sets are `api_validated`**: V1 publishes them through the Listings
  Items API; no live-test record is cited yet, so not `live_tested`.
- **Amazon bottomwear (jeans, trousers, track pants, shorts, skirts) is `unsupported` for now**:
  draft and score only (BE-11). On 31 Dec 2026 the product list of a prod brand said of its jeans
  that sending to Amazon is not open for the type yet; jeans, trousers and track pants are one
  Amazon type. Shorts and skirts follow the same rule, but no product of theirs was there to look
  at. Until 31 Dec the five cells were `unknown`, which the app reads as `unsupported`, so no
  screen changed. The code holds them at draft only: `PTD_REQUIRED_PRODUCT_TYPES` (PANTS, SHORTS, SKIRT, in
  `apps/api/app/adapters/amazon/constants.py`, applied in `mapping.py`) makes check and publish
  refuse those product types (`CATEGORY_NOT_MAPPED`) until a stored LISTING definition exists,
  while draft, generate and edit stay open.
- **Flipkart is `unsupported` everywhere**: the adapter exists in V1 behind a flag, but there are
  no Flipkart seller API credentials yet (every Flipkart capability row is `unsupported`).
- **Shirts, tops, kurtis are `not_available`**: agreed for V2 (V2-DECISIONS 33(d)), with no
  category row yet. The Week 3 release (#267) shipped only the switch and its gate:
  `NEW_CATEGORIES_ENABLED` is `false` in `scripts/deploy/gcp/prod.env`, and no row of
  `apps/api/app/core/data/category_registry.json` names these 3 (its words list holds "shirt",
  "top" and "kurti" for grouping only). Their rows wait on the category data (W3C-26; Q7, Q8,
  Q20), and no category pack of these 3 is released
  (`apps/api/app/core/data/category_packs/category_packs.lock.json` lists only the 7 current
  categories). No marketplace mapping is live.
- **Dresses, sarees, sweatshirts, leggings are `not_available`**: Phase 2 candidates (V2 plan Q1),
  not agreed.
- **The 2 unnamed rows are `unknown`**: the tech-lead doc says "[names to be added from the
  agreed V2 list]".
- **Myntra, Meesho, Nykaa**: in the contract and the capability matrix only; no adapter,
  account or listing takes them yet, so every cell is `unsupported`.

## Evidence check (W4-D04, 19 Dec 2026)

A cell moves only with a record. This check found no new record, so no cell moved. On
31 Dec 2026 the five Amazon bottomwear cells went from `unknown` to `unsupported` (above). The app reads the same data from `apps/api/app/core/data/support_levels.json`
(W3C-17). Prod (backend a2fe6a60) carries the same file, and the publish guard that would read it
is pinned off (`ENFORCE_SUPPORT_LEVEL` is `False` in
`apps/api/app/services/category_availability.py`). A meta test keeps this table equal to the JSON.

| Cell | Level now | What would move it |
|---|---|---|
| Amazon `tshirts` | api_validated | A live-test record: a published listing read back live, cited in the note |
| Amazon `ethnic_wear_kurta_sets` | api_validated | The same, for a kurta set |
| Amazon `jeans` | unsupported | The stored product type definition in prod and a passing Amazon validation preview (BE-11) |
| Amazon `trousers` | unsupported | As jeans |
| Amazon `track_pants` | unsupported | As jeans |
| Amazon `shorts` | unsupported | As jeans |
| Amazon `skirts` | unsupported | As jeans |
| `shirts` availability | not_available | A registry row behind `NEW_CATEGORIES_ENABLED` (W3C-26), the category data (Q8) and a released category pack |
| `tops` availability | not_available | As shirts |
| `kurtis` availability | not_available | As shirts |
| Flipkart, every cell | unsupported; the 2 unnamed rows unknown | Seller API credentials, then the Flipkart capability rows |
| Myntra, Meesho, Nykaa, every cell | unsupported; the 2 unnamed rows unknown | An adapter, an account and API access. The capability seed holds all 27 of their cells at `no / unsupported` |

## Open, for the owner

- A3: approve the two scales and these starting levels.
- Name the 2 unnamed categories, and say whether the 4 candidates are in.
- Amazon T-shirts and kurta sets: cite a live-test record (a published listing read back live)
  to move them to `live_tested`; until then they stay `api_validated`. Say whether a prod publish
  since publishing went on, read back from Amazon, counts as that record, and cite it. Until these cells are
  `live_tested`, the matrix must not be wired in as a publish gate (see the scale above).
- Amazon bottomwear (jeans, trousers, track pants, shorts, skirts): once an
  account is connected and Amazon's format of the type is stored, run Amazon's validation preview (BE-11); then set `limited` or
  `schema_validated` with that evidence.
- Flipkart: credentials first; the cells move with the Flipkart capability rows.
