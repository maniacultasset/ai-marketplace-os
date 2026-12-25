# V2 Week 2 release record (prod, 16-18 Dec 2026)

What runs in prod for V2 Week 2, how it was switched on, how to roll it back, and the proof behind
it. Tech-lead doc task: W4-E04. Times are UTC. Facts come from the merged PRs, `prod.env` at each
release sha, and the project's delivery ledger (16-18 Dec entries) and the Week 2 local status (expand proof). No tenant, listing, job or fix
id is recorded here. What the ledger does not hold (API and worker revisions, image digests) is
left out, not guessed.

## What it carries

- Migration `0047_v2_market_data` (expand only).
- Catalog import, Bring into Kuinn (adopt), monitoring, keywords and the listing-health retention
  prune, each behind its own switch.
- The fixes switch `LISTING_HEALTH_FIXES_ENABLED` (#260).

## Release history

| Date | Backend | PR | What it did |
|---|---|---|---|
| 16 Dec, deployed 12:14 | `423928aa` | #259 | Week 2 code and 0047. One noreply train commit (`8582d468`, tree equal to the tested head). Every Week 2 switch `false` |
| 16 Dec | `58484cb8` | #260 | Fixes switch, engine aware scan reuse, fix failure metering. Released with `LISTING_HEALTH_FIXES_ENABLED=false` |
| 17 Dec | `b7a3a777` | #262 | Week 2 pilot for the Staff test brand: catalog import, monitoring and adopt `pilot` |
| 17 Dec | `2ae6fb8c` | #263 | Week 2 on for every brand: catalog import, monitoring and adopt `true`; pilot list empty |
| 17 Dec | `96a5529e` | #264 | Engine v0.11.0 pinned (`d63f8388`), fixes `true` for every brand (owner OK, V2-DECISIONS 44) |
| 18 Dec | `814e92b9` | #265 | Week 2 gaps: the fix check ignores blockers already on the listing, sign-out follow-ups (MFA off only), retention prune `true` |

Web: #117 merged as `5e98d61` (16 Dec, Vercel OK), then #118 as `2e3bb77` (18 Dec: the
Monitoring row on Home with the open alert count).

Before #259, prod was backend `813627e1` (#257).

## Switches (`scripts/deploy/gcp/prod.env`)

| Switch | At `423928aa` | At `814e92b9` |
|---|---|---|
| `LISTING_HEALTH_ENABLED` | `true` | `true` |
| `CATALOG_IMPORT_ENABLED` | `false` | `true` (since #263) |
| `MONITORING_ENABLED` | `false` | `true` (since #263) |
| `LISTING_HEALTH_ADOPT_ENABLED` | `false` | `true` (since #263) |
| `KEYWORDS_ENABLED` | `false` | `false`: engine v0.11.0 sends no keyword part. Turned on for every brand on 25 Dec, with engine v0.16.0 (`docs/runbooks/V2-RELEASE.md` S4) |
| `LISTING_HEALTH_FIXES_ENABLED` | not there yet | `true` (since #264) |
| `LISTING_HEALTH_PRUNE_ENABLED` | `false` | `true` (since #265; 400-day windows, nothing due before 2028) |
| `V2_PILOT_TENANT_IDS` | blank | blank (set only in #262 for the Staff pilot) |
| `MONITORING_ROLLBACK_SHA`, `ADOPT_ROLLBACK_SHA` | blank | `b7a3a777` (since #263; `25916557` in #262) |
| `PIPELINE_REF` | `66db10cb` (v0.10.0) | `d63f8388` (v0.11.0, since #264) |

Later flips and their steps are in `docs/runbooks/V2-RELEASE.md` (S4, S5) and the switch rows of
`docs/canon/ENV.md`.

## Rollback

The schema stays at 0047 or above; 0047 is never downgraded in prod. Pick the smallest step:

1. **Switch off.** Set the switch to `false` in `prod.env` and redeploy the current backend
   (`docs/runbooks/V2-RELEASE.md` S6). Each Week 2 switch can go off alone.
2. **Engine only.** Back to v0.10.0 = `66db10cb0402e9f1d6ce154a15510596e7af8d77`, only together
   with `LISTING_HEALTH_FIXES_ENABLED=false`.
3. **Code.** Not below `b7a3a777` (the recorded `MONITORING_ROLLBACK_SHA` and
   `ADOPT_ROLLBACK_SHA`) while monitoring is on or adopted listings exist. The preflight for #259
   found a code rollback to `813627e1` safe only while every Week 2 switch is `false`.

## Proof

Before the release (local, on the tested heads):

- W2 e2e-fresh on `565cd04a`: green, 2 passes, EXIT=0.
- Final chain on the rebased W2 head `2c9adc38`: web tests green (2151), DB batch green, tenant
  isolation green, e2e-fresh green on 2 passes.
- Expand-only proof: prod code `655a516f` on 0047, 9,432 passed, 62 failed, all expected (ORM
  drift, 0047 tests that need the new code, head pins); 0 real.
- Preflight for #259: no leaks (gitleaks), no new job kinds, 0047 expand only.
- CI on #259: 4955 passed, 1 flake in a test Week 2 does not touch; that job was rerun.

In prod:

- #259: migrate ok to head 0047, smoke OK. Staff check (read only): Home, Listing reports and
  Products load, every API call returns 200, no Week 2 nav shows with the switches off. Watch: no
  5xx, no errors.
- #260: smoke OK, watch with no 5xx or errors, worker periodic tasks running.
- #263: smoke OK, watch clean.
- #264: smoke OK, no 5xx or errors in the 20 min watch. A Staff scan ran (job ok in 4 s). A Staff
  Fix with Kuinn ran end to end and was rejected by the marketplace check on a barcode gap the fix
  never touches; #265 fixed that check.
- #265: smoke OK, watch clean. A Staff re-test then passed the marketplace check with the barcode
  noted as pre-existing; the fix failed the re-score and was dropped (fail closed).

Not proven in prod: sign-out-all (it would end the owner's other sessions; the e2e proves it).

## Known gaps

- Keywords were off in these releases, because engine v0.11.0 sends no keyword data. Closed later: they
  went on for every brand on 25 Dec, with engine v0.16.0 (`docs/runbooks/V2-RELEASE.md` S4).
- A fix whose re-score fails repeats round 1 in round 2 (engine item for the AI team).
- W2 sign-offs still open: DEC-28 a-d and the Week 2 flow review (Ashish).
