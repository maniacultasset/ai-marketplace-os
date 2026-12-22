# V2 Week 4 release record (prod, 21-22 Dec 2026)

What runs in prod for V2 Week 4 and the follow-ups to 22 Dec, how to roll it back, and the proof
behind it. Tech-lead doc task: W4-D03. Times are UTC. Facts come from the merged PRs, `prod.env` at
each release sha, and the project's delivery ledger (21 and 22 Dec entries). No tenant, listing,
job or fix id is recorded here. What the ledger does not hold (most API and worker revisions and
image digests) is left out, not guessed.

## What it carries

- Migration `0051_v2_fee_tables` (expand only): one empty table, and two DB functions restated.
- Profit tier A (`POST /profit/calculate`, `GET /profit/fee-tables`), switched off.
- The competitor routes (read and refresh), switched off.
- `latest_health` on the listings read, which the Products page shows as the Health column.
- Two alerts (scan budget, missed monitor pass) and the `scan` queue in the latency rollup.
- The acceptance run (`make v2-acceptance`) and the release runbook (`docs/runbooks/V2-RELEASE.md`).

## Release history

| Merged | Backend | PR | What it did |
|---|---|---|---|
| 21 Dec 11:38 | `48231a0f` | #270 | Week 4 code and 0051. No switch changed state |
| 21 Dec 13:50 | `b92c3e7d` | #271 | The M4-01 load run (`make load-scan-vs-draft`). Tests and scripts only, not released on its own |
| 21 Dec 15:07 | `21ec32d8` | #272 | A scan gets its own 75 s model budget (`HEALTH_SCAN_TIMEOUT_SECONDS`). The fix job keeps 40 s |
| 21 Dec 15:20 | `3a77e046` | #273 | A fix is not verified when its targeted check was not measured again |
| 22 Dec 13:51 | `6a3c32f1` | #275 | A dated CI exception for a dependency advisory. No runtime change |
| 22 Dec 15:36 | `1fe79982` | #274 | A fix retry carries why the earlier rounds failed. Engine v0.11.0 ignores it |
| 22 Dec 15:36 | `baa8cfab` | #276 | Scans send the product's stored attribute facts, marketplace values not yet confirmed included, and the brand voice. Engine v0.11.0 ignores both |

#274, #275 and #276 went live together as `baa8cfab` (22 Dec 15:41): API revision
`aimos-api-00286-siw`, worker revision `aimos-worker-00079-rwk`, image `sha256:af4b53ff...`. No
migration and no switch change.

Web: #120 merged as `33468fd` (21 Dec, Vercel OK), #121 as `183dd2c` (21 Dec, tests only), #122 as
`4e10d3d` (22 Dec: the variants step opens with the category's own size system and keeps a
confirmed GTIN exemption).

Before #270, prod was backend `d3b49394` (#269, `docs/v2/RELEASE-W3.md`).

## Switches (`scripts/deploy/gcp/prod.env`)

| Switch | At `48231a0f` and at `baa8cfab` |
|---|---|
| `PROFIT_ENABLED` | `false` (new in #270): waits on the fee numbers and the owner's OK |
| `COMPETITORS_ENABLED` | `false`: waits on the owner's policy OK (Q4) |
| `KEYWORDS_ENABLED` | `false`: engine v0.11.0 sends no keyword part |
| `NEW_CATEGORIES_ENABLED` | `false`: the category data (Q8) is not in |
| Every other V2 switch | `true` for every brand, unchanged (`docs/runbooks/V2-RELEASE.md`, "GA per switch") |
| `V2_PILOT_TENANT_IDS` | blank |
| `PIPELINE_REF` | `d63f8388` (v0.11.0), unchanged |

## Rollback

The schema stays at `0051_v2_fee_tables` or above; it is never downgraded in prod. Pick the
smallest step:

1. **Switch off.** Profit and competitors are already `false`. Any other switch goes off alone, as
   in `docs/runbooks/V2-RELEASE.md` S6.
2. **Code, one step.** From `baa8cfab` back to `3a77e046` (image `sha256:2c7f5b40...`). It drops
   only #274 and #276, which the pinned engine does not read.
3. **Code, below Week 4.** `d3b49394` runs safely on 0051 (the proof below). It drops the Health
   column's data, the two new alerts, the 75 s scan budget (#272) and the re-score check of #273, so
   a fix could pass without its check being measured again. Prefer `3a77e046`. Read S6 and S10 of
   the runbook before going lower.

## Proof

Before #270 (local):

- e2e-fresh and the 200-row bulk draft load: green on `688181f1`.
- `make v2-acceptance`: failed on `688181f1` at the "Bring into Kuinn" step (HTTP 422), because the
  test's catalog row had no bullets or description. Green on `36ba538c`, which adds them. The
  released tree differs from `36ba538c` in 3 test files only, one of them this run's own script. No
  run on the released tree is recorded.

After #270 (local):

- Expand-only proof of 0051 (S9): prod code `d3b49394` on 0051, 9,968 passed, 54 failed. All 54 are
  expected (migration round trips, model drift, reruns of 0042, fixed lists that do not name
  `fee_tables`, the 0052 head pin). 0 real. S9 asks for this before the release. Two earlier runs
  failed on the test setup, and the counted run ended at 12:28, after 0051 was in prod.
- Playwright `@v2` on web `33468fd` and a stack of the released backend with the prod switches. First
  run: 21 passed, 3 failed (2 from the login limit in the test setup, 1 a spec bug fixed in web
  #121). Rerun: 23 passed, 0 failed, 10 skipped. The skips are switch states not set in that run,
  the Amazon import (no connected account) and the alert detail (no alert in fresh data).
- M4-01 load, stub model: passed on 21 Dec. Three more runs on 22 Dec against a limit of 0.75 gave
  0.731 (failed), 0.756 and 0.753, so the margin is thin (`docs/v2/BULK-CAPACITY.md`).

In prod:

- #270: 0051 applied by the migrate job, smoke OK, no error logs in the services, the worker or the
  jobs.
- #273: no errors after the deploy.
- `baa8cfab`: smoke OK. On the Staff test brand a scan ran, and Fix with Kuinn refused a listing
  whose only open point needs the seller. A fix on a second listing ran 3 rounds, was dropped by the
  safety checks, and the listing went back to the state it had before.

Not proven:

- A fix that reaches approval in prod: none is recorded up to 22 Dec.
- The load run with the real model.
- Profit and competitors in prod: both are off, so only their switched-off state is live.
- The Week 4 screens on the Staff test brand, step by step. The owner confirmed the delivery on
  22 Dec; no step results are recorded.

## Known gaps

- Engine v0.11.0 does not read the failed rounds (#274) or the seller's facts and brand voice (#276).
  They start to matter with the next engine pin.
- #278 (`8b38a5d7`, merged 22 Dec) sends gender and country of origin too and leaves out marketplace
  values the seller has not confirmed. It must be in prod before an engine that reads these facts is
  pinned.
- Profit needs fee numbers, competitors the owner's policy OK (Q4), keywords an engine that sends
  them, and new categories the owner's data (Q8).
- No Week 4 gate and no V2 contract tag is recorded (`docs/v2/TAG-HANDOVER.md`).
