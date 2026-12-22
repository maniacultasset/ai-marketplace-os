# V2 Week 3 release record (prod, 18 Dec 2026)

What runs in prod for V2 Week 3, how it was switched on, how to roll it back, and the proof behind
it. Tech-lead doc task: W4-D02. Times are UTC. Facts come from the merged PRs, `prod.env` at each
release sha, and the project's delivery ledger (18 Dec entries). No tenant, listing, job or fix id
is recorded here. What the ledger does not hold (deploy times, API and worker revisions, image
digests) is left out, not guessed.

## What it carries

- Migrations `0048_v2_category_registry` and `0050_v2_competitor_snapshots` (expand only), then
  `0052_v2_fix_not_applied` with #268 (expand only).
- The AI spend view (`GET /analytics/ai-spend`), from stored run costs only.
- "My category isn't here" (`POST /catalog/category-requests`). The words are kept for staff only.
- Category availability and support levels on the picker, and the staged marketplaces.
- The competitor data model, switched off. Its routes came in Week 4 (`docs/v2/RELEASE-W4.md`).

## Release history

| Merged | Backend | PR | What it did |
|---|---|---|---|
| 18 Dec 10:59 | `8e3ff9ce` | #266 | Switching brand needs a live session. Released on its own, before Week 3 |
| 18 Dec 12:07 | `e2fd5147` | #267 | Week 3 code, 0048 and 0050. One noreply commit, tree equal to the Week 3 branch head (`a0a49306`). Category requests and the AI spend view `true` for every brand |
| 18 Dec 14:43 | `a2fe6a60` | #268 | Migration 0052. A rejected fix puts the listing back to the state it had before the fix |
| 18 Dec 17:18 | `d3b49394` | #269 | The staff repair `listings restore-fix-state` walks back through chained failed fixes (up to 5) |

Web: #119 merged as `7db3be9` (18 Dec, after #267 merged, Vercel OK).

Before #266, prod was backend `814e92b9` (#265, `docs/v2/RELEASE-W2.md`).

## Switches (`scripts/deploy/gcp/prod.env`)

| Switch | At `e2fd5147` and at `d3b49394` |
|---|---|
| `CATEGORY_REQUESTS_ENABLED` | `true` (since #267, every brand, no pilot; V2-DECISIONS 45) |
| `AI_SPEND_VIEW_ENABLED` | `true` (since #267, every brand, no pilot; V2-DECISIONS 45) |
| `NEW_CATEGORIES_ENABLED` | `false`: the category data (Q8) is not in |
| `COMPETITORS_ENABLED` | `false`: waits on the owner's policy OK (Q4) |
| Every Week 2 switch | As in `docs/v2/RELEASE-W2.md` at `814e92b9`, unchanged |
| `V2_PILOT_TENANT_IDS` | blank |
| `PIPELINE_REF` | `d63f8388` (v0.11.0), unchanged |

## Rollback

The schema stays at 0052 or above; 0048, 0050 and 0052 are never downgraded in prod. Pick the
smallest step:

1. **Switch off.** Set `CATEGORY_REQUESTS_ENABLED` or `AI_SPEND_VIEW_ENABLED` to `false` in
   `prod.env` and redeploy the current backend (`docs/runbooks/V2-RELEASE.md` S6). Each can go off
   alone. Stored requests stay.
2. **Code.** Read S6, S10 and S11 of the runbook first. The Week 2 floors
   (`MONITORING_ROLLBACK_SHA`, `ADOPT_ROLLBACK_SHA`) still hold. Below `a2fe6a60` a rejected fix
   moves its listing to `failed/generation_failed` again.

## Proof

Before the release, local, on `e6e4d785`. The released head came after it: it adds #265, #266 and
the switch values, and was tested by CI (all 11 checks of #267 passed).

- DB batch: 31,498 passed, 1 failed. The failure is a timing test that passes alone. This is the
  second run: the first lost its database when Docker restarted.
- Tenant isolation: 1,097 passed.
- e2e-fresh: green on 2 passes. Pilot e2e with the Week 3 switches on: green, on its second run
  (the first missed the fixes switch in the pilot settings).
- Expand-only proof (S9): prod code `96a5529e` (#264, before #265 and #266) on 0048 and 0050,
  9,754 passed, 53 failed, 6 setup errors. The 53 are expected (head pins, up-down-up tests, fixed
  lists the old code does not know). The 6 were database connection timeouts; those 3 files rerun
  alone gave 75 passed. 0 real.

In prod:

- #267: watch clean.
- Staff test brand, in the browser, with nothing approved or published: the Monitoring row on Home,
  the monitoring page and Review in bulk load. The AI spend page shows the cost of the brand's own
  scans and fixes. The picker shows the staged marketplaces, and a category request was sent.
- That pass found the bug #268 fixes: a rejected fix left its listing in `failed`. Only the Staff
  test brand had met it.
- After #269, the repair ran on the Staff test brand: a dry run found 1 listing, then `--apply`
  restored it. The Products page then showed no error.

Not recorded:

- A proof run of 0052 against the older prod code before #268. The Week 4 proof ran the
  `d3b49394` code, which already has 0052.
- The prod product-type query and a fresh Pricing v0 check (`docs/runbooks/V2-RELEASE.md`, S11).

## Known gaps

- New categories stay off until the owner's category data is in (Q8).
- Competitors stay off until the owner's policy OK (Q4).
- The Week 3 gate has no recorded result (`docs/v2/TAG-HANDOVER.md`).
