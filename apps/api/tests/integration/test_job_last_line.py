"""N09 [DB]: the last log line of a failed job says which kind, which listing and why, with no
second line to look up: ids and codes only, never the report's message."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.workers import wrapper
from app.workers.errors import JobFailed, RetryableJobError, system_report
from app.workers.registry import JobContext, Outcome
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .jobs_support import JobWorld, insert_job, job_row, jobs_db, override_body
from .publish_support import approved, publish_one, run_job
from .review_support import new_product
from .test_job_retry_policy import _enqueue

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "jobs_db", "override_body"]
KIND = JobKind.BULK_IMPORT
CANARY = "cell-canary-4417"


def _facts(capture: Any, message: str) -> dict[str, Any]:
    (line,) = [one for one in capture.lines() if one.get("message") == message]
    return {k: line[k] for k in ("job_run_id", "kind", "listing_id", "reason")}


def _refused(ctx: JobContext) -> Outcome:
    raise JobFailed(
        system_report(
            ErrorCode.BATCH_TOO_LARGE, CANARY, attempt=1, max_attempts=3, request_id=ctx.request_id
        )
    )


def _gave_up(ctx: JobContext) -> Outcome:
    raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)


def _crashed(ctx: JobContext) -> Outcome:
    raise RuntimeError(CANARY)


def _done(ctx: JobContext) -> Outcome:
    return Outcome(status="succeeded")


@pytest.mark.parametrize(
    ("body", "status", "reason"),
    [
        (_refused, "failed", "BATCH_TOO_LARGE"),
        # the row says RETRY_EXHAUSTED for every dead letter; the line says what kept failing
        (_gave_up, "dead_letter", "MARKETPLACE_UNAVAILABLE"),
        (_crashed, "failed", "INTERNAL_ERROR"),
        (_done, "succeeded", None),
    ],
)
async def test_the_last_line_says_kind_listing_and_reason(
    jobs_db: JobWorld,
    override_body: Any,
    log_lines: Any,
    body: Any,
    status: str,
    reason: str | None,
) -> None:
    async def run(ctx: JobContext) -> Outcome:
        return body(ctx)  # type: ignore[no-any-return]

    override_body(KIND, run)
    job = insert_job(jobs_db.conn, jobs_db.tenant("acme"), max_attempts=1)
    capture = log_lines()
    await wrapper.run_job(str(job))
    assert job_row(jobs_db.conn, job)["status"] == status
    expected = {"job_run_id": str(job), "kind": KIND.value, "listing_id": None, "reason": reason}
    assert _facts(capture, "job.finished") == expected
    assert CANARY not in capture.text()


async def test_a_terminal_write_that_fails_says_it_too(
    jobs_db: JobWorld, override_body: Any, log_lines: Any
) -> None:
    async def persist(uow: Any) -> None:
        raise RuntimeError(CANARY)

    async def body(ctx: JobContext) -> Outcome:
        return Outcome(status="succeeded", persist=persist)

    override_body(KIND, body)
    job = insert_job(jobs_db.conn, jobs_db.tenant("acme"), max_attempts=1)
    capture = log_lines()
    await wrapper.run_job(str(job))
    found = _facts(capture, "job.finished")
    assert (found["kind"], found["reason"]) == (KIND.value, "INTERNAL_ERROR")
    assert CANARY not in capture.text()


async def test_a_refused_send_names_its_listing(
    api: httpx.AsyncClient, amz: AmzWorld, log_lines: Any
) -> None:
    sku = await new_product(amz.world)
    made = await approved(amz.pub, sku=sku)
    await amz.control(spapi_reject={"item_name": ["90220", CANARY]}, spapi_invalid=[sku])
    item = await publish_one(api, amz.pub, made)
    capture = log_lines()
    await run_job(uuid.UUID(item["job_id"]))
    row = amz.pub.job(item["job_id"])
    assert (row["status"], row["error_code"]) == ("failed", "PUBLISH_FAILED")
    # the same request id joins it to the marketplace's own answer: its number, code and field
    (ended,) = [one for one in capture.lines() if one.get("message") == "job.finished"]
    (answer,) = [
        one
        for one in capture.lines()
        if one.get("message") == "marketplace.call" and one["operation"] == "put"
    ]
    assert answer["request_id"] == ended["request_id"]
    assert answer["amazon_request_id"] == amz.state.spapi_request_ids[-1]
    assert (answer["issue_codes"], answer["issue_fields"]) == (["90220"], ["item_name"])
    assert _facts(capture, "job.finished") == {
        "job_run_id": item["job_id"],
        "kind": "listing_publish",
        "listing_id": str(made.listing_id),
        "reason": row["error_code"],
    }
    assert CANARY not in capture.text() and sku not in capture.text()


async def test_a_job_whose_worker_died_says_it_on_the_reaper_line(
    api: httpx.AsyncClient, amz: AmzWorld, log_lines: Any
) -> None:
    """A killed worker writes no `job.finished`: the reaper's line is the job's last one."""
    from app.workers.periodic import reap_once

    made = await approved(amz.pub)
    item = await publish_one(api, amz.pub, made)
    amz.pub.conn.execute(
        "UPDATE job_runs SET status = 'running', attempt = max_attempts, started_at = now(), "
        "lease_expires_at = now() - interval '1 second' WHERE id = %s",
        [item["job_id"]],
    )
    capture = log_lines()
    await reap_once()
    assert amz.pub.job(item["job_id"])["status"] == "dead_letter"
    assert _facts(capture, "job.reaped") == {
        "job_run_id": item["job_id"],
        "kind": "listing_publish",
        "listing_id": str(made.listing_id),
        "reason": "JOB_TIMEOUT",
    }


async def test_a_job_the_queue_lost_says_it_on_the_reaper_line(
    jobs_db: JobWorld, log_lines: Any
) -> None:
    from app.workers.periodic import reap_once

    job, qid = await _enqueue(jobs_db, jobs_db.tenant("acme"))
    jobs_db.conn.execute("DELETE FROM procrastinate_jobs WHERE id = %s", [int(qid)])
    capture = log_lines()
    await reap_once()
    row = job_row(jobs_db.conn, job)
    assert row["status"] == "dead_letter"
    assert _facts(capture, "job.queue_lost") == {
        "job_run_id": str(job),
        "kind": row["kind"],
        "listing_id": None,
        "reason": "INTERNAL_ERROR",
    }
