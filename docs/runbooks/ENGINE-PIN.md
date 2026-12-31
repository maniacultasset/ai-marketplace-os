# Pinning a new health engine with its category packs

The steps for the engine 0.13.0 pin (0.12.0 was never released alone), used again for 0.14.0, 0.15.0, 0.16.0, 0.16.1 and 0.16.2, and for any later engine that brings new packs. The general
release rules stay in `V2-RELEASE.md` (S3 the pin, S7 the owner's OK, S10 H06 the contract rule).
Only a person runs a prod command.

## What ships in one deploy

All of this goes live in one image. Each part makes stored scans out of date, so a split release
makes sellers scan again twice. The change is not merged to `main` ahead of the pin PR: any deploy of
`main` would release it alone.

| Part | Scans whose input digest moves |
|---|---|
| Vendored category packs | Every scan of a category with a released pack: drafts, live snapshots, imported ones |
| Brand name on drafts | Nearly every Kuinn draft scan and fix re-score. A product with no brand of its own lists under the brand profile's name or the tenant's |
| Variant colour and size as seller facts | Every scan of a Kuinn listing whose product is a variant, or a style with available variants. A colour the seller gave on the style itself is kept, so the colour list is not added there. Imported scans do not move |
| The live main listing of a product with variants reads those variants for its colour and size | Only a scan of the main listing's own marketplace row, and only when it was called missing a colour or size every variant holds. A variant's own row, a single product and an imported row do not move. **It must go in the same image as the 0.15.0 pin** (below) |
| A product's own name (`product_name`) and what its variants differ in (`varies_by`) | Every draft with a named product, and the live main listing of a product with variants. Engines before 0.15.0 ignore both fields but the digest still moves, so **it goes in the same image as the 0.15.0 pin** too |
| A detail Kuinn wrote from the seller's facts is sent as the seller's own (#300) | A Kuinn listing, draft or live, that shows its manufacturer, package, weight or style number, or whose style Kuinn wrote; and a live one that shows a detail in the marketplace's words ("V-Neck" for "V Neck"). An imported Amazon row moves only when it shows an age range or a target gender. **It goes in the same image as the 0.16.1 pin** (below) |
| The pin (`PIPELINE_REF`) | None by itself. The new `ENGINE_VERSION` alone makes every older scan out of date for a fix |

**The two rows marked 0.15.0 must go with that pin.** The 0.14.0 and 0.14.1 releases do not have them.
`ENGINE_VERSION` moves to `health-0.15.0` in that release, so every older scan is out of date for a fix
anyway, and one new paid scan covers all of it. They are merged to main just
before the pin PR, because the engine pins the contract by a commit on main. That alone releases nothing,
but an image built from main without that pin costs one more paid scan for each listing they move that is
scanned again: Fix on the old scan answers "Scan again first". Tell the founder before releasing them
without it.

**The row marked 0.16.1 goes with that pin**, in one pull request. Engine v0.16.1 judges as v0.16.0 does, so
the scores move because of that row and not because of the engine. The new version string keeps the old and
the new scores from being compared. That is also why the pin does not go back alone (Rollback).

The main listing row takes away one false finding, no more. The live scan still checks a main listing against Amazon's
definition for items on sale, not the one for a main listing, so A01 and C05 can still fail there on
something a main listing never sends, such as a price.

The automatic text fix's re-check against the seller's facts is not a scan input. It may be released
on its own.

The first five move digests on any engine. The brand name also changes what engine v0.11.0 judges: its
list judge reads `brand`. It reads neither the facts nor the pack version.

## Before the pin PR

1. **The engine's version string moved.** In a checkout of the engine, with `<sha>` the full commit to
   pin:

   ```bash
   git show <sha>:src/mkos_pipeline/health/config.py | grep '^ENGINE_VERSION'
   ```

   It must differ from the pinned engine's (`health-0.13.0` for v0.13.0). It decides which scores
   compare. With the old string, old and new scores are compared, and a score that fell only because
   the checks changed raises "score drop" alerts across brands. No test in this repo can see it. Stop the pin until it moves
   (`docs/v2/RELEASE-W1.md` records one release that kept a wrong string).
2. **The packs are final.** The lock is add-only: after the merge a released version is never edited
   or removed, only followed by a new version. `effective_from` is at or before the release day, so
   the packs start with the engine.
3. **Published fixes that wait for proof.** Count them (read-only, a person):

   ```sql
   SELECT count(*) FROM optimization_versions WHERE state = 'published';
   ```

   `scripts/deploy/gcp/deploy.sh prod ops v2-reads` prints it as "published fixes waiting for proof".

   Their proof scan runs on the new engine and is held against the gates of a scan by the old one. A
   gate that only the new engine has ends such a fix as "not proven live" with one Inbox warning. If
   the count is not small, wait for them to settle.
4. **Who settles a wrong fact.** While the engine gives a `wrong_fact` issue effort 2, as v0.13.0 does
   for T06 with S07, Fix with Kuinn asks the seller and rewrites nothing
   (`listing_health/fix_routes.py`). That is a stopgap for v0.13.0. An engine that gives T06 with S07
   effort 1 (0.14.0 as built on 24 Dec does) has the issue rewritten, and paid for, again. Before
   that pin, run one fix of only that issue on the new engine and see it pass all four checks: on
   v0.13.0 its three rounds failed (prod, 24 Dec). If it cannot pass, do not pin until the rule is
   agreed. For v0.14.0 this was run on 24 Dec through the backend: claims in the title, a bullet and
   the description, with nothing else to fix, passed 2 of 2; one claim in the title or in one bullet
   of a product with three facts did not pass (0 of 6), and with four more facts it did (3 of 3).

## Order

1. **Backend contract.** The contract the engine needs is live in prod first (H06). `facts` and
   `brand_profile` are live since `baa8cfab`; the brand name, colour and size use fields that exist.
   A new field in the engine's report needs its own earlier backend release.
2. **Packs.** On the pin branch, from the repo root, with `<engine>` a checkout that has `<sha>`:

   ```bash
   .venv/bin/python scripts/ci/vendor_category_packs.py --engine <engine> --ref <sha>
   .venv/bin/python scripts/ci/vendor_category_packs.py --engine <engine> --ref <sha> --check
   ```

   The first writes `apps/api/app/core/data/category_packs/<category>.v<n>.json` and
   `category_packs.lock.json`. It reads the commit, never the working files, and refuses a released
   version that changed or is gone. The second must exit 0. If `<sha>` changes before the merge, run
   both again. For an unmerged pack that changed, first restore the folder from `main`.
3. **Pin.** In the same PR set `PIPELINE_REF=<sha>` in `scripts/deploy/gcp/prod.env` with its comment
   (S3), and update the tests that state today's facts (found by vendoring the packs of 23 Dec and
   running the health, category and pack unit tests; the database tests were not part of that run):
   - `tests/unit/test_category_pack_lock.py`: the shipped folder releases nothing. Keep its
     `load_index(cpi.PACKS_DIR)`: it is the test that fails when a shipped file and the lock differ,
     and in prod that mismatch stops every scan;
   - `tests/unit/test_health_pack_version.py`: zero shipped packs give none;
   - `tests/unit/test_registry_meta.py`: the released set is empty (two tests);
   - `tests/unit/test_health_scan_inputs.py` and `test_health_draft_scan_inputs.py`:
     `test_w3c14_a_released_pack_of_the_category_is_recorded` starts from no pack;
   - `tests/meta/test_gcp_deploy.py`: the pinned sha, in three places;
   - `scripts/e2e/categories.sh`: the reason of the `pack_version_recorded` skip;
   - `docs/v2/LAUNCH-MATRIX.md`: "no pack is released yet". The matrix rows may stay `draft`. A released
     pack alone changes no category's availability.
4. **Release and watch** 1 h (S5 step 9, the queries of S10), and once more after the first daily
   monitor pass:

   ```text
   Scans that worked:     <WORKER> AND jsonPayload.message="health_scan.stored"
   Scans that broke:      <WORKER> AND jsonPayload.message=("health_scan.seam_failed" OR "health_scan.untrusted")
   Fixes on old scans:    <API> AND jsonPayload.message="health_fix.stale_request"
   Queued fixes stopped:  <WORKER> AND jsonPayload.message="health_fix.stale_scan"
   Score-drop rows:       <WORKER> AND jsonPayload.message="monitor.score_drop"
   ```

   Then on the Staff test brand: scan one draft with variants and one live listing, check that T02
   has a score (it is `no_data` when no pack version reaches the engine), and run one fix.

## What sellers see when the engine version moves

- Old scores and reports stay on the screen. Nothing is scanned again on its own: the monitor scans
  only a listing whose live content changed.
- **Fix** on an older scan answers "Scan again first" (409 `STALE_VERSION`) and spends nothing. After
  one new scan it works. A fix that was queued during the deploy stops with "Something changed since
  this health check. Scan it again, then fix."
- The new scan can score higher or lower with the same content. No "+8" or "-8" is shown beside it,
  because the two scores do not compare (`score_change` is null once).
- A new scan is paid for: no report of the older engine is reused.

## Score-drop alerts

`app/services/monitoring/score_drop.py` compares a monitor scan only with an earlier scan on the same
rubric: equal `checks_version`, `engine_version` and `category_pack_version`. So neither a pin nor a
pack that takes effect later can raise an alert. The first scan on the new rubric is a baseline only.

- For one content change after the pin, a real drop on a listing raises nothing.
- An alert that was open at the pin closes on the next scan of a fresh live read, since its old baseline
  no longer compares.
- The rubric does not hold what the backend sends. A later change to the seller facts, without a new
  engine or checks version, can move scores that do compare. Ship such a change with a pin.

## Rollback

- **Everything the v0.14.0 release brought, fastest:** release the image before it (backend
  `ac2709d1`). The same release also lets a listing whose colour or size sits on its variants be
  approved and sent; moving `PIPELINE_REF` alone leaves that on.
- **From v0.16.2:** move `PIPELINE_REF` back to v0.16.1 (`e00c871e`), alone, or release the image before the pin (backend
  `75588349`). Nothing else shipped with that pin and no switch moves. Both engines judge the same way. Sellers scan again
  once more before a fix.
- **From v0.16.1:** release the image before it (backend `b4503535`, engine v0.16.0). Do not move
  `PIPELINE_REF` alone: #300 would stay, so scans from before and after it would both read `health-0.16.0`
  although the engine was sent other details. Their scores would be compared, and a score-drop alert could
  open or stay away for the wrong reason. No migration, and no switch moves: `KEYWORDS_ENABLED` may stay
  `true` (H09 in `V2-RELEASE.md`). If only the keywords are wrong, `KEYWORDS_ENABLED=false` alone is the
  rollback and the image stays.

  What that rollback does to stored scans:
  - None is deleted or changed. The reports and scores of v0.16.1 stay on the screen.
  - A scan by v0.16.1 no longer serves a fix: Fix answers "Scan again first" and spends nothing, and a queued
    fix stops. One new paid scan of that listing makes Fix work again. Nothing is scanned again on its own.
  - A scan by v0.16.0 from before the release counts again, as long as nothing it read has changed.
  - Scores of the two versions are not compared, so the rollback itself opens no score-drop alert.
  - New scans show the false findings again that #300 takes away ("your product details do not say so"
    about a detail Kuinn wrote itself), and a fix may again put a detail in a title that nobody gave.
- **From v0.16.0:** release the image before it (backend `0e483df3`). Do not move `PIPELINE_REF` alone: the
  backend of that release asks for a fix of the hidden search terms, v0.15.0 is not shown them, and the
  two were never tested together. Once keyword sets are stored, `KEYWORDS_ENABLED=false` goes in the same
  change (H09 in `V2-RELEASE.md`). Sellers scan again once more.
- **Engine only, from v0.15.0:** move `PIPELINE_REF` back to v0.14.1. Nothing else moves: it ignores the two new fields of a
  health request. Sellers scan again once more.
- **Do not go below v0.14.1.** The steps under it are kept for the record.
- **Engine only, from v0.14.1:** move `PIPELINE_REF` back to v0.14.0. Nothing else moves. Sellers scan again once more.
- **Engine only, from v0.14.0:** move `PIPELINE_REF` back to v0.13.0. Leave the packs, the lock and the
  switches. Sellers scan again once more. Undo of a fix made on v0.14.0 for a product with colour or
  size variants is refused while v0.13.0 is pinned (it cannot score A07 there); the seller can still
  edit the text.
- **Engine only, from v0.13.0:** move `PIPELINE_REF` back to v0.11.0 and set `CREATION_GATE_MODE=off`
  and `KEYWORDS_ENABLED=false` in the same change (S6 step 2). Leave the packs and the lock. v0.11.0
  does not read a pack and sends no keyword part. Sellers scan again once more.
- **Code:** an image from before the v0.13.0 pin (#287) carries its own engine and no packs, so
  `KEYWORDS_ENABLED=false` goes with it too. Stored scans keep their pack version.
- Never delete a vendored pack to roll back: `make contracts` refuses it.
