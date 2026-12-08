# Bulk drafting capacity (Week 1 v1.1, DOC 2.9, M3-05)

This page records the 200-row load run and the worker-capacity decision. It also records the two
reliability checks from M3-05: resume after a worker kill, and a forced row failure. The sections
marked "fill in" are completed by the serial DB stage after the run. Until then they hold no
numbers.

## What is measured

- **Run.** One 200-row XLSX import on the `acceptance` stack with the stub pipeline. Then one
  `POST /imports/{import_id}/draft` for `amazon`, which runs with the tab closed: the harness only
  polls.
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

The report fields this page uses:

- `counts.all_sent_s`: the driver is done, and every row is sent.
- `counts.all_drafted_s`: every generation has ended and no row is `running`.
- `counts.rows`: the per-row summary.
- `counts.rows_drafted_per_min`: drafted rows per minute.
- `counts.failed_rows_by_code`: the failed rows, counted by error code.
- `phases.*.p50_ms` and `phases.*.p95_ms`: API latency per phase.

Per-generation queue wait and run time come from `job_runs` after the run. Read them on the
stack's database, as the migrate role:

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

## Results (fill in)

| Measure | Value |
|---|---|
| Date, commit, stack | _fill in_ |
| Rows imported / failed | _fill in_ |
| Time to all sent (`all_sent_s`) | _fill in_ |
| Time to all drafted (`all_drafted_s`) | _fill in_ |
| Drafted rows per minute | _fill in_ |
| Rows by state (queued / drafting / drafted / failed / skipped) | _fill in_ |
| Outcome | _fill in_ |
| AI cost total / per drafted row (stub) | _fill in_ |
| Generation queue wait p50 / p95 (s) | _fill in_ |
| Generation run time p50 / p95 (s) | _fill in_ |
| API p50 / p95 per phase (ms) | _fill in_ |
| Dead letters, 5xx, 429 | _fill in_ |
| bharat generation start (s) | _fill in_ |
| Peak requests per minute (acme / bharat) | _fill in_ |

## Resume after a worker kill

Pass condition: the run resumes from the first unfinished row, and no row is drafted twice.

1. Start the run as above with a 200-row import. Wait until the batch read shows some rows
   `drafting` and some `queued`.
2. Kill the worker container mid-run (`docker kill <worker>`), then start it again.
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
| Rows drafting / queued at the kill | _fill in_ |
| Time from restart to outcome | _fill in_ |
| `succeeded` = `listings` | _fill in_ |
| Rows retried after the kill (attempts > 1) | _fill in_ |

## Forced row failure

Pass condition: a forced row failure ends the job `partial`, with that row's reason.

- **Covered in CI.** `apps/api/tests/integration/test_bulk_rows_driver.py` forces one failure of
  each kind:
  - A **temporary** failure (`MODEL_UNAVAILABLE`) retries with backoff as new jobs: 1 try and 3
    retries, through the reaper's sweep. It then fails with `retryable: true`.
  - A **permanent** failure (`GENERATION_FAILED`) fails at once.
  - In both cases the batch reads `partial`, and `GET /batches/{batch_id}/failed-items` lists the
    row with its reason and next step.
- **On the stack.** Optionally, repeat the check by hand with one product that has no category.
  It is skipped (`no_category`), not failed, so use a forced pipeline failure if you want a
  failed row.

| Measure | Value |
|---|---|
| Outcome | _fill in_ |
| Failed row reason / next step | _fill in_ |

## Worker-capacity decision

The decision is made after the numbers above are in. Inputs:

- The shared `default` queue has 4 slots, and each tenant may hold up to
  `GENERATION_LIVE_JOBS_PER_TENANT` live generations (B19).
- The USD 3 per brand per day cap stops a run at about 600 products.
- Bulk scans run on their own `scan` queue (item 7) and do not count here.

| Option | Throughput (rows/min) | Cost | Decision |
|---|---|---|---|
| Keep 4 `default` slots | _fill in_ | none | _fill in_ |
| Raise to N slots (worker concurrency) | _fill in_ | _fill in_ | _fill in_ |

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
