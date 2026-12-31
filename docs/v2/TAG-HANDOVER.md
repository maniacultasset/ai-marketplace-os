# V2: tag handover list (W4-T01)

Which tags V2 still needs, the commit each one would point at, and who makes it. Checked on
24 Dec 2026: this repo's tags with `git ls-remote --tags origin` (`schemas-v1.0.0` to
`schemas-v1.2.0`; `schemas-v3.0.0` was added on 27 Dec) and the pipeline shas from `scripts/deploy/gcp/prod.env`. The first four
pipeline tags were read on their remote on 22 Dec, v0.13.0 on 23 Dec and v0.14.0 on 24 Dec, and point at
those shas. Since 26 Dec 18:38 UTC prod runs backend `fe9a1109` (#304) and engine v0.16.1 (`e00c871e`, no tag
yet). This list creates no tag: it only says what to tag.

Rules:

- In this repo, `v*` and `schemas-v*` tags are made only by the tech lead (the rule of
  `docs/EXECUTION-PLAN.md` section 4.2). A `schemas-v*` tag also starts the publish workflow, and
  the release gate is in `scripts/ci/publish_schemas.sh`. The pipeline tags live in the
  mkos-pipeline repo, under its own rules.
- The pipeline is tagged by Yash, the contract and the week gates by Ashish (tech-lead plan, "Yash
  tags the pipeline and bumps PIPELINE_REF ...; Ashish tags v2-w1-mN"). "Ashish" in the
  tables below is the plan's word. The signer is to be named by the owner.
- A sha marked "candidate" is read from git or from a release record. The person who tags it
  checks it and may pick another commit. No gate here is recorded green.

A meta test (`apps/api/tests/meta/test_tag_handover.py`) keeps the pipeline shas equal to
`prod.env` and the schema shas equal to the local tags.

## 1. Pipeline tags (mkos-pipeline repo)

| Tag | Sha | State | Who | Waits on |
|---|---|---|---|---|
| `v0.8.4` | `3ed2bf6a6226b62d6e544f6abfadfd8d1657643e` | On the remote | done | none |
| `v0.9.0` | `79fc22e77a069c2d4647a2b1ed84e20e65ffe0e7` | Tagged 22 Dec with the owner's OK (Q36). Prod ran it 9-11 Dec | done | none |
| `v0.10.0` | `66db10cb0402e9f1d6ce154a15510596e7af8d77` | Tagged 22 Dec with the owner's OK (Q36). An engine rollback pin, only with `LISTING_HEALTH_FIXES_ENABLED=false`, `CREATION_GATE_MODE=off` and `KEYWORDS_ENABLED=false` | done | none |
| `v0.11.0` | `d63f8388ad7b27b01e8c23e794ce112c85176a8d` | Tagged with mkos-pipeline #30 (`prod.env` comment). The engine rollback pin, only with `CREATION_GATE_MODE=off` and `KEYWORDS_ENABLED=false` | done | none |
| `v0.13.0` | `772c1773b9f93f059c7099d6ed7a91d4a94f2205` | Tagged 23 Dec with mkos-pipeline #36 (the merge commit; `prod.env` comment). The engine rollback pin, with no other switch | done | none |
| `v0.14.0` | `862243880696dc6e9df07f3c0ed5961235b5cb0f` | Tagged 24 Dec with mkos-pipeline #38 (the merge commit; `prod.env` comment). The engine rollback pin, with no other switch | done | none |
| `v0.14.1` | `91d5199fb77382fb4668c433a1dcfbd6f30f0e30` | Not tagged. The merge commit of mkos-pipeline #43. The engine rollback pin, with no other switch | Yash | his word |
| `v0.15.0` | `0d1143150613898b5e02dd1764bc79bd8b9be6f3` | Not tagged. The merge commit of mkos-pipeline #44. The engine before the prod one: roll back by image, not by this pin alone | Yash | his word |
| `v0.16.0` | `13914de710337bfe8daeb441ed4483be2da34d76` | Not tagged. The merge commit of mkos-pipeline #45. The engine before the pinned one: roll back by image, not by this pin alone | Yash | his word |
| `v0.16.1` | `e00c871e57618cb1b71fe10d7ef9aab5c3851ea9` | Not tagged. The release commit of mkos-pipeline #48, on its `main` through the merge commit. The engine rollback pin, with no other switch | Yash | his word |
| `v0.16.2` | `ff21bc2bfa8a91c2a64bc063cd8dbdf20addb213` | Not tagged. The release commit of mkos-pipeline #54, on its `main` once #54 is merged with a merge commit. `PIPELINE_REF` in `prod.env` | Yash | his word |

Check after a push: `git ls-remote --tags <pipeline remote>` lists every tag at these shas.

## 2. Contract tags (this repo, `packages/schemas`)

| Tag | Sha | State | Who |
|---|---|---|---|
| `schemas-v1.0.0` | `67185f8ca8a3d5cac969c8e3bb5c10ac5fdb6e77` (#35) | Tagged | done |
| `schemas-v1.1.0` | `a93a61d7d065919105ee0fd2c92465af29fbd193` (#60) | Tagged | done |
| `schemas-v1.2.0` | `a3b134cb8c3d073bebd9ccf766de174dd10c6906` (#61) | Tagged | done |
| `schemas-v2.0.0` | candidate `d91b5c4777fe141846a9b9e53871168faca053f4` (#72) | Not tagged. The CHANGELOG still reads "2.0.0 (unreleased)" | Ashish |
| `schemas-v2.1.0` | candidate `b50de7a0e916280715a409b7d2db6da787b15660` (#219) | Not tagged. The CHANGELOG still reads "2.1.0 (unreleased)" | Ashish |
| `schemas-v3.0.0` | `d006fb36efc4d21c57d60cbf53add6f841a80a15` (#305) | Tagged 27 Dec. Final, approved by the owner the same day. The push published `@maniacultasset/schemas` 3.0.0 (publish run 52069065971) | done |

How the candidates were found: 2.1.0 opened in #73, so the 2.0.0 candidate is the last `main`
commit before #73 (#72, whose newest heading is 2.0.0). 3.0.0 opened in #232, so the 2.1.0
candidate is the last `main` commit before #232 (#219, whose newest heading is 2.1.0). Ashish
picks.

Things Ashish needs to know first:

- **2.0.0 and 2.1.0 were never tagged.** The CHANGELOG said that 3.0.0 was opened after the
  `schemas-v2.1.0` tag. It was reworded on 27 Dec 2026, so neither tag is needed.
- **A tag at either candidate publishes nothing.** The push starts `publish-schemas.yml` at the
  tagged commit, and `publish_schemas.sh` refuses a heading that still reads "(unreleased)". Both
  candidates have one. A later commit cannot close it for them, because `main` is past them and the
  tag, the package and the heading must agree. So a 2.0.0 or 2.1.0 tag only marks the baseline, with
  a failed publish run beside it. Rewording the CHANGELOG avoids that.
- **3.0.0 is final since 27 Dec 2026.** The owner approved it and MKT-10 is decided (no new member). It is not a
  check by a second developer. The fee rules (Q47) are not approved yet: the profit shapes stay as they are, switched
  off, and a change of them is a later version.
- Every version pin (`pyproject.toml`, `ts/package.json`, `SCHEMA_VERSION`, each fixture's
  `schema_version`) read 3.0.0 at the tag. 3.1.0 is open since then and has no tag yet.

## 3. Week gate tags (this repo)

The tech-lead plan names `v2-w1-m1` to `v2-w1-m4` and `v2-w1`. It names no tag for Weeks 2-4.
None of these exist. No gate is recorded green, so each sha is only the release commit that
first holds the gate's work: it is history, not a tag target. A gate tag goes on the commit where
the gate's last open point was closed, never on one of these as if the gate had been green then.
Section corrected on 24 Dec 2026.

| Tag | Release sha (history) | Why this commit | What is not recorded | Who |
|---|---|---|---|---|
| `v2-w1-m1` | `b7210f40` (#238) | Check registry, launch matrix and capability matrix land on `main` | SEC-01 was signed off on 22 Dec. The judge design note is in the engine since v0.13.0 (`docs/v2/JUDGE-DESIGN.md` there); its review is open. The contract: one developer's dated check is in `packages/schemas/CHANGELOG.md` ("Contract check, 24 Dec 2026"), not a sign-off by a second person. Whether that is enough is the owner's word, still open | Ashish |
| `v2-w1-m2` | `7719aed8` (#239) | Engine v0.9.0 pinned, the migrate job loads the check registry | The M2 gate (a live listing to a HealthReport) | Ashish |
| `v2-w1-m3` | none | G-keywords reads 121 of 137 (88%, the bar is 85%) with engine v0.14.0, and 122 of 137 (89%) with v0.13.0. A model made the labels and a model read them again. No person has. `KEYWORDS_ENABLED` is `true` for every brand in `prod.env` since 25 Dec, with engine v0.16.0 | The label review by a person, and the gate on the live screen | Ashish |
| `v2-w1-m4` | none | The 100-listing load run (M4-01) is recorded with the stub model, with a thin margin (`docs/v2/BULK-CAPACITY.md`). With the real model: 200 of 200 products were drafted in each of four runs, and in three of them a 100-listing scan ran beside the drafting, which kept 0.98, 0.962 and 0.962 of its normal speed (the floor is 0.75), 24 Dec, joint run 51565889333. Scoring a draft adds 39% to its AI cost on 40 products, against a limit of 30% (joint run 51565860694) | The gate | Ashish |
| `v2-w1` | `51772704` (#249) | The Week 1 release head (`docs/v2/RELEASE-W1.md`) | m1 to m4 green | Ashish |
| Week 2 | `423928aa` (#259) | The Week 2 release | No tag name in the plan; the gate | Ashish |
| Week 3 | `e2fd5147` (#267) | The Week 3 release | No tag name in the plan; the gate | Ashish |
| Week 4 | `48231a0f` (#270) | The Week 4 release | No tag name in the plan; the gate | Ashish |
