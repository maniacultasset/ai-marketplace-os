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

`--scan-listings N` (M4-01 load, `make load-scan-vs-draft`; the wrapper loads the listing-health
checks first) adds a second phase after the run above, which becomes the baseline:

5. acme's operator imports a second 200-row XLSX (its own run tag), then asks for one bulk scan
   of the N newest drafted Amazon listings (`POST /listing-health/scans`, one call) and, right
   after it, drafts the second import by one call while bharat starts a generation again.
6. The scan is polled through the scan list (`GET /listing-health/scans?limit=200`, one request
   per 3 s, never one per scan) until every scan has finished; a failed scan is read once for its
   code. The report's `scan_vs_draft` block holds the second draft's numbers, the scan's counts by
   status and code, its duration (server times) and how many scans were still live when the
   second draft started and ended.

Its thresholds (`SCAN_THRESHOLDS`): the second draft meets the drafting thresholds above, its
drafted rows per minute are at least `ROWS_PER_MIN_RATIO_MIN` of the baseline's, every scan
finished and none failed, and at least one scan was still live when the second draft started
(else the run proves nothing and fails as inconclusive).

`--rows N` runs a smaller import (the thresholds follow it; not with `--scan-listings`).
`--creation-gate score` (the wrapper starts the worker in that mode and loads the checks) then
reads the scan list once: every drafted row must have its creation scan (`counts.creation_scans`).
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
from datetime import datetime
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

SCAN_DEADLINE_S: Final = 900
SCAN_LIST_LIMIT: Final = 200  # the list's page cap and MAX_SCAN_TARGETS: one page holds the run
SCAN_SINGLE_READS_MAX: Final = 20  # reads of single scans (failed or unfinished) per run
FAILED_SCAN: Final = frozenset({"failed", "unavailable"})
# The second draft's drafted rows per minute against the baseline's. `all_drafted_s` is read by a
# poll every 3 s, so one 200-row stub run of about 18 s carries up to one tick (about 17 %) of
# reading error on each side. 0.75 leaves that tick plus a little; a drop past it is a delay
# the scan caused, not poll noise. Not to be lowered to make a run pass: report the numbers.
ROWS_PER_MIN_RATIO_MIN: Final = 0.75

# M4-01 load ("the 100-listing scan does not delay drafting"), as `scan_failures` reads them; the
# second draft also meets THRESHOLDS' drafting lines.
SCAN_THRESHOLDS: Final[dict[str, float]] = {
    "scans_unfinished_max": 0,
    "scans_failed_max": 0,
    "scans_live_at_draft_start_min": 1,
    "rows_per_min_ratio_min": ROWS_PER_MIN_RATIO_MIN,
    "bharat_generation_start_max_s": 60,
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
    if phase == "scan":  # the listings read, the scan call, the list poll, single reads
        return PollPlan(phase, POLL_INTERVAL_S, burst=2, other=SCAN_SINGLE_READS_MAX)
    raise ValueError(f"unknown phase {phase!r}")


def thresholds(rows: int = PRODUCTS) -> dict[str, int]:
    """AC14 for an import of `rows` rows."""
    sized = ("import_rows", "drafts", "drafts_succeeded_min", "rows_drafted_min")
    return {**THRESHOLDS, **dict.fromkeys(sized, rows)}


def draft_failures(c: dict[str, Any], label: str = "", rows_sent: int = PRODUCTS) -> list[str]:
    """The drafting thresholds one import and draft miss (`label` names the second draft)."""
    t = thresholds(rows_sent)
    out: list[str] = []
    if c["import_imported"] != t["import_rows"] or c["import_failed"] > t["import_failed_rows_max"]:
        out.append(f"{label}import: not every row imported")
    if c["drafts_succeeded"] < t["drafts_succeeded_min"]:
        out.append(f"{label}draft: fewer than {rows_sent} drafts succeeded")
    if c["dead_letters"] > t["dead_letters_max"]:
        out.append(f"{label}jobs: dead letters")
    start = c["bharat_generation_start_s"]
    if start is None or start > t["bharat_generation_start_max_s"]:
        out.append(f"{label}bharat: the generation did not start within 60 s")
    rows = c.get("rows")
    if not isinstance(rows, dict):
        out.append(f"{label}rows: the batch has no per-row state")
    elif (
        rows.get("outcome") != "succeeded"
        or rows["counts"].get("drafted", 0) < t["rows_drafted_min"]
        or rows["counts"].get("failed", 0) > t["rows_failed_max"]
    ):
        out.append(f"{label}rows: the run ended {rows.get('outcome')!r}, not every row drafted")
    return out


def rows_ratio(
    during: float | None, baseline: float | None, digits: int | None = 3
) -> float | None:
    """The second draft's rows per minute over the baseline's (None without both); `digits`
    None keeps it unrounded, as the threshold reads it."""
    if during is None or baseline is None or baseline <= 0:
        return None
    ratio = during / baseline
    return ratio if digits is None else round(ratio, digits)


def scan_failures(block: dict[str, Any], baseline_rows_per_min: float | None) -> list[str]:
    """The M4-01 scan-vs-draft thresholds the `scan_vs_draft` block misses."""
    t = SCAN_THRESHOLDS
    out = draft_failures(block["draft"], "during scan: ")
    scan = block["scan"]
    if scan["unfinished"] > t["scans_unfinished_max"]:
        out.append(f"scan: {scan['unfinished']} of {scan['requested']} scans did not finish")
    failed = sum(scan["by_status"].get(s, 0) for s in FAILED_SCAN)
    if failed > t["scans_failed_max"]:
        out.append(f"scan: {failed} scans failed {scan['failed_by_code']}")
    if scan["live_at_draft_start"] < t["scans_live_at_draft_start_min"]:
        out.append("scan: no scan was live when the second draft started (inconclusive)")
    during = block["draft"]["rows_drafted_per_min"]
    raw = rows_ratio(during, baseline_rows_per_min, digits=None)
    ratio = rows_ratio(during, baseline_rows_per_min)
    if raw is None or raw < t["rows_per_min_ratio_min"]:
        out.append(
            f"during scan: drafted rows per minute {block['draft']['rows_drafted_per_min']} vs "
            f"baseline {baseline_rows_per_min} (ratio {ratio}, minimum {t['rows_per_min_ratio_min']})"
        )
    return out


def failures(report: dict[str, Any]) -> list[str]:
    """The AC14 thresholds the report misses (empty: the run passed), and with a scan phase the
    M4-01 ones."""
    c = report["counts"]
    t = THRESHOLDS
    rows_sent = report.get("thresholds", t)["import_rows"]
    out = draft_failures(c, rows_sent=rows_sent)
    scored = c.get("creation_scans")
    if scored is not None and scored < rows_sent:
        out.append(f"creation gate: {scored} of {rows_sent} drafts have their scan")
    if c["server_errors"] > t["server_errors_max"]:
        out.append("http: 5xx answers")
    if c["rate_limited"] > t["rate_limited_max"]:
        out.append("http: 429 answers")
    for tenant, peak in c["tenant_requests_peak_per_min"].items():
        if peak > t["tenant_requests_per_min_max"]:
            out.append(f"rate: {tenant} sent {peak} requests in a minute")
    block = report.get("scan_vs_draft")
    if block is not None:
        out.extend(scan_failures(block, c.get("rows_drafted_per_min")))
    return out


async def import_phase(
    api: Api, operator: str, run: str, phase: str = "import", rows: int = PRODUCTS
) -> dict[str, Any]:
    t0 = time.monotonic()
    accepted = await api.expect(
        202,
        "acme",
        phase,
        "POST",
        "/products/bulk",
        token=operator,
        key=f"load-bulk-import-{run}",
        files={"file": (f"load-{run}.xlsx", make_xlsx(rows, run), XLSX_TYPE)},
    )
    job = await api.wait_job("acme", phase, operator, accepted["job_id"], IMPORT_DEADLINE_S)
    report = await api.expect(
        200, "acme", phase, "GET", f"/imports/{accepted['import_id']}", token=operator
    )
    return {
        "import_id": accepted["import_id"],
        "job_status": job["status"],
        "imported": int(report["imported"]),
        "failed": int(report["failed"]),
        "seconds": round(time.monotonic() - t0, 1),
    }


async def draft_phase(
    api: Api, operator: str, run: str, import_id: str, phase: str = "draft"
) -> dict[str, Any]:
    t0 = time.monotonic()
    accepted = await api.expect(
        202,
        "acme",
        phase,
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
            200, "acme", phase, "GET", f"/batches/{accepted['batch_id']}", token=operator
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
            200, "acme", phase, "GET", f"/batches/{accepted['batch_id']}/failed-items?limit=200",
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


def finished_by(timeline: Sequence[tuple[float, int]], at: float) -> int:
    """Scans seen finished at the last list poll at or before `at` (0 before the first poll)."""
    seen = 0
    for t, finished in timeline:
        if t > at:
            break
        seen = finished
    return seen


def server_span_s(scans: Sequence[dict[str, Any]]) -> float | None:
    """The first ask to the last finish of these scans, on the server's clock (None for none)."""
    asked = [datetime.fromisoformat(x["created_at"]) for x in scans]
    ended = [datetime.fromisoformat(x["finished_at"]) for x in scans if x.get("finished_at")]
    if not asked or not ended:
        return None
    return round((max(ended) - min(asked)).total_seconds(), 1)


async def scan_targets(api: Api, operator: str, n: int) -> list[str]:
    """The `n` newest acme Amazon listings with a version: the baseline's drafts (newest first)."""
    page = await api.expect(
        200, "acme", "scan", "GET", f"/listings?marketplace={MARKETPLACE}&limit={SCAN_LIST_LIMIT}",
        token=operator,
    )  # fmt: skip
    ids = [str(x["id"]) for x in page["data"] if x.get("current_version_id")]
    if len(ids) < n:
        raise SmokeError(f"scan: only {len(ids)} drafted listings to scan, not {n}")
    return ids[:n]


async def scan_watch(api: Api, operator: str, scan_ids: Sequence[str], t0: float) -> dict[str, Any]:
    """Poll the scan list once per 3 s until every one of `scan_ids` has finished (or the
    deadline); then read each failed or unfinished scan once (at most SCAN_SINGLE_READS_MAX)."""
    wanted = set(scan_ids)
    done: dict[str, dict[str, Any]] = {}
    timeline: list[tuple[float, int]] = []
    end = t0 + SCAN_DEADLINE_S
    while True:
        page = await api.expect(
            200, "acme", "scan", "GET", f"/listing-health/scans?limit={SCAN_LIST_LIMIT}",
            token=operator,
        )  # fmt: skip
        for row in page["data"]:
            if row["id"] in wanted:
                done[row["id"]] = row
        timeline.append((round(time.monotonic() - t0, 1), len(done)))
        if len(done) == len(wanted) or time.monotonic() > end:
            break
        await asyncio.sleep(POLL_INTERVAL_S)
    by_status: dict[str, int] = {}
    for row in done.values():
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    to_read = [i for i in scan_ids if i not in done or done[i]["status"] in FAILED_SCAN]
    failed_by_code: dict[str, int] = {}
    unfinished_status: dict[str, int] = {}
    for scan_id in to_read[:SCAN_SINGLE_READS_MAX]:
        one = await api.expect(
            200, "acme", "scan", "GET", f"/listing-health/scans/{scan_id}", token=operator
        )
        if scan_id in done:
            code = str(one.get("error_code") or one["status"])
            failed_by_code[code] = failed_by_code.get(code, 0) + 1
        else:
            unfinished_status[one["status"]] = unfinished_status.get(one["status"], 0) + 1
    return {
        "requested": len(scan_ids),
        "finished": len(done),
        "unfinished": len(wanted) - len(done),
        "by_status": dict(sorted(by_status.items())),
        "failed_by_code": dict(sorted(failed_by_code.items())),
        "unfinished_by_status": dict(sorted(unfinished_status.items())),
        "client_seconds": timeline[-1][0],
        "server_seconds": server_span_s(list(done.values())),
        "timeline": timeline,
    }


async def scan_vs_draft(api: Api, operator: str, run: str, n: int) -> dict[str, Any]:
    """M4-01 load: a second 200-row import, then one bulk scan of `n` drafted listings and, right
    after it, the second import's draft and bharat's probe while the scan is live."""
    targets = await scan_targets(api, operator, n)
    imported = await import_phase(api, operator, run, phase="scan_import")
    t0 = time.monotonic()
    accepted = await api.expect(
        202,
        "acme",
        "scan",
        "POST",
        "/listing-health/scans",
        token=operator,
        key=f"load-bulk-scan-{run}",
        json={"targets": [{"listing_id": i} for i in targets]},
    )
    scan_ids = [str(x["id"]) for x in accepted["data"]]
    watch = asyncio.create_task(scan_watch(api, operator, scan_ids, t0))
    draft_start = round(time.monotonic() - t0, 1)
    draft_task = asyncio.create_task(
        draft_phase(api, operator, run, imported["import_id"], phase="scan_draft")
    )
    await asyncio.sleep(1)  # the second run is live before bharat starts
    bharat_start = await bharat_probe(api, run)
    drafted = await draft_task
    draft_end = round(draft_start + drafted["all_drafted_s"], 1)
    scan = await watch
    counts = drafted["counts"]
    scan["reasons"] = sorted({str(x["reason"]) for x in accepted["data"]})
    scan["live_at_draft_start"] = n - finished_by(scan["timeline"], draft_start)
    scan["live_at_draft_end"] = n - finished_by(scan["timeline"], draft_end)
    scan["draft_started_s"] = draft_start
    scan["draft_ended_s"] = draft_end
    return {
        "schema": "load-scan-vs-draft/1",
        "run": run,
        "thresholds": SCAN_THRESHOLDS,
        "scan": scan,
        "draft": {
            "import_imported": imported["imported"],
            "import_failed": imported["failed"],
            "import_seconds": imported["seconds"],
            "drafts": drafted["item_count"],
            "drafts_succeeded": counts["succeeded"],
            "batch_counts": counts,
            "driver": drafted["driver"],
            "all_sent_s": drafted["all_sent_s"],
            "all_drafted_s": drafted["all_drafted_s"],
            "rows": drafted["items"],
            "rows_drafted_per_min": rows_per_min(drafted["items"], drafted["all_drafted_s"]),
            "failed_rows_by_code": drafted["failed_codes"],
            "dead_letters": counts["dead_letter"],
            "bharat_generation_start_s": bharat_start,
        },
    }


async def creation_scans(api: Api, operator: str) -> int:
    """How many of the newest scans (one page) the creation gate stored."""
    page = await api.expect(
        200, "acme", "scan", "GET", f"/listing-health/scans?limit={SCAN_LIST_LIMIT}", token=operator
    )
    return sum(x["reason"] == "creation_gate" and x["status"] == "succeeded" for x in page["data"])


async def run_load(
    base: str, run: str, scan_listings: int = 0, rows: int = PRODUCTS, gate: bool = False
) -> dict[str, Any]:
    meter = Meter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0), follow_redirects=False) as client:
        api = Api(client, base, meter)
        operator = await api.login("acme", "operator")
        imported = await import_phase(api, operator, run, rows=rows)
        draft_task = asyncio.create_task(draft_phase(api, operator, run, imported["import_id"]))
        await asyncio.sleep(1)  # the run is live before bharat starts
        bharat_start = await bharat_probe(api, run)
        drafted = await draft_task
        baseline_rpm = rows_per_min(drafted["items"], drafted["all_drafted_s"])
        scored = await creation_scans(api, operator) if gate else None
        block = None
        if scan_listings:
            block = await scan_vs_draft(api, operator, f"{run}S", scan_listings)
    phases = {
        phase: {"requests": len(v), "p50_ms": percentile(v, 50), "p95_ms": percentile(v, 95)}
        for phase, v in sorted(meter.latency.items())
    }
    counts = drafted["counts"]
    report: dict[str, Any] = {
        "schema": "load-bulk-draft/2",
        "run": run,
        "category": CATEGORY,
        "thresholds": thresholds(rows),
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
            "rows_drafted_per_min": baseline_rpm,
            "failed_rows_by_code": drafted["failed_codes"],
            "dead_letters": counts["dead_letter"],
            "server_errors": meter.server_errors,
            "rate_limited": meter.rate_limited,
            "bharat_generation_start_s": bharat_start,
            "tenant_requests_peak_per_min": {t: meter.peak_per_min(t) for t in sorted(meter.sent)},
            "statuses": {str(k): v for k, v in sorted(meter.statuses.items())},
        },
    }
    if scored is not None:
        report["counts"]["creation_scans"] = scored
    if block is not None:
        block["rows_per_min_ratio"] = rows_ratio(
            block["draft"]["rows_drafted_per_min"], baseline_rpm
        )
        report["scan_vs_draft"] = block
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/load/bulk_draft.py")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", type=Path, default=Path(".e2e/load-bulk-draft.json"))
    parser.add_argument("--run", default=str(int(time.time())))
    parser.add_argument(
        "--scan-listings",
        type=int,
        default=0,
        help="M4-01: then scan this many drafted listings during a second 200-row draft (1..200)",
    )
    parser.add_argument("--rows", type=int, default=PRODUCTS, help=f"import rows (1..{PRODUCTS})")
    parser.add_argument("--creation-gate", choices=("off", "score"), default="off")
    args = parser.parse_args(argv)
    if not 1 <= args.rows <= PRODUCTS:
        parser.error(f"--rows must be 1..{PRODUCTS}")
    if args.scan_listings and args.rows != PRODUCTS:
        parser.error("--rows does not go with --scan-listings")
    if not 0 <= args.scan_listings <= SCAN_LIST_LIMIT:
        parser.error(f"--scan-listings must be 0..{SCAN_LIST_LIMIT}")
    if not is_local(args.base_url):
        print("load-bulk-draft: refused: the URL must be http://127.0.0.1 or http://localhost")
        return 2
    try:
        report = asyncio.run(
            run_load(
                args.base_url,
                args.run,
                args.scan_listings,
                rows=args.rows,
                gate=args.creation_gate != "off",
            )
        )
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
