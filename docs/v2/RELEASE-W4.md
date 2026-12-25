# V2 Week 4 release record (prod, 21-23 Dec 2026)

What runs in prod for V2 Week 4 and the follow-ups to 23 Dec, how to roll it back, and the proof
behind it. On 23 Dec prod ran backend `fc3e2afc` (#284); later releases are in
`RELEASE-W1.md`, "Since this record". Tech-lead doc task: W4-D03. Times are UTC. Facts
come from the merged PRs, `prod.env` at each release sha, and the project's delivery ledger (21 to
23 Dec entries). No tenant, listing,
job or fix id is recorded here. What the ledger does not hold (most API and worker revisions and
image digests) is left out, not guessed.

## What it carries

- Migration `0051_v2_fee_tables` (expand only): one empty table, and two DB functions restated.
- Profit tier A (`POST /profit/calculate`, `GET /profit/fee-tables`), switched off.
- The competitor routes (read and refresh), switched off in #270 and on for every brand since #282.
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
| 22 Dec 17:00 | `7ca2b352` | #277 | An alert test that crossed its time window, and the load record. Tests and docs only |
| 22 Dec 17:00 | `8b38a5d7` | #278 | Scans also send gender and country of origin, and leave out marketplace values the seller has not confirmed. Engine v0.11.0 ignores both |
| 23 Dec 04:05 | `ddd4d91f` | #280 | A fix is judged on the facts of its base scan, a stale scan is refused at the request, and an unsent sign-up mail raises an alert |
| 23 Dec 06:16 | `fcc2db3f` | #281 | A listing whose newest version is not what is live is scanned as its draft |
| 23 Dec 06:56 | `e2101cac` | #282 | `COMPETITORS_ENABLED=true` for every brand |
| 23 Dec 08:10 | `6480c178` | #283 | Fix reasons in the seller's words, the changed text of a fix, honest bulk counts, clearer Inbox health rows |
| 23 Dec 10:38 | `fc3e2afc` | #284 | Score movement and coverage, why Kuinn stopped a fix, and Inbox warnings closed once a fix is verified live |
| 23 Dec 12:05 | `1ff786f9` | #285 | Two timing tests made steadier on slow runners. Tests only, not released |

#274, #275 and #276 went live together as `baa8cfab` (22 Dec 15:41): API revision
`aimos-api-00286-siw`, worker revision `aimos-worker-00079-rwk`, image `sha256:af4b53ff...`. No
migration and no switch change.

The releases of 23 Dec. None carries a migration, and only #282 changes a switch:

| Live | Backend | Carries | API revision |
|---|---|---|---|
| 04:10 | `ddd4d91f` | #277, #278, #280 | `aimos-api-00289-yay` |
| 06:20 | `fcc2db3f` | #281 | `aimos-api-00292-gig` |
| 07:00 | `e2101cac` | #282 | `aimos-api-00295-pun` |
| 08:15 | `6480c178` | #283 | not recorded |
| 10:47 | `fc3e2afc` | #284 | not recorded |

Web: #120 merged as `33468fd` (21 Dec, Vercel OK), #121 as `183dd2c` (21 Dec, tests only), #122 as
`4e10d3d` (22 Dec: the variants step opens with the category's own size system and keeps a
confirmed GTIN exemption), #123 as `21c119d` and #124 as `4f5beef` (22 Dec). On 23 Dec: #125 as
`dda8c84`, #126 as `c0d84df` (after its backend #283), #127 as `0b0c1af` (before its backend #284,
because an older web misreads the new fix-history events), #128 as `d93802f` and #129 as `9c945c5`.

Before #270, prod was backend `d3b49394` (#269, `docs/v2/RELEASE-W3.md`).

## Switches (`scripts/deploy/gcp/prod.env`)

| Switch | At `fc3e2afc` |
|---|---|
| `PROFIT_ENABLED` | `false` (new in #270): waits on the fee numbers and the owner's OK |
| `COMPETITORS_ENABLED` | `true` for every brand since `e2101cac` (23 Dec, the owner's OK of Q4). `false` before that |
| `KEYWORDS_ENABLED` | `false`: engine v0.11.0 sends no keyword part. Turned on for every brand on 25 Dec, with engine v0.16.0 (`docs/runbooks/V2-RELEASE.md` S4) |
| `NEW_CATEGORIES_ENABLED` | `false`: the category data (Q8) is not in |
| Every other V2 switch | `true` for every brand, unchanged (`docs/runbooks/V2-RELEASE.md`, "GA per switch") |
| `V2_PILOT_TENANT_IDS` | blank |
| `PIPELINE_REF` | `d63f8388` (v0.11.0), unchanged |

## Rollback

The schema stays at `0051_v2_fee_tables` or above; it is never downgraded in prod. Pick the
smallest step:

1. **Switch off.** Profit is already `false`. Competitors: set `COMPETITORS_ENABLED=false` and
   release. The stored results stay and the routes answer 501. Any other switch goes off alone, as
   in `docs/runbooks/V2-RELEASE.md` S6.
2. **Code, one step.** From `fc3e2afc` back to `6480c178`. It drops only #284. Web #127 and
   #128 ran in prod on that backend. Web #129 went live after #284 and has not run on it.
3. **Code, further.** One release at a time, each the rollback of the one after it: `e2101cac`,
   `fcc2db3f` (competitors off again), `ddd4d91f`, `baa8cfab` (image `sha256:af4b53ff...`), then
   `3a77e046` (image `sha256:2c7f5b40...`).
4. **Code, below Week 4.** `d3b49394` runs safely on 0051 (the proof below). It drops the Health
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

Before the releases of 23 Dec:

- The 11 CI checks were green on the last commit of #280, #281, #282, #283 and #284, and the tree of
  each merge commit is the tree that was checked.
- `v2_acceptance.sh`, 16 legs on the stub engine: green on `e2101cac` and on the tree of
  `6480c178`. For #284 it was green on an earlier commit of the branch, not on the released tree.
  Every one of these runs had competitors off (only the two 501s are checked), unlike prod since
  `e2101cac`.
- `competitors.sh` with the switch on: green on the branch of #282.
- Playwright: 26 passed, 0 failed, 12 skipped with web #127 on the backend that was live then, before
  web #127 was merged. 51 passed, 0 failed, 2 skipped for web #129.
- The nightly run on `ddd4d91f` (forced): every leg green but one random-order seed, which failed on
  one timing line. #285 fixes that test. No nightly has run on a later commit.

In prod:

- #270: 0051 applied by the migrate job, smoke OK, no error logs in the services, the worker or the
  jobs.
- #273: no errors after the deploy.
- `baa8cfab`: smoke OK. On the Staff test brand a scan ran, and Fix with Kuinn refused a listing
  whose only open point needs the seller. A fix on a second listing ran 3 rounds, was dropped by the
  safety checks, and the listing went back to the state it had before.
- `ddd4d91f`: smoke OK. On the Staff test brand a fix on an old scan was refused with "Scan again
  first" after the product facts changed. After a new scan, a fix passed its safety checks in round
  3 and drafted a version that waits for a person, Content Quality 81 to 85. It is the first fix to
  pass in prod.
- `fcc2db3f`, `e2101cac`, `6480c178` and `fc3e2afc`: smoke OK, and about 30 minutes of logs after
  each with no error line and no 5xx. After `e2101cac` the API and the worker both carried
  `COMPETITORS_ENABLED=true`.

Not proven:

- A fix that is approved, published and verified live in prod: none is recorded up to 23 Dec.
- The load run with the real model.
- Profit in prod: it is off, so only its switched-off state is live.
- A competitor refresh in prod: none was asked for in the watch after the switch went on. The sales
  rank is proven on the fake marketplace only.
- The close of an Inbox health row by the status sync (#283): no status sync was due in prod in the
  week before, so the database tests and the acceptance run prove it, not prod.
- The Week 4 screens on the Staff test brand, step by step. The owner confirmed the delivery on
  22 Dec; no step results are recorded.

## Known gaps

- Engine v0.11.0 does not read the failed rounds (#274) or the seller's facts and brand voice (#276).
  They start to matter with the next engine pin.
- #278, which an engine that reads these facts needs, is in prod since `ddd4d91f`.
- Profit needs fee numbers, and new categories the owner's data (Q8). Keywords needed an engine that
  sends them: closed later by the v0.13.0 pin, and by the switch on 25 Dec with engine v0.16.0.
- The final gate list is `docs/runbooks/V2-RELEASE.md` S8. It names what was last proven where.
- No Week 4 gate and no V2 contract tag is recorded (`docs/v2/TAG-HANDOVER.md`).
