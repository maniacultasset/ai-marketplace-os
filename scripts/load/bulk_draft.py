"""The bulk draft load run (v2-2 T27; AC14): asyncio + the pinned httpx, no Locust.

    python scripts/load/bulk_draft.py --base-url http://127.0.0.1:<port> [--out FILE]

Runs against a fresh local stack (`make load-bulk-draft`: scripts/load/bulk_draft.sh brings up
profile `acceptance` with `LISTING_HEALTH_ENABLED=on`, seeds acme and bharat, and passes the URL
in) with the production rate limits:

1. acme's operator uploads a generated 200-row XLSX (valid kurta-set rows, run-unique SKUs) and
   polls the import's job every 3 s: 200/200 imported.
2. One `POST /imports/{import_id}/draft` for `amazon`.
3. `GET /batches/{batch_id}` at most once per 3 s until the driver is terminal and every
   generation of the batch is terminal.
4. While (3) runs, bharat starts one generation; it must start within 60 s.

It records the time until the driver ends (all sent) and until every draft ends, the batch's
counts by state, the driver's counts, bharat's start delay, the p50 and p95 latency per phase and
the requests per minute per tenant. Week 1 v1.1 item 5: it also waits until the run's rows are
no longer `running` (retries included) and records the per-row summary (`items`: rows by state,
outcome, AI cost and cost per drafted row), the drafted rows per minute, and the failed rows'
codes from one read of `failed-items` (`docs/v2/BULK-CAPACITY.md` takes these numbers). The API has no list of a batch's jobs, so the queue wait and
run time per generation are read from `job_runs` after the run (the capacity doc's method), not
over HTTP. Thresholds (AC14): 200/200 imported,
200/200 drafted (and, from the rows, outcome `succeeded` with 200 rows drafted and none failed),
0 dead letters, 0 5xx, 0 429, bharat's start within 60 s, at most 100
requests a minute per tenant. Writes the JSON report and exits 1 when a threshold fails, 2 on a
non-local URL. Loopback only; the demo seed's public password.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import httpx

if TYPE_CHECKING:  # mypy reads the helpers by their path from the repo root
    from scripts.load.smoke import (
        CATEGORY,
        CSV_HEADER,
        POLL_INTERVAL_S,
        TERMINAL,
        Api,
        Meter,
        PollPlan,
        SmokeError,
        bharat_generated,
        is_local,
        make_csv,
        percentile,
    )
else:  # run as a script: the shared load helpers sit next to this file
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from smoke import (
        CATEGORY,
        CSV_HEADER,
        POLL_INTERVAL_S,
        TERMINAL,
        Api,
        Meter,
        PollPlan,
        SmokeError,
        bharat_generated,
        is_local,
        make_csv,
        percentile,
    )

PRODUCTS: Final = 200
MARKETPLACE: Final = "amazon"
RATE_BUDGET_PER_MIN: Final = 100
IMPORT_DEADLINE_S: Final = 600
DRAFT_DEADLINE_S: Final = 1800
XLSX_TYPE: Final = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# AC14, as the report and the exit code read them.
THRESHOLDS: Final[dict[str, int]] = {
    "import_rows": PRODUCTS,
    "import_failed_rows_max": 0,
    "drafts": PRODUCTS,
    "drafts_succeeded_min": PRODUCTS,
    "dead_letters_max": 0,
    "server_errors_max": 0,
    "rate_limited_max": 0,
    "bharat_generation_start_max_s": 60,
    "tenant_requests_per_min_max": RATE_BUDGET_PER_MIN,
    # Week 1 v1.1 item 5 (M3-05): the run read from its rows ends `succeeded`, every row drafted
    "rows_drafted_min": PRODUCTS,
    "rows_failed_max": 0,
}


def make_xlsx(n: int = PRODUCTS, run_id: str = "RUN") -> bytes:
    """`n` standalone kurta-set rows with run-unique SKUs as an XLSX workbook (openpyxl's writer,
    a dev dependency), the same cells as the smoke's CSV and the A.6 header names."""
    from openpyxl import Workbook

    rows = list(csv.reader(io.StringIO(make_csv(run_id, n).decode("utf-8"))))
    if tuple(rows[0]) != CSV_HEADER:
        raise SmokeError("make_xlsx: the smoke CSV header changed")
    book = Workbook()
    sheet = book.create_sheet("Products", 0)
    del book[book.sheetnames[1]]
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def plan_polls(phase: str) -> PollPlan:
    """The planned request budget per phase (each stays at or under 100/min)."""
    if phase == "import":  # one upload, the job poll, the import read
        return PollPlan(phase, POLL_INTERVAL_S, burst=1, other=2)
    if phase == "draft":  # the draft call, the batch poll and one failed-rows read
        return PollPlan(phase, POLL_INTERVAL_S, burst=1, other=1)
    if phase == "bharat":  # a login, a product, a generate and its job poll
        return PollPlan(phase, POLL_INTERVAL_S, burst=0, other=4)
    raise ValueError(f"unknown phase {phase!r}")


def failures(report: dict[str, Any]) -> list[str]:
    """The AC14 thresholds the report misses (empty: the run passed)."""
    c = report["counts"]
    t = THRESHOLDS
    out: list[str] = []
    if c["import_imported"] != t["import_rows"] or c["import_failed"] > t["import_failed_rows_max"]:
        out.append("import: not every row imported")
    if c["drafts_succeeded"] < t["drafts_succeeded_min"]:
        out.append("draft: fewer than 200 drafts succeeded")
    if c["dead_letters"] > t["dead_letters_max"]:
        out.append("jobs: dead letters")
    if c["server_errors"] > t["server_errors_max"]:
        out.append("http: 5xx answers")
    if c["rate_limited"] > t["rate_limited_max"]:
        out.append("http: 429 answers")
    start = c["bharat_generation_start_s"]
    if start is None or start > t["bharat_generation_start_max_s"]:
        out.append("bharat: the generation did not start within 60 s")
    for tenant, peak in c["tenant_requests_peak_per_min"].items():
        if peak > t["tenant_requests_per_min_max"]:
            out.append(f"rate: {tenant} sent {peak} requests in a minute")
    rows = c.get("rows")
    if not isinstance(rows, dict):
        out.append("rows: the batch has no per-row state")
    elif (
        rows.get("outcome") != "succeeded"
        or rows["counts"].get("drafted", 0) < t["rows_drafted_min"]
        or rows["counts"].get("failed", 0) > t["rows_failed_max"]
    ):
        out.append(f"rows: the run ended {rows.get('outcome')!r}, not every row drafted")
    return out


async def import_phase(api: Api, operator: str, run: str) -> dict[str, Any]:
    t0 = time.monotonic()
    accepted = await api.expect(
        202,
        "acme",
        "import",
        "POST",
        "/products/bulk",
        token=operator,
        key=f"load-bulk-import-{run}",
        files={"file": (f"load-{run}.xlsx", make_xlsx(PRODUCTS, run), XLSX_TYPE)},
    )
    job = await api.wait_job("acme", "import", operator, accepted["job_id"], IMPORT_DEADLINE_S)
    report = await api.expect(
        200, "acme", "import", "GET", f"/imports/{accepted['import_id']}", token=operator
    )
    return {
        "import_id": accepted["import_id"],
        "job_status": job["status"],
        "imported": int(report["imported"]),
        "failed": int(report["failed"]),
        "seconds": round(time.monotonic() - t0, 1),
    }


async def draft_phase(api: Api, operator: str, run: str, import_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    accepted = await api.expect(
        202,
        "acme",
        "draft",
        "POST",
        f"/imports/{import_id}/draft",
        token=operator,
        key=f"load-bulk-draft-{run}",
        json={"marketplaces": [MARKETPLACE]},
    )
    sent_at: float | None = None
    end = time.monotonic() + DRAFT_DEADLINE_S
    while True:
        batch = await api.expect(
            200, "acme", "draft", "GET", f"/batches/{accepted['batch_id']}", token=operator
        )
        driver = batch.get("driver") or {}
        if sent_at is None and driver.get("status") in TERMINAL:
            sent_at = time.monotonic() - t0
        counts = batch["counts_by_state"]
        live = counts["waiting"] + counts["queued"] + counts["running"]
        items = batch.get("items")
        rows_live = items is not None and items.get("outcome") == "running"
        if sent_at is not None and live == 0 and not rows_live:
            break
        if time.monotonic() > end:
            raise SmokeError(f"draft: still {live} live after {DRAFT_DEADLINE_S} s")
        await asyncio.sleep(POLL_INTERVAL_S)
    drafted_s = round(time.monotonic() - t0, 1)
    failed_codes: dict[str, int] = {}
    if items is not None and items.get("needs_attention"):
        page = await api.expect(
            200, "acme", "draft", "GET", f"/batches/{accepted['batch_id']}/failed-items?limit=200",
            token=operator,
        )  # fmt: skip
        for row in page["data"]:
            failed_codes[row["error_code"]] = failed_codes.get(row["error_code"], 0) + 1
    return {
        "batch_id": accepted["batch_id"],
        "driver_job_id": accepted["job_id"],
        "item_count": accepted["item_count"],
        "counts": counts,
        "driver": driver,
        "items": items,
        "failed_codes": dict(sorted(failed_codes.items())),
        "all_sent_s": round(sent_at, 1),
        "all_drafted_s": drafted_s,
    }


def rows_per_min(items: dict[str, Any] | None, seconds: float) -> float | None:
    """Drafted rows per minute over the whole run (None without per-row state or time)."""
    if items is None or seconds <= 0:
        return None
    return round(int(items["counts"]["drafted"]) * 60 / seconds, 1)


async def bharat_probe(api: Api, run: str) -> float | None:
    """bharat's one generation while acme's run is live: seconds until it starts."""
    operator = await api.login("bharat", "operator")
    t0 = time.monotonic()
    job_id, _listing = await bharat_generated(api, operator, run, f"LOAD-BHARAT-{run}")
    while time.monotonic() - t0 <= 120:
        job = await api.job("bharat", "bharat", operator, job_id)
        if job["status"] != "queued":
            return round(time.monotonic() - t0, 1)
        await asyncio.sleep(POLL_INTERVAL_S)
    return None


async def run_load(base: str, run: str) -> dict[str, Any]:
    meter = Meter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0), follow_redirects=False) as client:
        api = Api(client, base, meter)
        operator = await api.login("acme", "operator")
        imported = await import_phase(api, operator, run)
        draft_task = asyncio.create_task(draft_phase(api, operator, run, imported["import_id"]))
        await asyncio.sleep(1)  # the run is live before bharat starts
        bharat_start = await bharat_probe(api, run)
        drafted = await draft_task
    phases = {
        phase: {"requests": len(v), "p50_ms": percentile(v, 50), "p95_ms": percentile(v, 95)}
        for phase, v in sorted(meter.latency.items())
    }
    counts = drafted["counts"]
    return {
        "schema": "load-bulk-draft/2",
        "run": run,
        "category": CATEGORY,
        "thresholds": THRESHOLDS,
        "phases": phases,
        "counts": {
            "import_imported": imported["imported"],
            "import_failed": imported["failed"],
            "import_seconds": imported["seconds"],
            "drafts": drafted["item_count"],
            "drafts_succeeded": counts["succeeded"],
            "batch_counts": counts,
            "driver": drafted["driver"],
            "all_sent_s": drafted["all_sent_s"],
            "all_drafted_s": drafted["all_drafted_s"],
            # Week 1 v1.1 item 5: the per-row summary and throughput (BULK-CAPACITY.md)
            "rows": drafted["items"],
            "rows_drafted_per_min": rows_per_min(drafted["items"], drafted["all_drafted_s"]),
            "failed_rows_by_code": drafted["failed_codes"],
            "dead_letters": counts["dead_letter"],
            "server_errors": meter.server_errors,
            "rate_limited": meter.rate_limited,
            "bharat_generation_start_s": bharat_start,
            "tenant_requests_peak_per_min": {t: meter.peak_per_min(t) for t in sorted(meter.sent)},
            "statuses": {str(k): v for k, v in sorted(meter.statuses.items())},
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/load/bulk_draft.py")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", type=Path, default=Path(".e2e/load-bulk-draft.json"))
    parser.add_argument("--run", default=str(int(time.time())))
    args = parser.parse_args(argv)
    if not is_local(args.base_url):
        print("load-bulk-draft: refused: the URL must be http://127.0.0.1 or http://localhost")
        return 2
    try:
        report = asyncio.run(run_load(args.base_url, args.run))
    except SmokeError as exc:
        print(f"load-bulk-draft: FAILED: {exc}")
        return 1
    missed = failures(report)
    report["result"] = "failed" if missed else "passed"
    report["failures"] = missed
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"load-bulk-draft: {report['result']} ({args.out})")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
