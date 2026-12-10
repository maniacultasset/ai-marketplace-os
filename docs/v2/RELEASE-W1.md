# V2 Week 1 release record (prod, 9 Dec 2026)

What runs in prod for V2 Week 1, how to roll it back, and the prod evidence behind it. Tech-lead
doc task: M5-03 (release checkpoint). Times are UTC. The
evidence comes from read-only Cloud Logging reads on `aimos-prod`; no tenant, job or scan id is
recorded here.

## What is live

| Part | Value |
|---|---|
| Backend | `7719aed8` (main, #239: engine pin v0.9.0, check registry loaded on migrate) |
| API revision | `aimos-api-00220-xeg`, image digest `sha256:f68c34fd...` |
| Health engine pin | `PIPELINE_REF=79fc22e7` (`scripts/deploy/gcp/prod.env:111`), mkos-pipeline v0.9.0: `evaluate_listing` only, no `propose_fix`, no model calls |
| Contract | mkos-schemas 3.0.0 (`packages/schemas/pyproject.toml`; untagged, see "Known issues") |
| Migration head | `0046_v2_week1_v11` (CANON ledger rows 0042, 0045, 0046) |
| Web | `b40bb304` (web main; health page, bulk review) |

## Prod flags (`scripts/deploy/gcp/prod.env` at `7719aed8`)

| Flag | Value | Effect |
|---|---|---|
| `LISTING_HEALTH_ENABLED` (:169) | `true` | Listing Health and bulk drafting are on |
| `V2_PILOT_TENANT_IDS` (:170) | blank | On for every tenant, not a pilot list (owner call, 7 Dec; an open deviation in `security-audit.md`) |
| `HEALTH_SCAN_DAILY_BUDGET_USD` / `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` (:172-173) | 2.00 / 0.50 | Scan budget, platform / per brand per UTC day |
| `LLM_DAILY_BUDGET_USD` / `LLM_TENANT_DAILY_BUDGET_USD` | 20 / 3 | Drafting caps, unchanged |
| `V2_ENGINE_GATE_PASSED` (`apps/api/tests/meta/test_gcp_deploy.py:3254` @7719aed8) | `False` | v0.9.0 is in `V2_ENGINE_NO_FIX_PIPELINE_REFS`: every fix request answers 409 "Fixes are not available yet." |
| `AMAZON_PUBLISH_ENABLED` | `true` | V1 approve-then-publish, unchanged |
| `FLIPKART_ENABLED` | `false` | Unchanged |
| `WORKER_ENABLED` | `true` | Worker queues `default`, `publish`, `scan`, `periodic` |

## Rollback

Pick the smallest step that removes the problem.

1. **Engine only.** Set `PIPELINE_REF` back to v0.8.4 = `3ed2bf6a6226b62d6e544f6abfadfd8d1657643e`
   and redeploy. Scans then end `unavailable` again; V1 generation is the same on both pins.
2. **Code.** Redeploy the image of `b7210f40` (#238, the main commit before #239; its
   `PIPELINE_REF` is `3ed2bf6`). The schema stays at `0046` (expand only). The check registry rows
   stay loaded, so a scan still gets past `CATEGORY_NOT_MAPPED`, reserves scan budget and ends
   `unavailable`.
3. **Feature off.** Set `LISTING_HEALTH_ENABLED=false` and redeploy: the V2 routes answer 501.
   Then let the `scan` queue drain before any code rollback to a pre-V2 image (`b50de7a0` cannot
   read `health_scan` jobs). The 0046 rollback steps for fixes and batch items are in
   `docs/architecture/DATABASE.md` Appendix C, "Rollback".

No migration downgrade runs in prod (RULES §7).

## Pending: migration 0049 and the honest empty-scan values (not applied)

Owner-approved contract values (10 Dec): compliance `unknown`, overall band `insufficient_data`
("not enough data") and snapshot origin `scan_refresh`. Migration `0049_v2_unknown_scan_refresh`
widens the three matching CHECKs (expand only; CANON ledger row 0049). The migrate step needs the
owner's OK, like every prod release. Deploy order, each step only after the one before it is live:

1. Backend with 0049 (the migrate job moves the head to `0049_v2_unknown_scan_refresh`). Inert on
   its own: pipeline v0.9.0 never emits the new values, and the contract only got wider.
2. The scan-refresh backend change (writes `scan_refresh` snapshots; the current web never renders
   snapshot `origin`, so it is safe any time after step 1).
3. Web that shows "Not enough data" and "Unknown" (its `schema.d.ts` regenerated from step 1's
   merge). The current web crashes on the new band and state values, so it must be live first.
4. Only then the engine: the pipeline re-pins `mkos-schemas` to step 1's merge sha, and the backend
   moves `PIPELINE_REF` to that pipeline release.

**Rollback once the engine emits the new values.** Roll back only `PIPELINE_REF` (to `79fc22e7`,
v0.9.0). Never redeploy backend code older than 0049's merge: its models refuse the stored
`insufficient_data` and `unknown` scans on `GET /listing-health/scans*`. Before step 4, a code
rollback is safe. The schema stays at 0049 either way (no prod downgrade).

## Prod evidence

| What | Log line | When (UTC) |
|---|---|---|
| 0042 and 0045 applied | `Running upgrade 0041_category_suggestion_flags -> 0042_v2_listing_health`, then `0042 -> 0045`; migrate execution `aimos-migrate-wns5h` | 7 Dec 14:45 |
| 0046 applied | `Running upgrade 0045_v2_bulk_draft -> 0046_v2_week1_v11`; `capabilities load: ok (45 inserted, 0 unchanged)`; execution `aimos-migrate-z4c4q` | 8 Dec 13:27 |
| Check registry loaded | `checks load: ok (14 inserted, 0 unchanged, 14 promoted)` after `migrate: ok (head 0046_v2_week1_v11)`; execution `aimos-migrate-6xstf` | 9 Dec 16:05 |
| Worker queues | `worker.started` with queues `default;publish;scan;periodic` | 9 Dec 16:07 |
| V1 drafting still works | `Job listing_generate[...] ended with status: Success` | 9 Dec 16:11 |
| A scan ran end to end | `job.claimed` kind `health_scan`, then `health_scan.stored`, then `job.finished` status `succeeded` (0.6 s) | 9 Dec 16:42 |

"14" is pairs, not checks: the `checks load` counts are `(marketplace, category)` pairs, the
seed's 2 marketplaces x 7 V1 categories (`ChecksCounts` in `apps/api/app/db/platform_loads.py`).

The 16:42 scan proves the path runs: a `health_scan` job was claimed, a report was stored
(`health_scan.stored`) and the job ended `succeeded`. It does not prove the report is right. The
same scan logged `ptd.missing` for its product type, so the attribute checks had no definitions
to read.

Deploys of 7-9 Dec: the migrate job ran 7 times (7 Dec 14:45 and 17:00; 8 Dec 09:44 and 13:27;
9 Dec 12:22, 13:25 and 16:05), all before the SEC-01 sign-off (`security-audit.md`).

## Known issues

- **Engine version string.** At pipeline `79fc22e7`, `ENGINE_VERSION` is `health-0.10.0`
  (`src/mkos_pipeline/health/config.py:24`), while `pyproject.toml:3` says `0.9.0`, so stored
  reports carry `health-0.10.0`. No tag points at `79fc22e7` and the pipeline remote has no
  `v0.9.0` tag (`git tag --points-at`, `git ls-remote --tags origin`, checked 10 Dec). The fix is
  a pipeline PR, then a pin bump.
- **Contract tags.** `schemas-v2.1.0` and `schemas-v3.0.0` are not tagged (Ashish).
- **Report truth.** A blocked draft can read Compliance "Clear", and a 9% coverage report can read
  "Healthy". The backend fix (readiness blockers into the compliance checks) and a contract
  "unknown" compliance state are pending. Fixes stay off (409) until the fix checks are built and
  gated.
- **No pilot tenant.** The flag is on for every brand, and no Kuinn test-brand tenant exists yet,
  so no "on the test brand" gate can be shown.
- **No alerting.** `ALERT_EMAIL` and the Sentry org and project are blank in `prod.env`, so a
  failing `health_scan` or bulk job would go unnoticed (`security-audit.md` F-5).
