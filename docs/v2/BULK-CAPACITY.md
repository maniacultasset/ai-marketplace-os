# Bulk drafting capacity (Week 1 v1.1, DOC 2.9, M3-05)

This page records the 200-row load run and the worker-capacity decision. It also records the two
reliability checks from M3-05: resume after a worker kill, and a forced row failure. The load run
and the worker-kill run were done on 9 Dec 2026, and the forced row failure on 10 Dec (below).
The runs with the real model were done on 24 and 25 Dec (see "Runs with the real model"). They set the
worker-capacity decision: the stub gives no basis for it.

## What is measured

- **Run.** One 200-row XLSX import (the `scripts/load/smoke.py` rows) with the stub pipeline.
  Then one `POST /imports/{import_id}/draft` for `amazon`, which runs with the tab closed: the
  harness only polls.
- **Stack.** `make load-bulk-draft` builds a fresh `acceptance` stack and removes it at the end.
  The 9 Dec run used a local compose stack with host processes instead, so its database could be
  queried after the run (see Results). Both run the same API, worker and limits.
- **Per-row state.** Each item has a `batch_items` row with state `queued`, `drafting`,
  `drafted`, `failed` or `skipped`. `GET /batches/{batch_id}` returns `items` with the rows by
  state, the outcome, the AI cost of every try and the cost per drafted row.
- **Thresholds (AC14, unchanged).**
  - 200/200 rows imported, and 200/200 drafts succeeded.
  - 0 dead letters, 0 5xx and 0 429.
  - bharat's generation starts within 60 s.
  - At most 100 requests a minute per tenant.

## How to run

```sh
make load-bulk-draft            # scripts/load/bulk_draft.sh: a fresh stack, then the run
# the JSON report: .e2e/load-bulk-draft.json (schema load-bulk-draft/2)
```

`scripts/load/bulk_draft.sh --rows 40 --creation-gate score` is a shorter run with the creation
gate on; every drafted row must then have its creation scan (`counts.creation_scans`).

The report fields this page uses:

- `counts.all_sent_s`: the driver is done, and every row is sent.
- `counts.all_drafted_s`: every generation has ended and no row is `running`.
- `counts.rows`: the per-row summary.
- `counts.rows_drafted_per_min`: drafted rows per minute.
- `counts.failed_rows_by_code`: the failed rows, counted by error code.
- `phases.*.p50_ms` and `phases.*.p95_ms`: API latency per phase.

Per-generation queue wait and run time come from `job_runs` after the run. Read them on the
stack's database, as the migrate role. `queued_at` restarts when the per-tenant cap lets a
waiting job in, so the first query leaves out the time a job spent `waiting`. For the full wait,
measure from `batches.created_at` instead.

```sql
-- queue wait and run time per generation of the batch (seconds)
SELECT percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY extract(epoch FROM started_at - queued_at)) AS wait_s,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at)) AS run_s
FROM job_runs WHERE batch_id = :batch_id AND kind = 'listing_generate';

-- no row was drafted twice: one successful generation per listing
SELECT count(*) AS succeeded, count(DISTINCT listing_id) AS listings
FROM job_runs WHERE batch_id = :batch_id AND kind = 'listing_generate' AND status = 'succeeded';

-- tries per row, and the batch's cost from its rows
SELECT attempts, state, count(*), sum(cost_usd) FROM batch_items
WHERE batch_id = :batch_id GROUP BY attempts, state ORDER BY attempts, state;
```

## Results

The run on 9 Dec 2026 used commit `af70d4ca` (`chore/v2-w1-train`). It did not use the fresh stack
of `make load-bulk-draft`, because that stack is removed at the end and leaves nothing to query.
Instead it ran on the worktree's own compose stack (Postgres and MinIO, database
`marketplace_os`), with `make bootstrap-db`, `alembic upgrade head`, `dictionary sync`,
`platform load` and `seed --profile demo`. On that stack it started the same host processes as
profile `acceptance`: the fake marketplace, the API, and one worker with `LISTING_HEALTH_ENABLED=on`
and the committed limits. Then it ran `scripts/load/bulk_draft.py --base-url` directly. The stub
pipeline was in use, with the hash embedder (no model key).

Worker settings: one worker process. The `default` queue has 4 slots, `publish` 2, `scan` 1 and
`periodic` 2 (`app/workers/settings.py`). `GENERATION_LIVE_JOBS_PER_TENANT` is 10.
`listing_generate` has a 300 s timeout and 1 attempt, so its lease is 360 s with the 60 s grace.

| Measure | Value |
|---|---|
| Date, commit, stack | 9 Dec 2026, `af70d4ca`, local compose stack `mkos-w1-train` (see above), stub pipeline |
| Rows imported / failed | 200 / 0 (import 6.4 s) |
| Time to all sent (`all_sent_s`) | 3.2 s (driver `succeeded`, sent 200, not sent 0, skipped 0) |
| Time to all drafted (`all_drafted_s`) | 18.3 s (first queued to last finished in `job_runs`: 17.4 s) |
| Drafted rows per minute | 655.7 |
| Rows by state (queued / drafting / drafted / failed / skipped) | 0 / 0 / 200 / 0 / 0 |
| Outcome | `succeeded`, needs attention 0 |
| AI cost total / per drafted row (stub) | USD 0.000000 / USD 0.000000. There are 1,400 `agent_runs` rows, 7 per generation, all at zero cost. |
| Generation queue wait p50 / p95 (s) | 0.61 / 0.88 from `queued_at`. That counts only the time after a job leaves `waiting`: the per-tenant cap (B19, 10 live) restarts `queued_at` when it gives a waiting job its slot (`app/repositories/jobs.py:607`). From the batch's creation to the start, the wait was 9.5 / 16.5 s. |
| Generation run time p50 / p95 (s) | 0.18 / 0.21 |
| API p50 / p95 per phase (ms) | import 24.1 / 169.5; draft 11.1 / 116.9; bharat 10.9 / 32.5; login 55.4 / 162.6 |
| Dead letters, 5xx, 429 | 0, 0, 0 |
| bharat generation start (s) | 3.1 |
| Peak requests per minute (acme / bharat) | 14 / 5 |

Exactly once: 200 `listing_generate` jobs succeeded for 200 distinct listings, with 200 jobs in
all. Every `batch_items` row has `attempts` 1 and a listing, and every listing has one
`listing_versions` row. No job is left `queued` or `running`. Every generation ended with
`error_code` `VALIDATION_FAILED`, and every listing reads `blocked`. The reason is that the load
CSV (`scripts/load/smoke.py`) gives no `style`, which the kurta-set rules require
(`MISSING_ATTRIBUTE`). The draft is still made and the row counts as `drafted`, so this is about
the test data and is not a failed row.

## Resume after a worker kill

Pass condition: the run resumes from the first unfinished row, and no row is drafted twice.

1. Start the run as above with a 200-row import. Wait until the batch read shows some rows
   `drafting` and some `queued`.
2. Kill the worker mid-run, then start it again: `docker kill <worker>` when the worker is a
   compose service, or a `SIGKILL` of its process group when it is a host process (the 9 Dec
   run).
3. Wait for the batch outcome to leave `running`. Then run the "drafted twice" query:
   `succeeded` must equal `listings`. Every row must be `drafted`, or `failed` with a reason.

When the worker dies, the reaper handles each expired lease:

- **The driver** (`bulk_import`, 3 attempts) is requeued. It resumes from the first `queued`
  row.
- **A generation that was mid-run** (`listing_generate`, 1 attempt) is dead-lettered as
  `JOB_TIMEOUT`. That is a temporary failure, so the row goes back to `queued` with a backoff. The
  reaper's sweep then sends it again as a new job.

| Measure | Value |
|---|---|
| Rows drafting / queued at the kill | `batch_items`: 190 drafting, 0 queued, 10 drafted. `job_runs`: 4 running, 186 queued, 10 succeeded. The driver had already ended at 3.1 s, so its resume path was not exercised. |
| Time from restart to outcome | 517 s: restart 05:51:23Z, outcome 06:00:00Z (the harness's `all_drafted_s` was 544.3 s). The 186 queued jobs drained by 05:51:39 (16 s). The 4 that were mid-run waited for their 360 s lease (expiry 05:57:02), were dead-lettered by the reaper at 05:58:00, went back to `queued` with a 60 s backoff, and were sent again and drafted by 06:00:00. |
| `succeeded` = `listings` | yes: 200 = 200 (204 generation jobs: 200 succeeded, 4 `dead_letter` `JOB_TIMEOUT`). Every listing has one `listing_versions` row. |
| Rows retried after the kill (attempts > 1) | 4 (attempts 2, all `drafted`). The other 196 have attempts 1. Outcome `succeeded`, failed rows 0. |

The harness exits 1 on this run (`jobs: dead letters`, 4). That is expected: by design the kill
dead-letters the generations that were mid-run, and their rows recover. The thresholds were not
changed. In the same run, bharat started in 3.1 s, there were 0 5xx and 0 429, and the peak was
25 requests a minute for acme and 5 for bharat. The kill was a `SIGKILL` of the worker's process
group, because the worker is a host process and not a compose service. A watcher sent it once
rows were drafting and bharat's probe had started, and restarted the worker 20 s later.

## Forced row failure

Pass condition: a forced row failure ends the job `partial`, with that row's reason.

- **Covered in CI.** `apps/api/tests/integration/test_bulk_rows_driver.py` forces one failure of
  each kind:
  - A **temporary** failure (`MODEL_UNAVAILABLE`) retries with backoff as new jobs: 1 try and 3
    retries, through the reaper's sweep. It then fails with `retryable: true`.
  - A **permanent** failure (`GENERATION_FAILED`) fails at once.
  - In both cases the batch reads `partial`, and `GET /batches/{batch_id}/failed-items` lists the
    row with its reason and next step.
- **On the stack.** A product with no category is skipped (`no_category`), not failed, so a
  failed row needs a forced pipeline failure.

The 10 Dec run used a local stack (stub pipeline, hash embedder, no model key) and 200 T-shirt
rows. A local worker launcher, not repo code, added the same faults as the CI test: a
`listing_generate` for one marked row (row 137) raised `GENERATION_FAILED`, and the driver slept
before chunk 2 so the worker could be killed between chunks. The worker was killed inside chunk 2
and restarted 21 s later (killed 10:24:29Z, restarted 10:24:50Z). The driver's lease was then
set to expire at once, which only skips the 30-minute wait; the reaper requeued the driver, and
attempt 2 sent just the 100 rows still `queued`.

| Measure | Value |
|---|---|
| Date, stack | 10 Dec 2026, local stack, stub pipeline |
| Outcome | `partial`: 199 drafted, 1 failed, 0 queued, 0 drafting, 0 skipped. Batch end 105.9 s after the draft call. Of the 199 drafts, 166 read `validated` and 33 `blocked`; the 33 come from the test data (colour "Jet Black" not allowed for the template, fake image URLs), not from the run |
| Failed row reason / next step | "Kuinn could not write a listing from this product's data." / "Check the product's facts and photos, then retry it." (`GENERATION_FAILED`, `retryable` false, attempts 1, cost 0; the one row in `GET /batches/{batch_id}/failed-items`) |
| Driver | `partial` on attempt 2 of 3, `sent 200, not_sent 0, progress_pct 100`. This exercised the driver's resume path, which the 9 Dec kill did not |
| Exactly once | 199 generations succeeded for 199 distinct listings (200 jobs, 0 dead letters); every `batch_items` row at attempts 1; 199 `listing_versions` rows |
| Generation queue wait / run time p50, p95 (s) | 0.57, 1.33 / 0.17, 0.24 |

At the kill no generation was running, so the "generation killed mid-run" path was not exercised
on 10 Dec; the 9 Dec run covers it. Load rows note: kurta-set rows cannot carry `style` through
the importer (the kurta `style` comes from a `kurta_type` fact, which is not an import column), so
this run used T-shirt rows.

## With the creation gate (M4-03)

`CREATION_GATE_MODE=score` scores each draft inside its own generation, so the score holds that
draft's slot and spends the drafting caps. Before each score the gate asks whether every queued
draft still fits the brand and platform caps at USD 0.005, plus the USD 0.20 headroom; if not, the
draft is saved unscored. A run near a cap loses scores, never rows
(`test_a_bulk_run_is_scored_as_bulk_and_near_a_cap_drafts_every_row`).

Two 40-row runs on 23 Dec 2026, fresh local stack, stub pipeline and stub engine, on a machine with
other work running. The stub answers at once and costs nothing, so they prove the path and not
its speed.

| Mode | Drafted | All drafted | Creation scans | Dead letters, 5xx, 429 |
|---|---|---|---|---|
| `off` | 40 of 40 | 15.7 s | not read | 0, 0, 0 |
| `score` | 40 of 40 | 15.7 s | 40 | 0, 0, 0 |

On the prod model one score cost USD 0.00058 on average and 0.00087 at most, with a p95 of 4.5 s
(37 listings, 23 Dec 2026). For 200 rows that is about USD 0.12, at most 0.17, and at 4.5 s each
on 4 slots at most 4 minutes more. The seconds a real 200-row run gains, and whether 24 judge
calls at once meet a rate limit, are not measured yet.

## Worker-capacity decision

The decision is made after the numbers above are in. Inputs:

- The shared `default` queue has 4 slots, and each tenant may hold up to
  `GENERATION_LIVE_JOBS_PER_TENANT` live generations (B19).
- The USD 3 per brand per day cap stops a run at about 600 products.
- Bulk scans run on their own `scan` queue (item 7) and do not count here.

On the stub, 4 slots gave 655.7 rows/min with a 0.18 s run time. A model generation takes much
longer, so this number does not set the decision. The runs with the real model do.

### Runs with the real model

200 products each, on a throwaway CI stack with the production model and 4 `default` slots. The products
are ours, not a seller's.

| Run | Rows a minute | What it shows |
|---|---|---|
| 24 Dec, engine v0.14.0, three pairs | 30.2, 31.7, 31.7 alone; 29.6, 30.5, 30.5 beside a 100-listing scan | Drafting kept 0.98, 0.962 and 0.962 of its speed. The floor is 0.75 |
| 24 Dec, the same with every draft scored | 23.7 | 200 of 200 drafted, USD 0.000912 a row |
| 25 Dec, engine v0.16.0, worker killed with 61 of 200 drafted | 33.6 before the kill, 33.6 after the restart, 18.8 over the whole run | 200 of 200 drafted, none lost, none drafted twice. The 4 rows that were being written started again. USD 0.000967 a row |

| Option | Throughput (rows/min) | Cost | Decision |
|---|---|---|---|
| Keep 4 `default` slots | 24 to 34 with the real model, so 200 rows take about 6 to 9 minutes | none | **Kept.** No need for more has been measured, and the daily cap of USD 3 a brand stops a run at about 600 products |
| Raise to N slots (worker concurrency) | not measured | not measured | Not needed yet. Measure again when a real queue is slow |

A 100-scan selection during a 200-row draft (10 Dec, stub) did not slow drafting in that run:
scans ran on the `scan` queue, and generation wait and run time matched the forced-failure run
and the 9 Dec run. Neither is a clean baseline (no same-day 200-row run without scans), so this
is a stub reading only.

**22 Dec, three runs with a same-run baseline** (`make load-scan-vs-draft`, stub model, one laptop,
engine v0.11.0). The limit is a ratio of at least 0.75.

| Run | Drafting alone (rows/min) | Drafting during 100 scans | Ratio | Result |
|---|---|---|---|---|
| 1 | 489.8 | 358.2 | 0.731 | Failed |
| 2 | 655.7 | 495.9 | 0.756 | Passed |
| 3 | 655.7 | 493.8 | 0.753 | Passed |

The median is 0.753, a pass with almost no margin. In every run all 400 drafts and all 100 scans
succeeded, and the other brand's draft started in 3.1 s. The API, the worker, the database and the
stub share one machine here, so scans compete with drafts for its CPU. A run with the real model is
still to do.

**M4-01 load (`make load-scan-vs-draft`, 21 Dec 2026, `48231a0f`, stub).** The command runs
`load-bulk-draft` as the baseline, with the checks loaded. It then imports a second 200-row XLSX
and asks for one bulk scan of the 100 newest drafts. Right after that, it drafts the second
import while bharat starts a generation. The JSON report's `scan_vs_draft` block holds the
results. Drafting during the scan must meet the AC14 lines and reach at least 0.75 of the
baseline's rows per minute (one 3 s poll tick is about 17 % of an 18 s run). Every scan must
finish with none failed, and at least one scan must still be live when the second draft
starts. The result passed:

- **Scan.** 100 of 100 scans succeeded in 18.8 s by server time. All 100 were still live when
  the draft started, and the last one finished at 21.7 s.
- **Drafting.** The second draft took 24.3 s (493.8 rows/min). The baseline took 47.1 s
  (254.8 rows/min).
- **bharat's start.** 3.1 s during the scan, and 3.6 s in the baseline.
- **Errors.** 0 dead letters, 0 5xx and 0 429.

The baseline was the stack's first run, on a busy Mac, so the 1.94 ratio shows that the scan did
not slow drafting. It does not show that the scan made drafting faster. Scans have their own
`scan` slot (1, with the procrastinate lock `scan:<tenant>`), and the `default` queue has 4 slots
for generations, all in the same worker process and app pool.

## Constants in code (Week 1 item 5)

| Constant | Value | Where |
|---|---|---|
| `MAX_AUTO_RETRIES` | 3 (DOC:303 "up to 3 times": 1 try + 3 retries, each a new job) | `app/services/bulk_draft/rows.py` |
| `MAX_TRIES` | 4 | same |
| `BACKOFF_BASE_S` / `BACKOFF_CAP_S` | 60 s, doubled per try / 900 s | same |
| `TRANSIENT_CODES` | `MODEL_UNAVAILABLE`, `RATE_LIMITED`, `TIMEOUT`, `JOB_TIMEOUT`, `MARKETPLACE_UNAVAILABLE` | same |
| `CHUNK_ITEMS` | 100 (unchanged, v2-2) | `app/services/bulk_draft/items.py` |
| `INSERT_CHUNK` | 1,000 rows per insert | `app/repositories/batch_items.py` |
| `CSV_MAX_ROWS` | 20,000 (the batch cap) | `app/services/bulk_draft/read.py` |

## Competitor refresh quota share (Week 3, W3CA-27)

A competitor refresh (`app/workers/market_data.py`) reads Amazon with GETs only. One refresh makes
at most 1 `catalog_item_get`, at most 2 `catalog_keyword_search` calls (one page each) and 1
`pricing_competitive_get` (the own item plus up to 10 comparables, at most 20 ASINs a call).

| Operation | Amazon's published quota | Our limiter per account (`RATES`) |
|---|---|---|
| `catalog_item_get` | 2/s, burst 2 | 1/s |
| `catalog_keyword_search` | 2/s, burst 2 | 1/s |
| `pricing_competitive_get` | 0.5/s, burst 1 | 1 call per 3 s, each sent at its window end (W3CA-27) |

How the quota is shared:
- SP-API quotas are per selling partner. A seller id is connected once across Kuinn
  (`uq_marketplace_accounts_marketplace_seller_id`), and the limiter's bucket key is the account
  (`bucket_key`), so one account is one Amazon quota. Tenants never share a quota.
- Every refresh takes the one platform-wide `market_read` lock, so refreshes run one after
  another across all tenants. A waiting refresh holds no worker slot. The body's read budget
  (`MARKET_READ_BUDGET_S`, 300 s) bounds how long one refresh holds the lock.
- The limiter buckets are per account and operation, and no other job calls these three
  operations today (the keyword search had no app caller before W3CA-20). So a refresh shares
  its buckets only with other refreshes of the same account.
- Week 3 has no per-tenant live-job cap or cooldown. Those come with `request_refresh` (W3CA-28,
  moved to Week 4 by cut line B), and nothing enqueues a refresh until then.

Proof: `apps/api/tests/unit/test_market_rate_safety.py` uses the real `RATES`, one quota-enforcing
fake per seller and one fake clock. Ten refreshes back to back, on one account and across three
tenants, give no window over its rate, no wait past `MAX_WAIT_S` and no 429. Each refresh ends
inside the read budget. With a pricing rate above Amazon's, the fake answers 429 (guard-must-fail).
