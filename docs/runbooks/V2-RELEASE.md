# V2 release runbook

How V2 (Listing Health and the Weeks 2-4 features) is released to prod, switched on and rolled
back. Times are UTC unless a commit date is quoted. This file holds no tenant id, email address or
credential.

Rules for every step below:

- **Only a person runs a prod command.** No agent runs a prod command, and agents hold no GCP
  credentials: every `deploy.sh prod ...`, `gcloud` read on `aimos-prod` and prod SQL query is run by
  the user, never an agent. CI runs no prod command either.
- Every release and every switch flip needs the owner's OK by name (S7).
- Never approve or publish in the owner's own brand. Prod checks run on the Staff test brand.
- Migrations are forward-only in prod (`docs/RULES.md` §7). Downgrades run only on a test stack.

## S1 Train order and releases

**Order across repos, per release:** contract (`packages/schemas`, in this repo) and migration with
the backend, then the web that renders the new values, then the pipeline merge, then the backend
`PIPELINE_REF` bump (S3). The web merges only after its backend release is live in prod.

**Exception, the V2 gaps release: the web goes first, or together with the backend.** A fix Kuinn
stopped itself now has a `feedback` event (`superseded` or `job_failed`). An older web reads every
`feedback` event as "A reviewer rejected this fix.". The web that reads `reason_code` first ("say why
a scan failed, why a fix stopped ...") must be live, and it is safe on the older backend.

**Exception, the release that turns keywords on: the web goes first.** The backend deploy turns the
Keywords screen on for every brand at once. The web before it shows wrong advice there: after a scan
that found no keywords it still says to scan again, and it does not say how full the search terms are.
The web from the branch `feat/keywords-live` must be live before the backend deploy. It is safe on the
older backend: the screen stays hidden while `keywords_enabled` is false. H09 repeats this step.

**Trains.** Week work is built on local week branches. A release is never a push of a week
branch: it is a train branch cut from `main` with fresh commits, merged as one PR per repo, then
released with `scripts/deploy/gcp/deploy.sh prod release` (a person), then smoke.

**Identity rule.** The local week branches carry a personal address in their history, so they are
never pushed. Every train commit is made fresh with the GitHub noreply address as author and
committer, with plain engineering messages. Before the push, a person runs:

```bash
git log --format='%an <%ae>%n%cn <%ce>' origin/main..HEAD | sort -u
```

It must print only the noreply identity. Any other line stops the push: rebuild the commits.

**Releases.**

| Release | What it carries | State at this file's commit |
|---|---|---|
| R-W1 | 0042, 0045, 0046, 0049; `LISTING_HEALTH_ENABLED`; engine v0.9.0 then v0.10.0 | Released 7-11 Dec 2026. Record: `docs/v2/RELEASE-W1.md` |
| R-W2 | 0047; catalog import, monitoring, Bring into Kuinn, keywords, the retention prune | Released 16 Dec 2026 as #259 (`423928aa`) with every Week 2 switch `false`. The fixes switch came next in #260 (`58484cb8`, released with it `false`). Flips after that: S4. Record: `docs/v2/RELEASE-W2.md` |
| R-W3 | 0048, 0050; the category requests, new categories, AI spend view and competitors switches | Released 18 Dec 2026 as #267 (`e2fd5147`): 0048, 0050; category requests and AI spend view `true` for every brand, competitors `false`. Record: `docs/v2/RELEASE-W3.md` |
| R-W4 | 0051; `PROFIT_ENABLED`; the competitor routes; profit tier A | Released 21 Dec 2026 as #270 (`48231a0f`): 0051, chained on 0052 (S2, S12); profit and competitors `false`. Record: `docs/v2/RELEASE-W4.md` |

A step that slips moves to the next release; the release is not held for it.

## S2 Migration chain

The real chain up to the head of this branch. It is not in number order: 0049 merged on `main`
first, so 0047 chains on 0049.

| Order | Revision | `down_revision` | Release |
|---|---|---|---|
| 1 | `0041_category_suggestion_flags` | `0040_sheet_photo_links` | V1 |
| 2 | `0042_v2_listing_health` | `0041_category_suggestion_flags` | R-W1 |
| 3 | `0045_v2_bulk_draft` | `0042_v2_listing_health` | R-W1 |
| 4 | `0046_v2_week1_v11` | `0045_v2_bulk_draft` | R-W1 |
| 5 | `0049_v2_unknown_scan_refresh` | `0046_v2_week1_v11` | R-W1 |
| 6 | `0047_v2_market_data` | `0049_v2_unknown_scan_refresh` | R-W2 |
| 7 | `0048_v2_category_registry` | `0047_v2_market_data` | R-W3 |
| 8 | `0050_v2_competitor_snapshots` | `0048_v2_category_registry` | R-W3 |
| 9 | `0052_v2_fix_not_applied` | `0050_v2_competitor_snapshots` | #268 (prod fix) |
| 10 | `0051_v2_fee_tables` | `0052_v2_fix_not_applied` | R-W4 |
| 11 | `0054_v2_product_research` | `0051_v2_fee_tables` | Week 2 research (not yet released) |

- 0043 and 0044 were never claimed and never appear (`docs/canon/CANON.md`, migration ledger).
- **0047 ships in R-W2, before any W3 migration.** `0048_v2_category_registry` has
  `down_revision = "0047_v2_market_data"`, so no W3 migration can apply on a database without 0047.
  0047 reached prod with R-W2 (#259).
- 0048 and 0050 reached prod with R-W3 (#267, S11), and 0051 with R-W4 (#270, S12). Prod is at
  `0051_v2_fee_tables` since 21 Dec.
- **0054 only adds or loosens, on `comparables`.** A stored research can belong to a product with no
  listing. If the lock on `products` or `comparables` is not free within 5 s, or Postgres stops the
  migration for a deadlock (40P01), nothing changes: rerun `migrate`. While it waits, writes of
  products wait too, so run it at a quiet moment. 0053 is a draft on another branch and is not in this chain; the one that merges second
  is chained on the first.
- **Order of the product routes (T15).** The worker goes live before the API or together with it: an
  older worker fails a product's job, and the seller then waits 15 minutes. Migrate (0054) comes before
  both. The web shows no product research before the API has these routes.
- **Way back from 0054.** Release the image before it and leave the schema: never downgrade prod. The
  older image reads and writes `comparables` by `listing_id` and never meets a product's row. The
  account purge lives in the database, so its correction stays. Once the product routes (T15) are
  live, an older worker fails the waiting job of a product, so first let these finish or cancel
  them (0 wanted):

  ```sql
  SELECT count(*) FROM job_runs
   WHERE entity_type = 'competitor_refresh' AND status IN ('queued', 'running')
     AND payload_json ? 'product_id';
  ```
- **0051 sits on 0052.** `0052_v2_fix_not_applied` reached prod with #268 (`a2fe6a60`, 18 Dec),
  chained on 0050. 0051 was chained on 0050 too; it was re-parented onto 0052 at the merge of
  `main` (d3b49394) because 0052 shipped first. The meta test
  (`tests/meta/test_v2_release_runbook.py`) walks the real chain against this table.
- Before every release: `alembic heads` prints one head, and `alembic history` matches this table.
- Every migrate run is idempotent. Each 0047 phase starts with `lock_timeout = '5s'`; on a lock
  timeout, rerun `migrate`. An index built `CONCURRENTLY` that stops is repaired by the rerun:
  0046 phase A3 repairs the swap, and 0047 phase A3 drops the INVALID leftover first.

## S3 Engine pin

- `PIPELINE_REF` in `scripts/deploy/gcp/prod.env` pins the AI team's pipeline. Each pin's comment
  names the version, what it changes, the owner's OK, the rollback sha and the switches that go off
  with it.
- `apps/api/tests/meta/test_gcp_deploy.py` refuses a pin that is not in its lists. While
  `V2_ENGINE_GATE_PASSED` is False the pin must be in `V2_PRE_ENGINE_PIPELINE_REFS` or
  `V2_ENGINE_NO_FIX_PIPELINE_REFS`. It has been True since the v0.11.0 pin (#264, 17 Dec).
- Pin at this file's commit: v0.16.2 (`ff21bc2b`, `propose_fix`, so fixes run). Rollback: v0.16.1 (`e00c871e`), alone, or
  the image before the pin (backend `75588349`); no switch moves (`ENGINE-PIN.md`).
- One step further back, from v0.16.1 (`e00c871e`): release the image before that one (backend `b4503535` with v0.16.0), not the pin alone; no switch moves, and `ENGINE-PIN.md`
  says what happens to stored scans. A problem with keywords alone needs only `KEYWORDS_ENABLED=false`.
- Two steps further back, from v0.16.0 (`13914de7`): release the image before that one (backend `0e483df3` with v0.15.0), not the pin alone (`ENGINE-PIN.md`), with
  `KEYWORDS_ENABLED=false` once keyword sets are stored, which hides the Keywords screen but does not bring the old competitor search back on that image (H09); the category packs and their lock stay. A later PR that moves the pin also updates the three asserts in
  `test_gcp_deploy.py` that name `ff21bc2b`, and the pinned-tag assert in `test_tag_handover.py`.
- Do not go below v0.14.1. For the record: before v0.15.0 is v0.14.1 (`91d5199f`), then v0.14.0 (`86224388`), alone, then v0.13.0 (`772c1773`), alone. After that it is v0.11.0 (`d63f8388`), only together with `CREATION_GATE_MODE=off` and
  `KEYWORDS_ENABLED=false` in the same change. That PR also updates the assert that holds the creation gate mode,
  and takes `KEYWORDS_ENABLED` out of `V2_PROD_WEEK2`.
- **Keywords follow the engine.** v0.13.0 is the first engine that sends a keyword part, and every
  engine since sends it. With an engine that sends none, `KEYWORDS_ENABLED` is `false`, set in the
  same change as the pin (H09).
- Before that is v0.10.0 (`66db10cb`, in `V2_ENGINE_NO_FIX_PIPELINE_REFS`), only together
  with the two switches above and `LISTING_HEALTH_FIXES_ENABLED=false`. That PR also moves the fixes switch out of the literal
  set in `V2_PROD_ON`.
- Bump order (S1 has two releases where the web goes first): backend contract and migration released, then the web, then the pipeline merge (a
  merge commit, so the pinned sha is on the pipeline's `main`), then the `PIPELINE_REF` PR.
- An engine that brings category packs follows `ENGINE-PIN.md`: the packs and their lock go in the
  pin PR, with what sellers see when the engine version moves.

## S4 Switch table

The Week 2 scope. The Week 3 and Week 4 switches get their rows in S11 and S12.

How a switch reads:

- The env files spell a V2 switch `true`, `false` or `pilot`. `deploy.sh` refuses any other word, so
  prod and staging never take `on`. Settings reads `true` as `on` and `false` as `off`.
- `pilot` is on only for the tenants in `V2_PILOT_TENANT_IDS`. One list serves every `pilot` switch.
  The list stays blank while no switch is `pilot`, and `test_gcp_deploy.py` refuses ids then.
- Code reads a switch only through `app.core.flags.v2_feature_on`
  (`tests/meta/test_v2_switch_reads.py`).
- **AND rule:** catalog import, monitoring, Bring into Kuinn, keywords and the fixes act only while
  `LISTING_HEALTH_ENABLED` is on for the same tenant too. This holds in the capabilities
  (`capabilities_out` in `app/api/v1/routers/tenants.py`), the routes and the worker gates.
  The fixes also need a pinned engine with `propose_fix`.

| Switch | Gates | Committed in `prod.env` on this branch | Off effect and rollback |
|---|---|---|---|
| `LISTING_HEALTH_ENABLED` | `/listing-health/*`, scans and `health_scan` jobs, bulk drafting and the XLSX, the scan snapshot | `true` for every brand since 7 Dec | `false` turns off every AND-ed switch below with it. Let the `scan` queue drain before a code rollback to a pre-V2 image (`b50de7a0` cannot read `health_scan` jobs) |
| `CATALOG_IMPORT_ENABLED` | The catalog import: one merchant listings report request (the only allowed POST read) on a user's click | `true` since #263 (17 Dec) | `false` alone: no new import |
| `MONITORING_ENABLED` | The daily monitor pass (stored snapshots only, no Amazon call) and its rescans, the alerts | `true` since #263 | `false` alone. A code rollback goes only to `MONITORING_ROLLBACK_SHA` or a later release in `MONITORING_INERT_RELEASES` (S5 step 4) |
| `LISTING_HEALTH_ADOPT_ENABLED` | Bring into Kuinn: Kuinn rows only, on a user's click; an adopted listing is only ever sent a PATCH of its approved text diff | `true` since #263 | `false` stops new adopts only. Adopted listings keep the patch-only rule, so code never goes below `ADOPT_ROLLBACK_SHA` |
| `KEYWORDS_ENABLED` | The keyword sets on a scan and the Keywords screen. Also the search of the next competitor refresh of a listing that has a set and no search terms of its own (H09) | `true` for every brand (owner via chat 25 Dec, with engine v0.16.0) | `false` alone: the routes answer 501, no new set is stored, stored sets stay. An image older than this release (`0e483df3` included) reads stored sets first in the competitor search, whatever the switch says (H09). Required with a rollback to an engine without a keyword part, v0.11.0 or older (S3, H09) |
| `LISTING_HEALTH_FIXES_ENABLED` | The fix requests and the fix check job. A fix drafts a version that waits for a person's approval; nothing is published by it | `true` since #264 (17 Dec, with engine v0.11.0) | `false` alone; required with an engine rollback to v0.10.0 (S3) |
| `CREATION_GATE_MODE` (not a V2 switch: `off`, `score` or `fix`, worker only) | The creation gate: a whole draft gets a health score just before it is saved, for every brand with `LISTING_HEALTH_ENABLED` on. It never blocks a draft | `score` in prod with the 0.13.0 engine pin | `off` alone, no migration: the next draft is saved unscored, stored scans stay |
| `LISTING_HEALTH_PRUNE_ENABLED` (not a V2 switch: `true` or `false` only, shell role only) | The retention prune, the last step of the daily maintenance job | `true` since #265 (18 Dec) | `false`: the step logs a skip and deletes nothing |

**Flip order so far.** `LISTING_HEALTH_ENABLED` (R-W1, every brand), then R-W2 shipped with every
Week 2 switch `false` (#259), then the fixes switch registered `false` (#260), then catalog import,
monitoring and Bring into Kuinn as `pilot` for the Staff test brand (#262, 17 Dec), then the same
three `true` for every brand (#263, 17 Dec), then the engine v0.11.0 pin with the fixes `true`
(#264, 17 Dec), then the prune (#265, 18 Dec), then the Week 3 switches, category requests and AI
spend view, `true` for every brand with no pilot (#267, 18 Dec), then competitors (#282, 23 Dec,
S11), then keywords, `true` for every brand on 25 Dec with engine v0.16.0 (engines
since v0.13.0, #287, send them). The owner's rule since 17 Dec: delivered work goes on for every brand, unless a fact only the owner
has is missing. A pilot first is a choice per flip, not a rule.

## S5 Per flip

One flip, one PR, built from what #262, #263 and #264 changed.

1. **Confirm the OK.** The owner OKs this switch by name, and says for whom: the pilot tenant or
   every brand. Confirm the switch's preconditions in S4, S11 or S12.
2. **`scripts/deploy/gcp/prod.env`.** Set the value (`pilot` or `true`). Its comment states what the
   switch does, the owner's OK with the date, and the rollback.
3. **`apps/api/tests/meta/test_gcp_deploy.py`.** Move the switch into `V2_PROD_PILOT` (for `pilot`),
   or, for `true`, add it to its week set (`V2_PROD_WEEK2`, `V2_PROD_WEEK3`, or a new
   `V2_PROD_WEEK4` joined into `V2_PROD_ON`). `V2_PROD_ON` is a union of these sets and a literal
   set, so it is not edited by itself. For a pilot, add the tenant to `PROD_PILOT_TENANT_IDS` with
   the set of switches the owner OKed for it. A pilot id gets every switch that is `pilot`. When no switch
   is `pilot`, clear both the dict and `V2_PILOT_TENANT_IDS`.
   **Check the list.** Before the PR, a person runs
   `python -m app.cli v2 pilot-tenants` (or `--ids <id>,<id>` for the new list) where the
   settings and the database are. It prints one id and slug per listed tenant, read-only, and
   exits 1 on an id with no tenant. Each slug must be the brand the owner named. No `deploy.sh` prod job runs it yet.
4. **Monitoring and Bring into Kuinn: the two-place edit.** `deploy.sh` refuses
   `MONITORING_ENABLED` or `LISTING_HEALTH_ADOPT_ENABLED` other than `false` unless
   `MONITORING_ROLLBACK_SHA` or `ADOPT_ROLLBACK_SHA` in `prod.env` is in that switch's release
   list. Each list lives in two places that must stay equal: the `MONITORING_INERT_RELEASES` and
   `ADOPT_INERT_RELEASES` arrays in `deploy.sh`, and the tuples of the same names in
   `test_gcp_deploy.py`, which also check the rule at each listed sha. To record a new rollback
   sha, add it to both, with its release evidence in the comment, and set the `*_ROLLBACK_SHA` in
   `prod.env`. Only a released sha with smoke OK qualifies.
5. **Engine-bound switches.** A flip that needs an engine (the fixes) carries the `PIPELINE_REF`
   pin and its `test_gcp_deploy.py` lists in the same PR (S3).
6. **`docs/canon/ENV.md`.** Update the switch's row.
7. **CI green, merge, release.** A person runs `scripts/deploy/gcp/deploy.sh prod release`, then
   checks that smoke passed.
8. **Check the scope.** A person signs in on the Staff test brand and reads `GET /api/v1/tenants/me`:
   the switch's capability is true. For a pilot, a tenant outside the list still reads false.
9. **Watch 1 h.** Watch the 5xx count, errors in the API and worker logs, failed jobs of the
   switch's job kinds, and the AI spend against the daily caps, with the watch queries in S10.
   Anything new means the rollback in S6.
10. **Record it.** Note the sha, API and worker revisions, the time and the rollback sha in the
    release record.

## S6 Rollback per switch

Pick the smallest step that removes the problem. The schema never goes down in prod.

1. **Switch off.** Set the switch to `false` in `prod.env` and redeploy the current backend
   (`deploy.sh prod deploy`, a person). Each Week 2 switch can go off alone. `LISTING_HEALTH_ENABLED`
   takes every AND-ed switch with it.
2. **Engine only.** Move `PIPELINE_REF` back (S3). Going back to v0.11.0 needs
   `CREATION_GATE_MODE=off` and `KEYWORDS_ENABLED=false` in the same change. Going back to v0.10.0
   needs `LISTING_HEALTH_FIXES_ENABLED=false` too.
3. **Code.** Move API traffic back by revision (`docs/runbooks/DEPLOY-GCP.md`, "Roll back a bad
   revision"), and redeploy the worker with `deploy.sh prod deploy --sha <sha>`. These floors hold:
   - not below `ADOPT_ROLLBACK_SHA` while adopted listings exist (an older image sends a full PUT
     that replaces the seller's listing);
   - not below `MONITORING_ROLLBACK_SHA` while monitoring is on;
   - not to a pre-V2 image until the `scan` queue is drained;
   - to an image from before #287 only with `KEYWORDS_ENABLED=false` in the same change: it carries
     engine v0.11.0 or older, which sends no keyword part (H09).
4. **Older images.** An image that predates a stored value cannot read it. Count the rows that hold
   the value first, and use the image only when the count is 0 (`docs/v2/RELEASE-W1.md`, Rollback,
   step 3).
5. **The daily look, before an image without it.** Since Week 2 (T40) a listing that was live once
   and is now refused or blocked holds a next read (`listings.next_sync_at`). This code only looks
   at it, and with `LISTING_HEALTH_ENABLED=false` it does not read it. An older image takes the
   slot as a normal read, and its resolution step can then send a refused listing again. So before
   a code rollback below T40:
   - do step 1 for `LISTING_HEALTH_ENABLED` on the current image first, else it fills the slots
     again, and wait until no `listing_status_sync` job is `queued` or `running` (H01);
   - then a person runs this once, as `migrator`. **It writes to prod, so it needs the owner's yes
     (S7).** It stops reads only: no status, approval or listing content changes.

     ```sql
     UPDATE listings SET next_sync_at = NULL
     WHERE next_sync_at IS NOT NULL
       AND live_confirmed_at IS NOT NULL
       AND (status = 'blocked'
            OR (status = 'failed' AND status_reason IS DISTINCT FROM 'publish_partial'));
     ```

   A `published` listing and a partly published one keep their own reads. When this code is live
   again with the switch on, it gives the cleared listings a new slot within a day.
6. **The price rows of the error map, before an image without T45.** Set the Amazon rows
   `INVALID_PRICE` and `MISSING_PRICE` to `enabled: false` with `errors load --file` (as `migrator`;
   change nothing else in the file). It writes to prod, so it needs the owner's yes (S7).

## S7 Owner OK points

The owner's OK, by name, is needed for:

- each release (R-W1, R-W2, R-W3, R-W4);
- each switch flip, and for whom (S5 step 1);
- each engine pin;
- each migration claim in the ledger;
- any prod write outside a release, such as a one-off job.

A person runs prod reads and records them; the record holds no tenant id.

## S8 Final gate list

The gates a V2 release should have behind it, and the last recorded run of each (W4-V07, 23 Dec
2026). Prod runs `fc3e2afc` (#284); `main` is at `1ff786f9` (#285), which differs from it in two
test files only. "CI" means the required checks on `626cea0c`, the last commit of #284, whose tree
is the released one. No single commit has a run of every gate, so this list does not say that V2
passed.

| Gate | Command | Last proven |
|---|---|---|
| G1 Database roles and SCRAM | `make test-db` | Not run as this command. CI builds its database from the same bootstrap SQL: green 23 Dec, `626cea0c` |
| G2 Unit, database and migration tests | `make api-tests` | CI (`api-tests`): green 23 Dec, `626cea0c` |
| G3 Integration tests | `make api-tests-integration` | CI (`api-tests-integration`): green 23 Dec, `626cea0c` |
| G4 Tenant isolation | `make tenant-isolation` | CI (`tenant-isolation`): green 23 Dec, `626cea0c` |
| G5 Bootstrap | `make bootstrap` | CI (`bootstrap`): green 23 Dec, `626cea0c` |
| G6 Contract | `make schemas-drift`, `make contracts` | CI (`schemas-drift`, `contracts`): green 23 Dec, `626cea0c` |
| G7 Bulk draft, 200 rows | `make load-bulk-draft` | Last 200-row runs 22 Dec on the stub engine, as the baseline of three `make load-scan-vs-draft` runs: all drafts succeeded in each, but drafting during the scan was 0.731 of the baseline in one (failed, the limit is 0.75) and 0.756 and 0.753 in the others (passed). Backend commit not recorded. Last run with a named commit: 21 Dec, `48231a0f`, passed (`docs/v2/BULK-CAPACITY.md`). Not run on `fc3e2afc`, or with the real model |
| G8 V1 acceptance | `make acceptance` | The acceptance leg of the forced nightly of 23 Dec on `ddd4d91f`: green (the nightly itself was red, see below). Not run on #281 or later |
| G9 V2 acceptance | `make v2-acceptance` | All 16 legs green 24 Dec on a local copy of the keywords change (never pushed, on the tree before engine v0.14.0), stub engine, keywords on, competitors off (prod has them on). Not run on the tree with engine v0.16.0 |
| G10 Real engine joined to this backend | `make pipeline-joint SHA=<sha> FROM=<checkout>` | Green 26 Dec for engine v0.16.1 (`e00c871e`) on the branch that pins it. `read_photo_facts` is not in that engine, which the check allows. It makes no model call. Run it before each engine pin (S3) |
| G11 One migration head, S2 and the purge | `test_s2_is_the_real_chain_down_from_the_head`, `test_v2_purge_coverage.py` | CI (`api-tests`, `api-tests-integration`): green 23 Dec, `626cea0c` |

- **What G9 skips.** The run names its own skips: the refused fix with no engine (the stub is
  always there), the AI-spend lines of a scan run, the gated-category legs (no registry row is
  gated), the 501 of a switch that is on, `publish_guard_refusal` (no HTTP path turns that guard on)
  and `pack_version_recorded` (the scan column is not on the wire).
- **Competitors are off in G9.** Its leg `competitors_off_501` checks only that both routes answer
  501, while prod has `COMPETITORS_ENABLED=true` since `e2101cac`. So G9 does not test the live
  switch set. The nearest proof is `scripts/e2e/competitors.sh`, run by itself on the fake Amazon
  with the switch at `pilot` for one test brand (prod has `true` for every brand): green 23 Dec on
  the branch of #282, and 25 Dec on the keywords branch with keywords on too (`make v2-competitors`). That
  script never scans, so no listing in it has a keyword set: the search from a stored set (H09) is
  not covered by it.
- **Keywords are on in G9**, as in prod, from the change that turned them on: its leg `keywords` runs
  `scripts/e2e/keywords.sh` on the stub engine. The runs of 23 Dec had them off and checked the 501
  only.
- **The nightly.** The run on `ddd4d91f` also had the fuzz, mutation, migration-replay and
  restore-drill legs green. One random-order seed was red on a timing test, which #285 fixes. No
  nightly has run since.
- **Open before anyone calls the list done.** G8 and G9 on the released tree, competitors on that
  tree with the switch as prod has it, and G7 on the release. The sign-off of the list is open (tech lead or owner).

## S9 Proof method

Before each release, prove that the prod code still works on the new schema. Expand-only means the
prod image must run on the new head without errors.

1. **Read the prod sha.** Take it from the latest release record (or the last released PR's merge
   sha). Then a person confirms it with a read-only Cloud Run read:

   ```bash
   gcloud run services describe aimos-api --region=asia-south1 --project=aimos-prod \
     --format='value(status.traffic)'
   gcloud run revisions describe <revision with 100 percent> --region=asia-south1 \
     --project=aimos-prod --format='value(spec.containers[0].image)'
   ```

   Read the revision that holds the traffic, not the latest template: after a traffic rollback
   (S6) they differ. The image tag `sha-<12>` is the prod sha. The worker pool `aimos-worker` must
   run the same image.
   If the record and the read differ, the read wins and the record is fixed.
2. **Build the proof stack.** Make a throwaway worktree at the prod sha and a fresh test database.
   Apply the new head's migrations with the release branch's alembic. Then run the prod sha's
   integration and security suites against that database. This needs Docker, and a person starts
   it.
3. **Sort every failure into an expected class:**
   - ORM drift: the old models do not know the new tables or columns;
   - head pins and up-down-up tests that name the old head;
   - old fixed lists that do not name the new objects (purge seeds, SECURITY DEFINER lists, FK and
     grant lists);
   - setup errors from Postgres connection timeouts. Rerun those files alone; they must pass.

   **Anything else is a real failure and stops the release.**
4. **Record the counts:** passed, failed per class, the reruns, and "0 real".

## S10 Hazards

What can go wrong on a release or a code rollback. Each hazard names its check (a read-only
query a person runs, or a test) and its rollback step. The queries count totals only, so the
release record holds no tenant id. A person runs them on prod, as in S7.

"Older image" means a code rollback target below the release that added the thing. Rollback
targets are always named by the `prod.env` variable (`MONITORING_ROLLBACK_SHA`,
`ADOPT_ROLLBACK_SHA`) or by a release in S1, never by a sha copied here.

### H01 Job kinds and bulk ops an older image does not know

The worker reads `job_runs.kind` with `JobKind(...)`, and the one `bulk_import` body routes on
the payload's `op` (`apps/api/app/workers/import_jobs.py`).

| Added in | What | An older image |
|---|---|---|
| R-W1 | kinds `health_scan`, `monitor_pass`; `bulk_import` op `import_draft`; `listing_generate` mode `health_fix` | `b50de7a0` (pre-V2) has no `health_scan` or `monitor_pass` in `JobKind`, and it parses `job_runs.kind` in the jobs list, the terminal hooks and the drift sweep, so a finished scan row can break it too. Its `bulk_import` body is the spreadsheet import, which fails an `op` job (`IMPORT_FAILED`, the import is not found). It reads mode `health_fix` as a whole regenerate |
| R-W2 | `bulk_import` op `catalog_import` | An R-W1 image fails the job: `ValueError("unknown bulk_import op")`, `INTERNAL_ERROR`, never retried |
| R-W3 | `bulk_import` op `competitor_refresh` | An R-W2 image fails the job the same way |

**Check.** Live jobs by kind and op:

```sql
SELECT kind, payload_json->>'op' AS op, payload_json->>'mode' AS mode, status, count(*)
FROM job_runs WHERE status IN ('queued', 'running') GROUP BY 1, 2, 3, 4;
```

For a pre-V2 target, also every V2 job row, live or not:
`SELECT count(*) FROM job_runs WHERE kind IN ('health_scan', 'monitor_pass');`. Scans have run in
prod since 9 Dec (`docs/v2/RELEASE-W1.md`), so expect it to be above 0: no pre-V2 image is a
rollback target.

**Rollback step.** Drain or cancel before a lower `--sha`:

1. Switch off the feature that queues the job (S6 step 1), so no new one is queued.
2. Wait until the live query shows no row of a kind or op the target lacks.
3. A queued job can be cancelled only from inside its own brand
   (`POST /api/v1/jobs/{job_id}/cancel`, `queued` only). A running job cannot be cancelled: wait
   for it. Never update `job_runs` by hand.

Tests that pin these kinds, ops and the mode to the code: `test_h01_names_only_real_kinds_and_ops`
and `test_h01_names_every_v2_kind_and_the_fix_mode` in `tests/meta/test_v2_release_runbook.py`.

### H02 Stored values an older image cannot read

An image that predates a stored value can fail on it.

**Check.** Before a rollback below a release in this table, run each count for that range. Use
the image only when every count is 0.

| Below | Value | Count |
|---|---|---|
| R-W1 0049 image (`docs/v2/RELEASE-W1.md`, Rollback step 3) | the `insufficient_data` band, `unknown` compliance, the `scan_refresh` snapshot | `SELECT count(*) FROM health_scans WHERE band = 'insufficient_data' OR compliance_state = 'unknown';` and `SELECT count(*) FROM listing_snapshots WHERE origin = 'scan_refresh';` |
| R-W2 | an open `monitor` issue (H05) | the H05 query |
| R-W2 | an import-rooted listing (H04) | the H04 query |
| R-W2 | an acknowledged alert (0047 column) | `SELECT count(*) FROM listing_issues WHERE acknowledged_at IS NOT NULL;`. An older image does not map the column and never shows alerts, so this alone does not stop a rollback; it is counted so the record shows it |
| Any | a live job of a kind or op the image lacks (H01) | the H01 query |

What is not a hazard here:

- 0048, 0050 and 0051 add only new tables (`category_requests`, `comparables`, `fee_tables`) and
  restate DB functions (`purge_tenant_order`, `purge_marketplace_account`, `audit_allowlist`). An
  older image never reads the new tables, and the functions live in the database, so they stay
  current whatever image runs. The expand-only proof (S9) covers the old code on the new schema.
- 0054 lets `comparables.listing_id` be NULL, adds two nullable columns there and restates
  `purge_marketplace_account`. An older image names none of them and reads by `listing_id`, so a
  product's row never reaches it. The one thing to look at is a waiting product job (S2, "Way back
  from 0054").
- 0047 only adds two nullable columns to `listing_issues`, with a both-or-neither CHECK.
- 0052 (#268, `a2fe6a60`, on prod since 18 Dec) widens three CHECKs: the event `fix_not_applied`
  on `listings.last_event` and four new moves in `listing_status_transitions`. The code reads
  `last_event` as plain text and the moves are rows, so an older image reads them. Below #268, a
  rejected fix moves the listing to `failed/generation_failed` again (the old behaviour); the
  staff command `listings restore-fix-state` is not in that image. This branch holds 0052 since the
  merge of `main` (d3b49394), with 0051 on top of it.

**Rollback step.** If a count is above 0, pick a later target (the oldest one with all counts 0),
or switch the feature off and stay on the current image (S6 step 1). Never delete or rewrite
rows to make a count 0.

### H03 New env vars and an old deploy.sh

- **One deploy.sh, any image.** `deploy.sh prod deploy --sha <sha>` runs the checked-out
  `deploy.sh` and `prod.env` against the old image. The API, the worker and the maintenance job
  get their env from `--env-vars-file` (it replaces every env var) and their secrets from
  `--set-secrets`. So an old image gets today's switches (`COMPETITORS_ENABLED`,
  `PROFIT_ENABLED`) and secrets (`RESEND_API_KEY`) that it does not know.
- **The 7 Dec correction.** Settings has `extra="forbid"`, but it applies to the `.env` file, not
  to process env. An unknown process env var is ignored, so an old image boots under the new
  deploy.sh. This was proven on `b50de7a0` on 7 Dec with the V2 keys set
  (the Week 1 release plan, "Rollback env proven"; the plans folder is not in git). A switch the image does not know does nothing there: its feature is not in that
  image.
- **A rollback by revision name keeps that revision's env.** `gcloud run services update-traffic`
  (`docs/runbooks/DEPLOY-GCP.md`, "Roll back a bad revision") restores the switch values that
  revision was deployed with, and it bypasses every `deploy.sh` guard. The worker pool has no
  traffic split and is redeployed with `deploy.sh`, so after such a rollback the API and the
  worker can read different switch values.

**Check.** Before the rollback, a person reads the env of the target API revision:

```bash
gcloud run revisions describe <revision> --region=asia-south1 --project=aimos-prod \
  --format='yaml(spec.containers[0].env)'
```

Compare its V2 switches with `prod.env`. `tests/meta/test_gcp_deploy.py` checks the committed
`prod.env`, not a revision.

**Rollback step.** If the revision's switches differ from `prod.env`, roll the API back with
`deploy.sh prod deploy --sha <sha>` instead (both roles get one env), or set the switches in
`prod.env` to the revision's values first. Never edit env vars by hand on Cloud Run.

### H04 Adopted listings and the rollback floor

An adopted (import-rooted) listing may only ever be sent a PATCH of its approved text diff. An
image without that rule sends a full PUT that replaces the seller's listing.

- **The floor.** Once one adopted listing exists, never roll back below `ADOPT_ROLLBACK_SHA` (a
  release in `ADOPT_INERT_RELEASES`), even with `LISTING_HEALTH_ADOPT_ENABLED=false`.
- **A runbook rule, not a guard (Q29).** `deploy.sh` refuses the adopt switch on while
  `ADOPT_ROLLBACK_SHA` is not listed in `ADOPT_INERT_RELEASES`. Nothing refuses a `--sha` or a revision below the floor.
- **AC22.** The plan wanted a prod count of import-rooted versions to be 0 before the first
  Week 2 release. No result is recorded in the repo. Bring into Kuinn has been on for every brand
  since #263 (17 Dec), so treat the count as above 0 until a person reads it.

**Check.** The adopted-listing count and the live publishes of adopted listings, in
`docs/runbooks/DEPLOY-GCP.md`, "Rolling back past the adopted-publish rule", steps 1 and 3 (sum
the counts; record no tenant id). Tests: `test_adopt_guard_as_committed` and
`test_every_listed_adopt_release_carries_the_rule` in `tests/meta/test_gcp_deploy.py`.

**Rollback step.** Roll back only to a release listed in `ADOPT_INERT_RELEASES`. If an older image
is the only way out, follow DEPLOY-GCP step 3 (drain or cancel the adopted publishes, then hold
their approvals).

### H05 The monitoring inert rule

An open `monitor` issue row is advisory only in images with the inert rule. An older image counts
an open monitor error as blocking, routes it into resolution and can hold a listing on it. The
rows outlive `MONITORING_ENABLED=false`.

- **Rollback target.** `MONITORING_ROLLBACK_SHA` in `prod.env`, a release listed in
  `MONITORING_INERT_RELEASES`. `deploy.sh` refuses monitoring on while it is not listed. Nothing
  refuses a `--sha` or a revision below it.
- **The two-place edit.** The list is in `deploy.sh` (`MONITORING_INERT_RELEASES`) and in
  `tests/meta/test_gcp_deploy.py` (a tuple of the same name). Both must stay equal; the test
  checks the rule's code at each listed sha. To add a release: S5 step 4.

**Check.** The open monitor rows: `docs/runbooks/DEPLOY-GCP.md`, "Rolling back past the inert
monitor rule", step 1 (sum the counts). Tests: `test_monitoring_inert_guard_as_committed` (the
committed list and `prod.env`), `test_every_listed_inert_release_carries_the_rule` (the rule at
each sha) in `tests/meta/test_gcp_deploy.py`, and the DB proof
`tests/integration/test_monitor_rows_inert.py`.

**Rollback step.** While any open monitor row exists, roll back only to a release listed in
`MONITORING_INERT_RELEASES`. An older image needs the count at 0 first, and a monitor error closes
only through the monitor pass (DEPLOY-GCP step 3).

### H06 Backend before engine, and the fix gate

The engine (`PIPELINE_REF`) is built into the same image as the backend, with the backend's own
`mkos-schemas` (`apps/api/Dockerfile`, installed `--no-deps`). Every health model refuses unknown
keys (`_HealthModel`, `extra="forbid"`, in `packages/schemas/src/mkos_schemas/health.py`).

- **Backend first.** An engine that sends a new report field needs a backend that already knows
  it, released first. Otherwise the report cannot be built or does not validate, and every scan
  ends `failed` (`health_scan.seam_failed` or `health_scan.untrusted`). `HealthReport.keywords`
  is in the contract released with R-W2 (#259). v0.13.0 is the first engine that sends it. So a pin PR merges only after the
  backend contract it needs is live in prod (S3 bump order).
- **The fix gate.** `V2_ENGINE_GATE_PASSED` is True since the v0.11.0 pin (#264, 17 Dec). The
  owner waived Ashish's gate and gave the OK (V2-DECISIONS 44). It lets an engine with
  `propose_fix` be pinned while a V2 switch is on. An engine without `propose_fix` goes in one of
  the two known-ref lists (S3).
- **Fixes fail closed.** When the pinned engine has no `propose_fix`, a fix request answers 409
  "Fixes are not available yet.", and a queued fix job ends `GENERATION_FAILED` with no model
  call (`apps/api/app/workers/health_fix_job.py`).
- **A code rollback moves the engine too.** Each image carries the engine pinned at its own
  commit. `MONITORING_ROLLBACK_SHA` and `ADOPT_ROLLBACK_SHA` are #262, built with v0.10.0 before
  the v0.11.0 pin. So `deploy.sh prod deploy --sha` to that floor also takes the engine back to
  v0.10.0, while the checked-out `prod.env` still sends `LISTING_HEALTH_FIXES_ENABLED=true`.
  Fixes then fail closed as above: nothing breaks, but sellers see "not available".

**Check.** Before a pin PR, the pin comment in `scripts/deploy/gcp/prod.env` names the backend
contract the engine needs. A person checks that it is in the prod sha (S9 step 1):
`git merge-base --is-ancestor <contract sha> <prod sha>` must exit 0. Tests in
`tests/meta/test_gcp_deploy.py`: `test_v2_engine_pin_frozen_as_committed`,
`test_v2_engine_with_propose_fix_pinned_only_past_the_gate` and
`test_v2_engine_pin_check_allows_the_documented_v0_10_rollback`.

**Rollback step.** Engine only: move `PIPELINE_REF` to the "Rollback:" sha in the pin's comment
(S3, S6 step 2). From v0.16.2 that is v0.16.1, alone. From v0.16.1, and from v0.16.0, do not move the pin alone: release the image before it. Do not go below v0.14.1; the older steps are kept for the record. From v0.15.0 that is v0.14.1, alone; from v0.14.1 it is v0.14.0, alone; from v0.14.0 it is v0.13.0, alone; from v0.13.0 it is v0.11.0, only with `CREATION_GATE_MODE=off` and
`KEYWORDS_ENABLED=false` in the same change; from v0.11.0 it is v0.10.0, only with `LISTING_HEALTH_FIXES_ENABLED=false`. An older engine on a newer backend is the safe direction while the contract only
adds optional fields, as `keywords` is. Never pin an engine newer than the backend's contract. A
code rollback to an image built before #264: set `LISTING_HEALTH_FIXES_ENABLED=false` in the same
change, so the switch matches the engine in that image.

### H07 The publish kill switch and its read allow-list

`AMAZON_PUBLISH_ENABLED` is `true` in prod (publishing is on). The allow-list matters
when a person sets it `false` to stop every publish. Then the SP-API client refuses every PUT,
PATCH and preview, and every POST except the one createReport route in `POST_READ_ROUTES`
(`apps/api/app/adapters/amazon/constants.py`), whose body is pinned to the merchant listings
report. Every GET still goes out.

- **The kill switch does not stop reads.** The catalog import (createReport and GETs), the
  status sync, the scan's fresh read of a published listing and the fix verify read still read
  Amazon. In R-W4 the competitor reads (getCatalogItem,
  getCompetitivePricing) are GETs too, so they pass the kill switch. Their only gate is
  `COMPETITORS_ENABLED`, which is `true` for every brand since 23 Dec 2026 (the owner's policy OK,
  Q4). A refresh runs only when a person asks for one; nothing schedules it.
- **The allow-list stays `report_create` alone.** A new POST read (the pricing summary, the fees
  estimate) needs its own owner OK and its own entry. Neither exists in the code.
- **Where the tests are.** Nothing under `tests/security` covers the allow-list. The tests are
  `test_allow_list_is_exactly_create_report`,
  `test_every_non_get_route_refused_but_the_one_triple` and
  `test_no_competitive_summary_or_fees_post_exists` in
  `tests/unit/test_publish_kill_switch_client.py`, and the DB proof
  `tests/integration/test_publish_kill_switch.py`.

**Check.** The committed value: `grep -n '^AMAZON_PUBLISH_ENABLED=' scripts/deploy/gcp/prod.env`.
During a stop, each refused write logs `marketplace.write_refused` (watch queries below). The
tests above.

**Rollback step.** To stop publishes: `AMAZON_PUBLISH_ENABLED=false` and redeploy (S6 step 1).
`CATALOG_IMPORT_ENABLED=false` stops only the import's reads. The status sync, the scan fresh
read and the fix verify keep reading by GET; no one switch stops every read.
`COMPETITORS_ENABLED=false` stops the competitor reads. Never add a route to `POST_READ_ROUTES` to get past a refusal.

### H08 One scan slot, the scan lock and the SP-API quota

- **One scan slot for the whole platform.** Prod runs one worker process
  (`WORKER_INSTANCES=1` in `prod.env`), and its `scan` queue has one slot (`SCAN_CONCURRENCY` is
  1, `apps/api/app/workers/settings.py`). Every `health_scan` (manual, bulk, monitor rescans, fix
  verify) and every `monitor_pass` share it. A scan can hold it for up to
  300 s, a monitor pass for up to 900 s (`apps/api/app/workers/policy.py`).
- **The scan lock.** A brand's scans run one at a time (the `scan:<tenant>` lock). A monitor pass
  takes no lock. So a bulk scan of one brand queues behind itself, and every other brand waits
  for the one slot.
- **What adds scans on a flip.** Monitoring: the daily pass queues rescans of changed listings,
  within the monitor's share of the scan budget. Keywords: a keyword set is stored by a scan, so
  it adds no job. Manual and bulk scans come from users.
- **The creation gate takes no scan slot.** It scores a draft inside its own generation job, so it
  holds that draft's `default` slot for the length of the engine call (p95 4.5 s, cut at 90 s) and
  spends the drafting and platform caps, never the scan budget.
- **The `default` queue.** A catalog import and a competitor refresh (R-W4) are `bulk_import`
  jobs on `default` (4 slots, shared with drafting), each under one platform-wide lock
  (`catalog_import`, `market_read`). So at most one of each runs at a time across all brands. The
  competitor refresh also has the Q13 limits: 6 h cooldown after a success, 15 min after a
  failure, a stop or an incomplete read (cut short, or the price read refused for the account's
  role), none after a cancel, 3 live refreshes per brand.
- **The SP-API quota.** Amazon's quota is per selling partner. The limiter counts per account and
  operation in Postgres, shared by every worker process. Scans read in their own lane
  (`SCAN_RATES`), and the two lanes together fit Amazon's published rate. createReport is 1 call
  per 60 s per account (`RATES`).

**Check.** Live work per queue, with no tenant column:

```sql
SELECT queue, kind, status, count(*), max(now() - queued_at) AS oldest
FROM job_runs WHERE status IN ('queued', 'running') GROUP BY 1, 2, 3;
```

Scans of the last day by reason:

```sql
SELECT payload_json->>'reason' AS reason, status, count(*)
FROM job_runs WHERE kind = 'health_scan' AND queued_at > now() - interval '1 day'
GROUP BY 1, 2;
```

Amazon throttles: the `marketplace.call` watch query with status 429 (below). Tests:
`test_v2_scan_kinds_policy`, `test_sync_and_scan_lanes_fit_the_published_quota` and
`test_ten_refreshes_across_three_tenants_stay_inside_each_quota`.

**Rollback step.** Load needs no code rollback. If the `scan` queue stays behind after a flip
(oldest queued over 600 s, the `queue_latency` alert), switch off the feature that flip turned on
(S6 step 1). A queued monitor pass then stops (`switch_off`). Scans already queued still run;
with Listing Health off they end `unavailable`. Do not raise `SCAN_CONCURRENCY` or `WORKER_INSTANCES` as a
quick fix: the jobs one process runs must stay below its database pool
(`apps/api/app/workers/settings.py`).

### H09 Keyword sets after a rollback

`listing_keyword_sets` is insert-only for the app (app_rw holds no UPDATE or DELETE; the
retention prune deletes old sets as `migrator` and keeps each listing's newest). Each row keeps
the `engine_version` that made it. A row is written only while `KEYWORDS_ENABLED` is on for the
brand, by a scan whose engine sends a keyword part.

- **What a rollback leaves.** After an engine or code rollback, the sets a later engine wrote stay.
  Nothing marks them. The keyword read and the apply use the listing's newest set whatever its
  engine, and show `engine_version` only as a field. A set reads `stale` only once the listing's
  current version moves on.
- **What changes.** A reused scan copies a set only from a scan of the same engine version, so the
  older engine never re-stamps the newer engine's set. The newer set stays the newest until a new
  scan with a keyword part writes one.
- **What the switch hides.** With `KEYWORDS_ENABLED=false`, every keyword route answers 501 and
  no set is shown or applied; the rows stay. The competitor refresh (R-W4, `COMPETITORS_ENABLED`)
  follows the same switch: it reads the newest set's clusters only while keywords are on for the
  brand, and uses them only for a listing with no search terms of its own.
- **What the switch changes in Competitors.** Only the search of a listing with no search terms of its
  own. A refresh searches with at most 3 terms: the listing's own search terms, else the terms
  the product's facts give (gender, fit, fabric, colour and what it is: `fact_words.py`), else the
  high and medium terms of the newest set's `primary` cluster, else the title's words
  (`build_query` in `comparables.py`). Kuinn writes search terms on every draft, so for nearly every listing the flip
  changes nothing here. The primary terms are the category's bare names (`jeans`, `shorts`, `kurta
  set`) and name no gender, and no rule filters by one: used first, they would compare a women's
  listing with men's products. Turning keywords off on this image brings the title's words back at the
  next refresh; the comparables already stored stay until then.
- **Drafts scored by the creation gate.** While the switch is on, a creation scan stores the draft's
  set, so the Keywords screen is filled before the first scan, and a scan of the unchanged draft in
  the next 24 hours copies the score and the set at no cost. A draft scored while the switch was off,
  or on an image from before this rule, has no set: its first scan is one new, paid scan.
- **Scans from before the flip.** A scan made while keywords were off never looked for them. For a
  listing whose category has a pack, the next scan after the flip (by hand, bulk or monitor) does not
  reuse it: it is one new, paid scan per listing, inside the scan budget, and later scans copy it.
  A scan that looked and found none is copied too, so such a listing does not pay again and again. A
  set the database refused (`keyword_set.write_failed`) is looked for again by the next scan, which is
  a new, paid one. A passing fault costs one more scan. If the same set is refused every time, every
  scan of that listing pays, by hand or by the monitor, and the screen goes on saying "No keywords
  yet". This is accepted: a set within the contract's limits (`KeywordIntel`) passes the table's checks,
  so a lasting refusal means a defect to fix, and the scan budget caps the cost. The policy
  `aimos-worker keyword set refused` mails the line once it is in place (M01). Until then read the
  watch query for `KEYWORDS_ENABLED`, which should show none.
- **Scans that read too little.** A live read can come back without the title, the bullets and the
  description. Such a scan stores no set, whatever its rating, and logs `keyword_set.skipped` with the
  cause `copy_not_read`: its coverage would say that no main term is in the copy. A scan the engine
  sent keywords for but could not rate (`insufficient_data`) never replaces an earlier set. Neither makes the read say
  `scanned_without_keywords`; the job's result says `thin`. A repeat of the same input copies it at no
  cost, and a later read that has the copy is a new scan.
- **Scans that never give a set.** The engine (v0.16.0 to v0.16.2) sends no keyword part when the listing is filed under
  the wrong category (check A06 fails), when its category has no released pack, or when its keyword
  step fails inside the engine. The scan succeeds and the keyword read says
  `scanned_without_keywords: true`. When the category has a pack, the new scan logs one line,
  `health_scan.keywords_missing`, with the scan, the listing and the A06 result (`category_check`):
  `fail` means the wrong category, anything else the engine's keyword step. A copy logs none. Every
  category that is on in prod has a pack; lamps, which are off, have none.
- **A full search-terms field.** Amazon takes 250 bytes for the search and hidden terms together. An
  apply that goes over is refused whole (422 at `keywords.search_terms`, nothing saved), and many
  drafts are near the limit, so "Add to search terms" can be refused with a single term. The seller has
  to remove some search terms on the listing first. The keyword read gives the bytes used and the limit
  (`search_terms_space`), and the refusal's `error_report` has an item `BYTE_BUDGET_EXCEEDED`, which no
  other refusal has.
- **Today.** `KEYWORDS_ENABLED` is `true` in prod for every brand, and the pinned engine v0.16.2 sends
  the keyword part. The count below should be 0 just before the flip. After it, it grows with the
  scans of Kuinn listings, and every row should read `health-0.16.0` or later, `health-0.16.2` once that
  pin is live. A stored set logs no line, so
  the logs alone never show that sets are written: use the two checks below.

**Before the flip.** The web from `feat/keywords-live` is live in prod (S1, the second exception).
Then the backend.

**Check.** After the flip, both:

1. *The screen, on the Staff test brand (a person).* `GET /tenants/me` has `keywords_enabled: true`.
   Take a Kuinn listing whose category is right (A06 passes), open its Listing health page and scan it:
   the first scan after the flip is one paid scan. When it has succeeded, open
   Keywords: it shows terms, not "No keywords yet". Then add one term. Either a new version waits for
   approval, or the terms are refused because the field is full (above): note which. Approve and
   publish nothing.
2. *The count.* `deploy.sh prod ops v2-reads` prints "keyword sets by engine", every brand summed:
   the pinned engine (`health-0.16.2` once that pin is live) and a number above 0 after step 1. An image from before this line was added does not
   print it. By hand:
   `SELECT engine_version, count(*) FROM listing_keyword_sets GROUP BY 1;` (no tenant column).

Run the SQL as `app_ro` or `app_platform_ro`: as `app_rw` with no brand set, the row policy hides
every row, so it would read 0 whatever is stored.
Tests: `test_every_route_501_unless_both_switches_are_on` in
`tests/integration/test_keywords_listing_api.py`, and `test_off_by_default_is_501` in
`tests/unit/test_keywords_gate.py`.

**Rollback step.** A rollback to an engine without a keyword part (v0.11.0 or older), or to an image
that carries one (from before #287), sets `KEYWORDS_ENABLED=false` in the same change, whatever the
count is. Left on, the screen asks sellers to scan for keywords that never come, and old sets go on
showing. Any other engine or code rollback sets it `false` in the same change while the count is above
0. The rollback of the v0.16.0 pin (backend `0e483df3`) is such a one: its engine v0.15.0 sends the
keyword part too. There the switch hides the Keywords screen and stops new sets, and nothing more: its
competitor refresh reads stored sets whatever the switch says, and the app cannot delete them. So after
that rollback every listing with a stored set keeps the category-name search in Competitors, until an
image that follows the switch is live again. **One exception:** the rollback of the v0.16.1 pin (backend
`b4503535`, engine v0.16.0) leaves the switch `true`. Both engines make the keyword part with the same code
and that image follows the switch, so the stored sets stay right. The sets are hidden, not deleted. Never delete
or update keyword set rows by hand. Turn keywords back on only after a scan on the kept engine
has written new sets, or accept that the old sets show until then.

### Alerts in place and the V2 gaps (M01)

What exists in code. Whether the Cloud Monitoring part exists in prod is not recorded: a person
checks it.

- **Cloud Monitoring policies** (`deploy.sh prod edge alerts`, `ops_alerts`): `aimos-edge uptime
  failing`, `aimos-worker heartbeat missing`, `aimos-worker restarting`, `aimos-worker job lag`
  (the worker logged `alert.queue_latency`), `aimos-worker scan budget`, `aimos-worker monitor
  pass missed`, `aimos-worker keyword set refused` (the worker logged `keyword_set.write_failed`),
  `aimos-app send refused`, `aimos-app staff step opened`, `aimos-app job failed`, `aimos-app job
  error rate`, `aimos-app marketplace connection failed`, `aimos-app ai paused`, `aimos-app ai
  credit`, `aimos-app ai budget`, `aimos-app email not sent` (`DEPLOY-GCP.md` "Alerts and Slack"
  says which line each one reads),
  `aimos-maintenance errors`, `aimos-db cpu high`, `aimos-db disk filling`, `aimos-db connections
  high` and `aimos-api 5xx`. The command dies while
  `ALERT_EMAIL` is blank, and it is blank in `prod.env`. So these 21 policies are unverified in
  prod until a person sets `ALERT_EMAIL` and runs `deploy.sh prod edge alerts` (W4-M06).
- **Worker alert kinds** (`AlertKind`, `apps/api/app/core/alerts.py`): `token_refresh_failed`,
  `job_dead_lettered`, `job_error_rate`, `llm_budget`, `queue_latency`, `llm_credit`,
  `llm_provider_refused`, `scan_budget` (W4-M03), `monitor_pass_missed` (W4-M04) and
  `email_failed` (a sign-up mail that was not sent). Each logs
  `alert.<kind>` and goes to Sentry. All but `job_error_rate` are in the Sentry rule
  `kuinn: ops alert repeats` (applied with `deploy.sh prod sentry-alerts`, run again after a change
  to `sentry_rules.py`), and they also post to Slack when the `ALERT_SLACK_WEBHOOK` secret has a
  value.
- **The 5-minute check** (`check_alerts`, `apps/api/app/workers/periodic.py`): the job error rate
  per kind (20 or more finished jobs in 15 min and 25 % or more failed; `health_scan` and
  `monitor_pass` count like any kind), the drafting spend per brand and the total spend at 80 %
  and 100 % of the daily cap (`BUDGET_THRESHOLDS`), the oldest queued job per queue at 600 s or
  more (`QUEUE_LATENCY_S`), the dead-letter storm summary, (W4-M03) the scan spend per brand
  and in total at the same 80 % and 100 % of the scan caps, and (W4-M04) a missed monitor pass
  (`MONITOR_PASS_MISSED_AFTER`, 26 h).

The V2 gaps and what W4-A1 built for them:

| Gap | Today | Left open |
|---|---|---|
| The `scan` queue was not in `rollup.QUEUES` | Built (W4-M02): `QUEUES` is `("default", "publish", "scan")`, the same list as `app.db.queue.QUEUES`, so an empty `scan` queue is listed too | Nothing. The 600 s line is kept for `scan` too (Q33) |
| No scan-budget alert | Built (W4-M03): `scan_budget`, per brand against `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` (or the brand's lower cap override) and in total against `HEALTH_SCAN_DAILY_BUDGET_USD`, at the same 80 % and 100 %, once a day each. It counts spend plus live scan reservations, as the scan budget does | The policy `aimos-worker scan budget` mails it once a person sets `ALERT_EMAIL` and runs `deploy.sh prod edge alerts` (W4-M06) |
| No missed monitor-pass alert | Built (W4-M04): `monitor_pass_missed`, once a day, when an account monitoring is on for has had no real pass (`succeeded` with a watermark; a stopped pass does not count) for 26 h (Q33), counted from its first queued pass when none has succeeded. An account with no pass queued yet is waiting for its first 21:00 UTC run and is not counted. While any pass was queued in 26 h, an account the latest 21:00 UTC run did not queue (back from a pause) is not counted, and its newest pass gets 2 h. One event for all accounts (`count` of `total`, `oldest_s`), never per account | The policy `aimos-worker monitor pass missed` mails it, on the same condition |
| `ALERT_EMAIL` blank | `deploy.sh prod edge alerts` refuses, so no Cloud Monitoring mail goes out | W4-M06, person-run, before the next flip (Q25 is the owner's) |

### Watch queries per flip (M05)

Read-only Logs Explorer filters for S5 step 9 (watch 1 h). A person runs them on `aimos-prod` and
records counts only. Lines can carry a `tenant_id` field: never copy one into a record.

The resources:

```text
API:    resource.type="cloud_run_revision" AND resource.labels.service_name="aimos-api"
WORKER: resource.type="cloud_run_worker_pool" AND resource.labels.worker_pool_name="aimos-worker"
```

Every flip:

```text
API 5xx:        <API> AND httpRequest.status>=500
Worker errors:  <WORKER> AND severity>=ERROR
Alerts raised:  <WORKER> AND jsonPayload.message=~"^alert\\."
Job kinds run:  <WORKER> AND jsonPayload.message="job.claimed"
```

`job.finished` carries the job id, the status, the kind, the listing (`listing_id`) and the reason
(`reason`, an error code; null for a success). Lines written before N09 have no kind, so a filter
on kind misses them. To count outcomes per kind, use the database:

```sql
SELECT kind, status, count(*) FROM job_runs
WHERE finished_at > now() - interval '1 hour' GROUP BY 1, 2;
```

Per switch, on the worker:

| Switch | Filter (after `<WORKER> AND`) |
|---|---|
| `LISTING_HEALTH_ENABLED` | `jsonPayload.message="health_scan.stored"` (the scans that worked), `jsonPayload.message="health_scan.seam_failed"`, `jsonPayload.message="health_scan.untrusted"`, `jsonPayload.message="health_scan.unavailable"` |
| `CATALOG_IMPORT_ENABLED` | `jsonPayload.message="catalog_import.stopped"`, `jsonPayload.message="catalog_import.report_slow"` |
| `MONITORING_ENABLED` | `jsonPayload.message="monitor.pass_done"` (one a day per account), `jsonPayload.message="monitor.score_drop_failed"` |
| `LISTING_HEALTH_FIXES_ENABLED` | `jsonPayload.message="health_fix.failed"`, `jsonPayload.message="health_fix.propose_fix_missing"` |
| `CREATION_GATE_MODE` | `jsonPayload.message="creation_gate.finished"` (one a draft: `cause` is null when it was scored, else why not; `seconds` and `cost_usd`), `jsonPayload.message="creation_gate.not_stored"` (a scan or paid runs the database refused), `jsonPayload.message="creation_gate.stale"` (the score counted on photo facts the save did not write, so it was left out), `jsonPayload.message="generation.runs_not_stored"` (a worker stopped during a score and the draft's paid runs were not recorded) |
| `KEYWORDS_ENABLED` | `jsonPayload.message="health_scan.keywords_dropped"` (the part broke the contract: the scan is kept, its keywords are not), `jsonPayload.message="keyword_set.skipped"` (`cause`: `no_current_version`, the listing had no version to hold a set, or `copy_not_read`, the scan read no copy), `jsonPayload.message="keyword_set.write_failed"` (the database refused the set), `jsonPayload.message="health_scan.keywords_missing"` (a scan of a category with a pack came back without keywords; `category_check` `fail` means the listing is in the wrong category). The first and the third should read 0 (while the third repeats for one listing, each of its scans is paid: H09); a skip is the state of one listing, not a fault; many missing lines whose `category_check` is not `fail` mean the engine's keyword step is failing. None of them shows that sets are written: do the two checks of H09 too |
| `AMAZON_PUBLISH_ENABLED` (a stop) | `jsonPayload.message="marketplace.write_refused"` |
| Any Amazon read | `jsonPayload.message="marketplace.call" AND jsonPayload.status=429` (throttled) |

`LISTING_HEALTH_ADOPT_ENABLED`: the adopt service code logs no line of its own, so use the
every-flip filters.

Anything new or rising against the hour before the flip means the rollback in S6.

## S11 R-W3

Released 18 Dec 2026 as #267 (`e2fd5147`), on prod `main` at #266. The record, with the tests run
and the expand-only proof of 0048 and 0050 against the prod code (S9, "0 real"), is
`docs/v2/RELEASE-W3.md`. The per-class counts of that proof are not in the repo.

**Migrations.** Both add one tenant table and restate DB functions only (H02). An older image never
reads the new tables.

| Revision | Adds | Downgrade (test stacks only) | Purges |
|---|---|---|---|
| `0048_v2_category_registry` | `category_requests` (the words a seller typed for a missing category) and the staff aggregate `category_request_counts` | refused (GRD01) while a request exists | `purge_tenant_order` has it ahead of `products`. `category_requests` is not in the account purge: a request names a product, never an account or a listing |
| `0050_v2_competitor_snapshots` | `comparables` (stored competitor refreshes of a listing). The gaps columns and their `health_scans` FK are left out | refused (GRD01) while a set exists | `purge_tenant_order` has it after `listing_keyword_sets`. The account purge deletes `comparables` of a doomed listing or account, and matches their `competitor_refresh` jobs by `entity_id` |

Purge coverage over the whole V2 chain: `tests/unit/test_v2_purge_coverage.py` and the DB proof
`tests/integration/test_v2_purge_coverage.py`.

**Switches.** None has a `deploy.sh` rollback guard (no inert release list).

| Switch | Gates | Committed in `prod.env` on this branch | Off effect and rollback |
|---|---|---|---|
| `CATEGORY_REQUESTS_ENABLED` | "My category isn't here" (`POST /catalog/category-requests`). The words are kept for staff only, never sent to a model or a marketplace | `true` for every brand since #267 (18 Dec) | `false` alone: no new request; stored requests stay |
| `AI_SPEND_VIEW_ENABLED` | The AI spend view (`GET /analytics/ai-spend`), read from stored run costs only | `true` for every brand since #267 | `false` alone |
| `NEW_CATEGORIES_ENABLED` | The gated rows of the category registry | `pilot`, for one brand since 2026-12-26. One gated row exists, `other_clothing`; the owner's category data (Q8) for the others is not in | Every brand is the owner's word ("Other clothing" below). `false`, with `V2_PILOT_TENANT_IDS` blank: nobody can pick the row, stored drafts stay |
| `COMPETITORS_ENABLED` | The competitor reads and refresh jobs (Amazon GETs only, H07), AND-ed with `LISTING_HEALTH_ENABLED`; the routes came in R-W4 | `true` for every brand (owner OK 23 Dec, after R-W4) | `false` alone: the routes answer 501, a queued refresh reads nothing, stored sets stay |

**Flip order (Q58).** Category requests first. #267 put category requests and the AI spend view on
for every brand at once, with no pilot (the owner's rule, S4).

**Prerequisites and their results.**

- 0047 in prod before any W3 migration: met (R-W2, #259).
- **The product-type check.** Since W3C-20 the Amazon definition guard reads a product type the
  registry does not name as `guarded` and does not send it (only a dry run goes, with a stored
  definition); before, it was sent unchecked. A person runs this read-only query on prod:
  `SELECT DISTINCT product_type FROM category_templates WHERE marketplace='amazon'`
  (`deploy.sh prod ops v2-reads` prints it, with the counts of S12 and of MET-14).
  It must return only KURTA, LAMP, NOT_CONFIRMED, PANTS, SHIRT, SHORTS, SKIRT (the Amazon types in
  `apps/api/app/core/data/category_registry.json`; `NOT_CONFIRMED` is the placeholder of
  `other_clothing`, there once its template is loaded, and never sent). No result is recorded in the repo. Until a
  person runs it and records the list, assume a listing of another type can no longer be sent.
- The identity rule (S1): #267 is authored with the noreply address.
- The merge order (competitors, then marketplaces) was done in the Week 3 merge, before #267.
- Q4 (the policy OK for the competitor reads): given by the owner on 23 Dec 2026, for every brand.
- The Pricing v0 deprecation check: read again 23 Dec 2026 on Amazon's SP-API Deprecations Schedule
  (page updated 9 Sep 2026). It lists neither `getCompetitivePricing` (Pricing v0, the competitor
  price read, `docs/v2/SP-API-ROLES.md`) nor Catalog Items 2022-04-01.

### R-W3 hazards (W4-R09)

Staged marketplaces (Myntra, Meesho, Nykaa):

- **Capability restrictions are internal.** Only the capability repository and loader read them;
  no API response carries them.
- **Seed v2 is data.** On the first deploy, the migrate job's `capabilities load` inserts 29
  version-2 cells (27 staged, 2 Amazon), each audited. Text only: access and status are the same,
  so no check result changes. A rollback image's load inserts version 3 with the old text; it
  never reuses version 1.
- **User-visible text.** A staged marketplace's 501 reads "<Name> is not supported in Kuinn yet"
  (before, "<Name> is not enabled", which Flipkart still reads), and the listings preview 501 carries the same text. No HTTP
  path reaches it today: no staged listing can exist.
- No migration and no switch came with the staged marketplaces.
- **The 0046 downgrade guard.** `apps/api/alembic/versions/0046_v2_week1_v11.py` refuses its
  downgrade (GRD01) once a widened table (agent_runs, listing_snapshots, the evaluation tables)
  holds a staged marketplace value.
- **ErrorSource `system`** stands in for a staged marketplace. The contract gets a member of its own
  with the first real adapter, as a new MAJOR (MKT-10, decided with 3.0.0).
- **family_has_parent is True for a staged marketplace** (the "not Flipkart" default). Harmless
  while no staged listing exists; decide it per marketplace when an adapter lands.

Area hazards:

- **Comparables (W3CA-33).** `COMPETITORS_ENABLED` was `false` in this release (on since 23 Dec),
  the 0050 downgrade is refused, and
  the account purge deletes comparables (above).
- **The publish guard is unreachable (W3C-21, W3C-46).** `ENFORCE_SUPPORT_LEVEL` is a constant
  pinned `False` (`test_enforcement_is_off_and_pinned_off`), so no request reaches the refusal.
  The gated registry rows wait on the switch and on data, and the registry output is
  byte-identical to the golden (`test_outputs_equal_the_golden_byte_for_byte`).
- **The picker.** T-shirts and kurta read `publishable=false` (`api_validated` in
  `docs/v2/launch-matrix.json`) but still publish while the guard is off. Lamps are not in the
  launch matrix and still publish. The web must not hide either.
- **The snapshot digest fix.** A bug in `_canonical` (`apps/api/app/adapters/snapshots.py`) that
  dated from Week 1 is fixed. The digest changes only for input that collided before.
- **The AI spend range (SPEND-15).** The range may span at most 31 days and must start fewer than
  90 days before today (UTC), the succeeded-job retention (`JOB_DAYS`). Otherwise the answer is
  422. A strict cutoff: the day exactly 90 days back is refused.
- **Competitor jobs (the L5d notes).** In R-W3 nothing queues a competitor refresh: the refresh
  route is R-W4 (S12). A `fee_estimate` bulk job takes no platform lock
  (`test_every_other_bulk_import_stays_unlocked`) until PROFIT-B9 gives it one; no code queues one
  today.

Deferred and gaps:

- **W3C-45 (the categories e2e) is partial.** The guard-refusal and pack-version legs are named
  SKIPs: enforcement is pinned off and no category pack is released. The gated legs SKIP until rows
  with `new_categories_enabled` land.
- **W3C-21 does not cover `retry_fields` or the resolution resubmit.** No effect while the guard is
  unreachable. Close it before enforcement is ever turned on.

**Rollback.** Each W3 switch goes off alone (S6 step 1); stored rows stay. The schema never goes
down. A code rollback below #267 meets the H01 `competitor_refresh` row (none can be queued while
the switch is `false`) and nothing in H02.

### Other clothing (`other_clothing`)

The one gated row: clothing with no category of its own, drafted from a general template and never
sent (both marketplaces refuse it, `CATEGORY_NOT_MAPPED`).

- **Release the web first, or with it.** A draft held back only by a missing Amazon format is now
  `needs_review`, no longer `blocked`, also for jeans, trousers, track pants, shorts and skirts and
  with the switch `false`. The API says so with `display_state` "draft" and `publish_state`
  "waiting_for_format". A web that does not read them shows such a draft as "Has warnings", counts
  it as work to approve and offers Approve, which the server refuses (422). The web must also
  accept an API with no `publish_state`.
- **The older image on the new data.** `migrate` loads the templates before `deploy` changes the
  image, so between the two, and after any image rollback, the older image does not know the row is
  gated: every brand can pick "Other clothing" and the category classifier may offer it. Sending
  stays refused. Turn the row off with the switch, not with an image rollback. After a
  release with the switch still `false`, count what was made in that window; it should be 0:
  `SELECT count(*) FROM products WHERE category = 'other_clothing'`.

## S12 R-W4

Released 21 Dec 2026 as #270 (`48231a0f`), on prod `main` at #269. It carries 0051,
`PROFIT_ENABLED` (`false`), the competitor routes (W3CA-28, W3CA-29) and profit tier A. No switch
changed state. The record, with the follow-ups to 23 Dec, is `docs/v2/RELEASE-W4.md`.

- **Engine pin.** R-W4 moved no pin: `PIPELINE_REF` stayed v0.11.0 (`d63f8388`).
- **Expand-only proof of 0051 (S9).** Run on 21 Dec, prod code `d3b49394` on 0051: 9,968 passed,
  54 failed, all in the expected classes, 0 real. The counted run ended after the release, not
  before it. A code rollback to `d3b49394` is safe with 0051 in place.

**Migration.**

| Revision | Adds | Downgrade (test stacks only) | Purges |
|---|---|---|---|
| `0051_v2_fee_tables` | `fee_tables` (a brand's own fee table per marketplace and category). No row is seeded and no fee value lives in the schema | refused (GRD01) while a fee table exists | `purge_tenant_order` has it last. Not in the account purge: it has no account or listing FK (only its tenant and membership FKs) and stays when an account goes |

- **The re-parent onto 0052.** `0052_v2_fix_not_applied` (#268) shipped first, chained on 0050. 0051
  was chained on 0050 too, so the merge of `main` re-parented 0051 onto 0052 and added the 0052
  row to S2. 0052 adds no table and does not touch the purge functions or the audit allow-list, so
  0051 restates 0050's purge order and 0046's allow-list unchanged.
- `fee_estimates` is not written (Q42 is the owner's). The number 0052 is taken on `main`, so a
  later `fee_estimates` revision claims a new number in the ledger.

**Switches.** No `deploy.sh` rollback guard for `PROFIT_ENABLED` or `COMPETITORS_ENABLED`. Both
were `false` in R-W4. `COMPETITORS_ENABLED` is `true` since 23 Dec and needs no guard: an image from
before the routes has nothing to serve, and a refresh it does not know is never queued by it.

| Switch | Gates | Committed in `prod.env` on this branch | Off effect and rollback |
|---|---|---|---|
| `PROFIT_ENABLED` | The profit routes `POST /profit/calculate` and `GET /profit/fee-tables`. It stands alone, not AND-ed with Listing Health (Q46) | `false` | Stays `false` until the fee numbers exist and the owner OKs it. No flip in R-W4 |

`COMPETITORS_ENABLED` (row in S11) gates the new competitor routes. It was `false` in R-W4 and is on
since 23 Dec (Q4).

**What ships.**

- **Competitor routes.** `GET /competitors/listings/{listing_id}` and
  `POST /competitors/listings/{listing_id}/refresh`, 501 while the switch is off. The refresh is
  the first route that queues a `bulk_import` op `competitor_refresh` job, under the Q13 limits
  (H08). V2 Week 2 (T15, not yet released) adds the same two for a product with no listing,
  `GET /competitors/products/{product_id}` and `POST /competitors/products/{product_id}/refresh`,
  under the same switch and limits.
- **Profit tier A.** Money in integer paise and bps (Q1). `POST /profit/calculate` (Q47). The fee
  tables are tenant-owned and shape only (Q37). All 5 marketplace values (Q48). The category key
  is a category_templates slug, checked in the service (Q49).

**Not in R-W4.**

- The PTD rows (W3C-31): they wait on the platform-admin email (the owner's). The V1 PTD job
  (`deploy.sh prod templates refresh`, `docs/runbooks/PTD-REFRESH.md`) is unchanged. When a
  bottomwear definition is stored, move that category's Amazon cell up from `unknown` in
  `docs/v2/launch-matrix.json` and `apps/api/app/core/data/support_levels.json` in the same change:
  the web says "Draft and score only on Amazon" while it reads `unsupported`.
- The W3C-39 prod job. `deploy.sh prod categories requests [--since DAYS]` runs the staff CLI's
  read-only list in the job `aimos-ptd-read`. It was built after R-W4 and has not been run in prod:
  its first run waits on the owner's yes to that job (Q21, `docs/runbooks/PTD-REFRESH.md`).
- `fee_estimates` (Q42), the fee-table update (PROFIT-B5), and the Amazon fee estimate (PROFIT-B9).
- Error-map rows for the competitor reads (W3CA-17b): closed on 24 Dec 2026, nothing valid to add.
  Amazon's reference pages and its public model files for `getCatalogItem` and
  `getCompetitivePricing` publish HTTP statuses and no list of error codes; the one code string,
  `InvalidInput`, is a sandbox example. These reads never ask the error map: the adapter answers
  them by HTTP status. The map is shared with the publish path, so a row made up for a read could
  change how a publish error is shown.
- The final gate list (S8) was written after the release. It names the gates with no run on the
  released tree.

### R-W4 hazards (PROFIT-15)

- **Every fee is unknown.** No fee table is seeded, so `POST /profit/calculate` answers
  `fee_source` `none` with the warning `fees_not_set`, and every fee, payout, profit, margin,
  break-even and target price is null, never 0. Tests: `test_none_reads_fees_not_set_and_no_amount`
  and `test_the_costs_never_turn_into_a_number`.
- **Money stays local.** Paise and bps live in the money module, which imports no API, database,
  repository, worker or adapter module and no SQLAlchemy, psycopg, FastAPI, Starlette or Alembic
  (the `money-is-pure` import contract), until the money rules are final (Q1).
- **The update is a 501 stub.** `PATCH /profit/fee-tables/{fee_table_id}` answers 501 for owner
  and admin and 403 for the other roles, whatever the switch, until PROFIT-B5
  (`test_only_the_update_is_still_a_stub`). So no brand can write a fee table in R-W4.
- `amazon_estimate` is in the fee-source vocabulary but is never sent until Q42.
- **Competitor reads.** They are GETs, so the publish kill switch does not stop them (H07). Their
  only gate is `COMPETITORS_ENABLED`.

**Check.** `SELECT count(*) FROM fee_tables;` must read 0 (no tenant column is read). Above 0 means
a write path exists that this file does not know: stop and look. No prod result is recorded yet.
`deploy.sh prod ops v2-reads` prints this count and exits 1 above 0.

**Rollback.** `PROFIT_ENABLED` is already `false`; `COMPETITORS_ENABLED=false` turns the competitor
view off alone. A code rollback below
R-W4 leaves the empty `fee_tables` table, which no older image reads. The schema never goes down.

### GA per switch (R11)

Q28's default (every switch stays `pilot` at R-W4) is not used: since 17 Dec the owner's rule puts
delivered work on for every brand unless a fact only the owner has is missing (S4). Q28 stays the
owner's; this table records the state and decides nothing. One switch is `pilot` today,
`NEW_CATEGORIES_ENABLED`, and `V2_PILOT_TENANT_IDS` lists one brand.

| Switch | `prod.env` | State | What moves it |
|---|---|---|---|
| `LISTING_HEALTH_ENABLED` | `true` | Every brand since R-W1 | Done |
| `CATALOG_IMPORT_ENABLED` | `true` | Every brand since #263 | Done |
| `MONITORING_ENABLED` | `true` | Every brand since #263 | Done |
| `LISTING_HEALTH_ADOPT_ENABLED` | `true` | Every brand since #263 | Done |
| `LISTING_HEALTH_FIXES_ENABLED` | `true` | Every brand since #264 | Done |
| `CATEGORY_REQUESTS_ENABLED` | `true` | Every brand since #267 | Done |
| `AI_SPEND_VIEW_ENABLED` | `true` | Every brand since #267 | Done |
| `KEYWORDS_ENABLED` | `true` | Every brand, with engine v0.16.0 (owner via chat 25 Dec) | Done. Back to `false` with an engine that sends no keyword part |
| `NEW_CATEGORIES_ENABLED` | `pilot` | Pilot | One brand since 2026-12-26 ("Other clothing", S11); the owner's word for every brand |
| `COMPETITORS_ENABLED` | `true` | Every brand since 23 Dec (Q4) | Done |
| `PROFIT_ENABLED` | `false` | Off | The fee numbers and the owner's OK |

**The creation gate** (`CREATION_GATE_MODE`, not a V2 switch) is `score` in `prod.env` and `off` in
`staging.env`; `test_creation_gate_mode_is_committed` (`test_gcp_deploy.py`) holds both values. It
goes out with the 0.13.0 engine pin, so a brand's first automatic scores come from the engine that
gives one listing one score. It needs no migration. The web sentence on Review that a problem
"blocks this listing" has to be live as corrected before it. One score costs USD 0.0006 on average and 0.0009 at most (37 listings on the
prod model, 23 Dec), about 0.12 to 0.17 for 200 rows. After the flip, draft one listing on the Staff test brand and read its score on Review, then watch the share of
`creation_gate.finished` lines with a `cause`, the 429s and the drafting time (S10). Rollback:
`CREATION_GATE_MODE=off` and redeploy.

`fix` is built and stays unused until a real-model run shows that kept rewrites raise the score.
It also waits for its own proof on the pinned engine. `health_gate.rewrite` in
the job's `result_json`, and the same field of `creation_gate.finished`, holds the score before,
the changed fields and the `cause` of a rewrite that was not kept. Going back to `score`, or
turning `LISTING_HEALTH_FIXES_ENABLED` off, stops the rewrites alone.

**A move to every brand** is one S5 flip with `true`. From `pilot`: take the switch out of
`V2_PROD_PILOT` and put it in its week set; when no switch is `pilot` any more, clear
`PROD_PILOT_TENANT_IDS` and `V2_PILOT_TENANT_IDS`. Update the switch's ENV.md row and this table in
the same PR, then watch 1 h (S5 step 9).
