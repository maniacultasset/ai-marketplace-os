# V2 Week 1 release record (prod, 11 Dec 2026)

**This is the record of 11 Dec 2026, not of today.** Later releases changed the engine, the switches
and the rollback steps: see "Since this record" at the end.

What ran in prod for V2 Week 1 on that day, how it could be rolled back, and the prod evidence behind it.
Tech-lead doc task: M5-03 (release checkpoint). Times are UTC. The log lines come from read-only Cloud
Logging reads on `aimos-prod`; revisions and image digests come from the deploy output of each
release. No tenant, job or scan id is recorded here.

## What was live on 11 Dec 2026

| Part | Value |
|---|---|
| Backend | `51772704` (11 Dec: #251 `59993349`, a published listing is scanned from a fresh read, P0-3; #249, engine pin v0.10.0) |
| API revision | `aimos-api-00229-hof`, image digest `sha256:132c9dae...`; worker revision `aimos-worker-00060-w52` (same image) |
| Health engine pin | `PIPELINE_REF=66db10cb` (`scripts/deploy/gcp/prod.env:112`), mkos-pipeline v0.10.0: `evaluate_listing` only, no `propose_fix`, no model calls. Compliance reads `unknown` when no compliance check is scored; overall reads `insufficient_data` ("not enough data") in place of a would-be Healthy when content coverage is under 0.6, or when nothing is scored. A thin scan whose scored checks are poor keeps its band |
| Contract | mkos-schemas 3.0.0 at `ac436176` (#247: compliance `unknown`, band `insufficient_data`, snapshot origin `scan_refresh`); untagged, see "Known issues" |
| Migration head | `0049_v2_unknown_scan_refresh` (CANON ledger rows 0042, 0045, 0046, 0049) |
| Web | `fddc5433` (web #113: shows "Not enough data" and "Unknown") |

The 0.10.0 engine had just gone live, and no prod scan had shown it yet (see "Prod evidence").

### Release history

| Date (UTC) | Backend | Engine pin | API revision | What it added |
|---|---|---|---|---|
| 9 Dec 16:05 | `7719aed8` (#239) | `79fc22e7` (v0.9.0) | `aimos-api-00220-xeg` | Engine core; the migrate job loads the check registry |
| 10 Dec 08:07 | `cfb5ba1b` (#240-#243) | `79fc22e7` | `aimos-api-00223-vik` | Draft scans run the marketplace check as V1 does |
| 10 Dec 17:22 | `ac436176` (#244, #245, #247, #248) | `79fc22e7` | `aimos-api-00226-bap` | Contract values and migration 0049; one-off `checks load --file` job (#245) |
| 11 Dec 05:06 | `51772704` (#249, #251) | `66db10cb` (v0.10.0) | `aimos-api-00229-hof` | Engine v0.10.0; fresh read for published scans |

Web `fddc5433` has been live since 10 Dec 17:19 (Vercel), before the engine that emits the new
values went live on 11 Dec.

## Prod flags (`scripts/deploy/gcp/prod.env` at `51772704`)

| Flag | Value | Effect |
|---|---|---|
| `LISTING_HEALTH_ENABLED` (:170) | `true` | Listing Health and bulk drafting are on |
| `V2_PILOT_TENANT_IDS` (:171) | blank | On for every tenant, not a pilot list (owner call, 7 Dec; an open deviation in `security-audit.md`) |
| `HEALTH_SCAN_DAILY_BUDGET_USD` / `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` (:173-174) | 2.00 / 0.50 | Scan budget, platform / per brand per UTC day |
| `LLM_DAILY_BUDGET_USD` / `LLM_TENANT_DAILY_BUDGET_USD` (:177-178) | 20 / 3 | Drafting caps, unchanged |
| `V2_ENGINE_GATE_PASSED` (`apps/api/tests/meta/test_gcp_deploy.py:3448`) | `False` | `79fc22e7` and `66db10cb` are in `V2_ENGINE_NO_FIX_PIPELINE_REFS`: every fix request answers 409 "Fixes are not available yet." |
| `AMAZON_PUBLISH_ENABLED` (:205) | `true` | V1 approve-then-publish, unchanged |
| `FLIPKART_ENABLED` (:193) | `false` | Unchanged |
| `WORKER_ENABLED` (:80) | `true` | Worker queues `default`, `publish`, `scan`, `periodic` |

## Rollback

**Do not use these steps today.** They were for the release of 11 Dec. Today's steps are in
`docs/runbooks/V2-RELEASE.md`.

Pick the smallest step that removes the problem. Migration 0049 is never downgraded in prod
(RULES §7); the schema stays at `0049_v2_unknown_scan_refresh` in every step.

1. **Engine only.** Set `PIPELINE_REF` back to v0.9.0 = `79fc22e77a069c2d4647a2b1ed84e20e65ffe0e7`
   and redeploy the current backend. New scans then stop writing `unknown` and
   `insufficient_data`; scans already stored with them still read fine, because the backend
   accepts both. One step deeper is v0.8.4 = `3ed2bf6a6226b62d6e544f6abfadfd8d1657643e`: scans
   then end `unavailable` again, and V1 generation is the same on every pin.
2. **Code.** The oldest safe image is `ac436176` (#247, revision `aimos-api-00226-bap`, digest
   `sha256:8434cdbf...`, `PIPELINE_REF=79fc22e7`). It reads every 0049 value, and it only drops
   #251's fresh read for published scans.
3. **Older images, only if no row holds a new value.** `cfb5ba1b` (digest `sha256:f94e092f...`)
   and `7719aed8` (digest `sha256:f68c34fd...`) both pin `79fc22e7`, but they predate 0049: their
   models refuse a stored `insufficient_data` band or `unknown` compliance on
   `GET /listing-health/scans*`. Since the 0.10.0 engine went live, any scan can store those
   values. Before you pick one of these images, count the `health_scans` rows with
   `band = 'insufficient_data'` or `compliance_state = 'unknown'`, and the `listing_snapshots`
   rows with `origin = 'scan_refresh'`. Use them only when all three counts are 0.
4. **Feature off.** Set `LISTING_HEALTH_ENABLED=false` and redeploy the current backend: the V2
   routes answer 501. Let the `scan` queue drain before any code rollback to a pre-V2 image
   (`b50de7a0` cannot read `health_scan` jobs). The 0046 rollback steps for fixes and batch items
   are in `docs/architecture/DATABASE.md` Appendix C, "Rollback".

## Prod evidence

| What | Log line | When (UTC) |
|---|---|---|
| 0042 and 0045 applied | `Running upgrade 0041_category_suggestion_flags -> 0042_v2_listing_health`, then `0042 -> 0045`; migrate execution `aimos-migrate-wns5h` | 7 Dec 14:45 |
| 0046 applied | `Running upgrade 0045_v2_bulk_draft -> 0046_v2_week1_v11`; `capabilities load: ok (45 inserted, 0 unchanged)`; execution `aimos-migrate-z4c4q` | 8 Dec 13:27 |
| Check registry loaded | `checks load: ok (14 inserted, 0 unchanged, 14 promoted)` after `migrate: ok (head 0046_v2_week1_v11)`; execution `aimos-migrate-6xstf` | 9 Dec 16:05 |
| Worker queues | `worker.started` with queues `default;publish;scan;periodic` | 9 Dec 16:07 |
| V1 drafting still works | `Job listing_generate[...] ended with status: Success` | 9 Dec 16:11 |
| A scan ran end to end | `job.claimed` kind `health_scan`, then `health_scan.stored`, then `job.finished` status `succeeded` (0.6 s) | 9 Dec 16:42 |
| Registry reload (cfb5ba1b) | `checks load: ok (0 inserted, 14 unchanged, 0 promoted)`; execution `aimos-migrate-kqt5z` | 10 Dec 08:07 |
| One-off checks load job | `checks load: ok (0 inserted, 14 unchanged, 0 promoted)`; job `aimos-checks-load`, execution `aimos-checks-load-z8hgg`, on the `cfb5ba1b` prod image, no deploy | 10 Dec 14:15 |
| 0049 applied | `Running upgrade 0046_v2_week1_v11 -> 0049_v2_unknown_scan_refresh`, then `migrate: ok (head 0049_v2_unknown_scan_refresh)`; execution `aimos-migrate-5f4mh` | 10 Dec 17:22 |
| Head 0049 on 51772704 | `migrate: ok (head 0049_v2_unknown_scan_refresh)` (2026-12-11T05:06:25Z), then `checks load: ok (0 inserted, 14 unchanged, 0 promoted)` (05:06:46Z); execution `aimos-migrate-l2sgk` | 11 Dec 05:06 |

"14" is pairs, not checks: the `checks load` counts are `(marketplace, category)` pairs, the
seed's 2 marketplaces x 7 V1 categories (`ChecksCounts` in `apps/api/app/db/platform_loads.py`).
The seed loaded once (9 Dec) and then loaded four more times with no change (two migrate runs and
the one-off job on 10 Dec, one migrate run on 11 Dec), so the load is idempotent in prod.

The one-off job ran the unchanged v1 seed file, so it proves the no-deploy path works but did not
create a `checks_version` 2. A weight change file waits for the founder's weight approval.

The 9 Dec 16:42 scan proves the path runs: a `health_scan` job was claimed, a report was stored
(`health_scan.stored`) and the job ended `succeeded`. It does not prove the report is right. The
same scan logged `ptd.missing` for its product type, so the attribute checks had no definitions
to read.

Deploys of 7-9 Dec: the migrate job ran 7 times (7 Dec 14:45 and 17:00; 8 Dec 09:44 and 13:27;
9 Dec 12:22, 13:25 and 16:05), all before the SEC-01 sign-off of 22 Dec (`security-audit.md`). The
plan asked for the sign-off first. The order cannot be undone.

Not shown yet: a prod `health_scan.stored` line from engine v0.10.0, such as a thin draft that
reads `insufficient_data`. The next Staff scan on `51772704` gives it.

## Known issues

- **Tags.** On 11 Dec the pipeline remote had no `v0.9.0` (`79fc22e7`) or `v0.10.0` (`66db10cb`) tag.
  Both were added on 22 Dec. The contract version 3.0.0 is final since 27 Dec; 2.0.0 and 2.1.0 were
  never tagged (`TAG-HANDOVER.md`).
- **Engine version string.** At `66db10cb`, `pyproject.toml` and `ENGINE_VERSION` both read
  0.10.0. But package 0.9.0 (`79fc22e7`) also wrote `health-0.10.0`, so stored reports from both
  pins carry the same string, and an engine-only rollback returns to that state. Tell the two
  apart by scan date against the release history above.
- **Report truth.** Since `cfb5ba1b` (#243) a draft scan runs the marketplace check as V1 does,
  so a draft V1 blocks no longer reads Compliance "Clear". Since engine v0.10.0, compliance reads
  `unknown` when no compliance check is scored, and a low-coverage report reads "not enough data"
  in place of "Healthy" (not yet shown by a prod scan). Fixes were off (409) on 11 Dec. They are on for
  every brand since 17 Dec (#264, engine v0.11.0).
- **No pilot tenant.** The flag is on for every brand. The Staff test brand was the pilot list from 16 to
  17 Dec (#262), for the Week 2 switches only. The list is blank again and the flag is on for every
  brand, so no "only on the test brand" gate can be shown.
- **Alerting.** Open owner item; tracked in the private SEC-01 record.

## Since this record

The later weeks have their own pages: `RELEASE-W2.md`, `RELEASE-W3.md` and `RELEASE-W4.md`. The releases
below also change Week 1 parts. Times are UTC.

| Merged | Live | Backend | Engine | What it changed for Week 1 |
|---|---|---|---|---|
| 24 Dec 04:11 | by 24 Dec 04:18 | `3c09ebae` (#287) | v0.13.0 | Every new draft gets a health score (`CREATION_GATE_MODE=score`) |
| 24 Dec 05:22 | 24 Dec 05:28 | `a07e0ce2` (#288) | v0.13.0 | Staff tools, and the cost report command |
| 24 Dec 07:14 | by 24 Dec 07:18 | `4a012e5c` (#289) | v0.13.0 | A sent fix can be undone |
| 24 Dec 09:06 | 24 Dec 09:12 | `ac2709d1` (#290) | v0.13.0 | Clearer reports for listings that are gone; fixes aim at the right field |
| 24 Dec 10:49 | by 24 Dec 10:54 | `7c5581de` (#291) | v0.14.0 | The new engine; a category's colour rule also reads the variants |
| 24 Dec 13:09 | 24 Dec 13:13 | `0a615456` (#292) | v0.14.1 | One speed fix in how a family title is cleaned |
| 24 Dec 15:34 | 24 Dec 15:41 | `0e483df3` (#294, with #293) | v0.15.0 | A product with variants is judged on what the seller and its variants say |
| 25 Dec 06:46 | 25 Dec 06:51 | `0888cdbc` (#296) | v0.16.0 | Fixes reach every field a wrong word stands in, and may not change a size, pack count, fabric weight or lining the seller gave |
| 25 Dec 12:22 | 25 Dec 12:26 | `1c3b2277` (#299, with #298) | v0.16.0 | A fix asks the marketplace only when it may |
| 25 Dec 16:57 | 25 Dec 17:01 | `b4503535` (#301) | v0.16.0 | Keywords on for every brand |
| 26 Dec 08:21 | 26 Dec 08:26 | `19eaf5df` (#300) | v0.16.1 | A detail Kuinn wrote from the seller's facts is never called wrong; a fixed title adds no detail nobody gave |
| 26 Dec 15:00 | 26 Dec 15:05 | `3811e3f8` (#302) | v0.16.1 | Code for clothing with no category of its own; switched off |
| 26 Dec 17:10 | 26 Dec 17:14 | `a82ea382` (#303) | v0.16.1 | An edit of a blocked draft is saved, and an open problem counts once |
| 26 Dec 18:34 | 26 Dec 18:38 | `fe9a1109` (#304) | v0.16.1 | Clothing with no category of its own: on for one pilot brand, draft only |

Still true: drafts are scored, not rewritten (`CREATION_GATE_MODE` is not `fix`), and no Week 1 gate is
recorded green (`TAG-HANDOVER.md`).
