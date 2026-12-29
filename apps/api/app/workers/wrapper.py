"""The job wrapper (DATABASE.md:1027, :1487; spike REPORT §5 item 3): every queue task runs
`run_job(job_run_id)`.

1. Name the job through `jr_by_id` (`resolve_job`); an unknown id is dropped.
2. Re-bind the origin `request_id` (a fresh one if the row has none) and the tenant.
3. Claim it in one short `unit_of_work`: the compare-and-set `queued → running`, which also needs
   a `trial|active` tenant. 0 rows: a queued job of a stopped tenant is cancelled (and its hook
   runs), anything else is a duplicate or stale delivery and is dropped.
4. Run the body under `asyncio.timeout(policy.timeout_s)` with no transaction open.
5. One short terminal transaction: the body's `persist` (S18: after a fenced `FOR UPDATE` of the
   claimed attempt, so a reaped attempt never writes), the outcome, the body's `after` (a write
   that needs this job no longer live, e.g. a follow-up job of the same kind on the listing,
   which `ux_job_runs_live` refuses while this one is `running`), then the kind's terminal hook.
   Every write is fenced on `status = 'running' AND attempt = <claimed>`; 0 rows (the lease was
   reaped and a newer attempt owns the row) logs `job.stale_write_dropped` and writes nothing else.
   The outcome's `zero_reservation` zeroes the budget reservation in the same UPDATE (K2).
   After a `listing_generate` commit (here or in step 6), one more short transaction gives the
   freed slot to the tenant's oldest waiting generation (B19, `generation_backlog.promote_tenant`).
6. If that transaction raises (a persist or hook error), it rolls back whole, the wrapper logs the
   exception class, and a second fenced terminal transaction writes `failed` + `INTERNAL_ERROR`
   (a fixed message, the reservation kept) plus the hook. If that raises too, the row stays
   `running` and the reaper recovers it (S18 CP11).

Tracing (S23 C7): the claim, the body and the terminal write run inside one CONSUMER span `job
<kind>` whose parent is the enqueuing request's span (`job_runs.traceparent`; NULL or malformed →
a root span, never an error). Attributes: `job.id`, `job.kind`, `tenant_id`, `job.attempt`,
`request_id`. ERROR status for `partial`, `failed`, `dead_letter`, a timeout and a retry; an
exception is recorded by class name only.

Outcomes: `Outcome` → `succeeded`/`partial`; timeout → `failed` + `JOB_TIMEOUT`; `JobFailed` →
`failed` with its report; `RetryableJobError` → `queued` and `RetryLater(backoff)` while attempts
are left, else `dead_letter` + `RETRY_EXHAUSTED`; a shutdown abort (`CancelledError`) → back to
`queued` uncounted, then re-raised; anything else → `failed` + `INTERNAL_ERROR` naming only the
exception class. Log lines carry ids and codes only, never payload or cell values. A job's last
line (`job.finished`, or the reaper's `job.reaped`/`job.queue_lost` when its worker died) also
names its kind, its listing and the reason (`last_line`).

A body crash (that last branch) is a code bug, so it is also made debuggable (V1 hardening #6):
the exception's class and frames go to Sentry with `capture_exception` inside the job's tagged
isolation scope (request id, trace id, job kind; `before_send` still redacts the event), under
a fixed message (`crash_for_sentry`: the original message may quote a cell value), and the `job.body_failed`
line is ERROR with `stack`, the traceback's frames (file, line, function, code) without the
exception's message, which may quote a cell value. That line is on a logger Sentry's logging
integration ignores, so one crash is one Sentry issue.
"""

from __future__ import annotations

import asyncio
import secrets
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sentry_sdk
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind
from mkos_schemas.errors import ErrorItem, ErrorReport
from opentelemetry.trace import SpanKind, Status, StatusCode
from sentry_sdk.integrations.logging import ignore_logger

from app.core.alerts import day_window, dead_letter_cap
from app.core.logging import get_logger
from app.core.observability import current_trace_id
from app.core.request_context import bind_tenant, new_request_id, request_context
from app.core.traceparent import parse_traceparent
from app.core.tracer import get_tracer
from app.db.job_context import JobHead, resolve_job
from app.db.models.ops import JobRun
from app.db.session import unit_of_work
from app.repositories.jobs import Claimed, JobRunRepository
from app.repositories.uow import repositories_on
from app.services.generation_backlog import promote_tenant
from app.services.job_hooks import run_terminal_hook
from app.workers import registry
from app.workers.alerting import alert
from app.workers.errors import (
    JobFailed,
    RetryableJobError,
    RetryLater,
    is_transient_db_error,
    system_report,
)
from app.workers.policy import POLICIES, JobPolicy, backoff_s, lease_s
from app.workers.registry import JobContext, Outcome, Persist

log = get_logger(__name__)
# V1 hardening #6: the crash line's own logger, ignored by Sentry's logging integration, so the
# one Sentry event of a crash is the captured exception (no second, message-only event)
CRASH_LOGGER = f"{__name__}.crash"
ignore_logger(CRASH_LOGGER)
_crash_log = get_logger(CRASH_LOGGER)
STACK_FRAMES = 30
# V1 hardening #13: kinds whose system failures (timeout, crash) each send `job_dead_lettered`
ALERT_EVERY_FAILURE = frozenset({JobKind.LISTING_PUBLISH})
_rand = secrets.SystemRandom()
OK_STATUSES = frozenset({"succeeded"})


_CRASH_TYPES: dict[str, type[Exception]] = {}


def crash_for_sentry(exc: BaseException, name: str) -> Exception:
    """`exc`'s frames under an exception of the same class name whose message is fixed text, so
    Sentry groups and shows the crash by type and stack but never sees the original message or
    its chained causes (an import error can quote a cell value; `before_send` only redacts known
    secret shapes)."""
    kind = _CRASH_TYPES.get(name)
    if kind is None:
        kind = _CRASH_TYPES[name] = type(name, (Exception,), {"__module__": "job_body"})
    return kind(f"the job body raised {name}").with_traceback(exc.__traceback__)


def crash_stack(exc: BaseException) -> str:
    """The last `STACK_FRAMES` frames of `exc`'s traceback (file, line, function and code line),
    never the exception's message or a frame's locals."""
    return "".join(traceback.format_list(traceback.extract_tb(exc.__traceback__)[-STACK_FRAMES:]))


def policy_for(kind: JobKind, policies: Mapping[JobKind, JobPolicy] | None = None) -> JobPolicy:
    return (POLICIES if policies is None else policies)[kind]


async def run_job(job_run_id: str) -> None:
    """The body of every queue task. Returns normally unless the body must be retried
    (`RetryLater`) or the worker is shutting down (`CancelledError`)."""
    try:
        job_id = UUID(str(job_run_id))
    except ValueError:
        log.warning("job.bad_id")
        return
    head = await resolve_job(job_id)
    if head is None:
        log.warning("job.unknown", job_run_id=str(job_id))
        return
    with request_context(head.request_id or new_request_id()) as ctx:
        bind_tenant(head.tenant_id)
        kind = JobKind(head.kind)
        policy = policy_for(kind)
        with (
            get_tracer().start_as_current_span(
                f"job {kind.value}",
                context=parse_traceparent(head.traceparent),
                kind=SpanKind.CONSUMER,
                attributes={
                    "job.id": str(job_id),
                    "job.kind": kind.value,
                    "tenant_id": str(head.tenant_id),
                },
                record_exception=False,
                set_status_on_exception=False,
            ) as span,
            sentry_sdk.isolation_scope() as sentry_scope,
        ):
            # S23 (D9): this job's Sentry events carry its request, trace and kind, and the
            # scope ends with the job, so the next job starts clean
            sentry_scope.set_tag("request_id", ctx.request_id)
            sentry_scope.set_tag("job_kind", kind.value)
            trace_id = current_trace_id()
            if trace_id is not None:
                sentry_scope.set_tag("trace_id", trace_id)
            claimed = await _claim(job_id, head, policy, ctx.request_id)
            if claimed is None:
                return
            span.set_attribute("job.attempt", claimed.attempt)
            try:
                status, error_class = await _execute(
                    job_id, head, kind, policy, claimed, ctx.request_id
                )
            except RetryLater:
                span.set_status(Status(StatusCode.ERROR))
                raise
            except BaseException as exc:  # shutdown abort or a wrapper failure: class name only
                span.add_event("exception", {"exception.type": type(exc).__name__})
                span.set_status(Status(StatusCode.ERROR))
                raise
            if error_class is not None:
                span.add_event("exception", {"exception.type": error_class})
            if status not in OK_STATUSES:
                span.set_status(Status(StatusCode.ERROR))


async def _claim(job_id: UUID, head: JobHead, policy: JobPolicy, request_id: str) -> Claimed | None:
    async with unit_of_work(head.tenant_id) as session:
        repo = JobRunRepository(session, head.tenant_id)
        claimed = await repo.claim(job_id, lease_s(policy), request_id=request_id)
        if claimed is not None:
            log.info("job.claimed", job_run_id=str(job_id), kind=head.kind, attempt=claimed.attempt)
            return claimed
        cancelled = await repo.cancel_non_running(job_id)
        if cancelled is not None:
            await run_terminal_hook(session, cancelled, None)
            log.info("job.cancelled_tenant_not_running", job_run_id=str(job_id))
        else:
            log.info("job.claim_dropped", job_run_id=str(job_id))
    return None


async def _execute(
    job_id: UUID,
    head: JobHead,
    kind: JobKind,
    policy: JobPolicy,
    claimed: Claimed,
    request_id: str,
) -> tuple[str, str | None]:
    """Run the body and write its terminal row; returns the job status (`timeout` for a
    timeout) and, for a body exception, its class name."""
    attempt = claimed.attempt
    max_attempts = claimed.job.max_attempts
    body = registry.body_for(kind)
    context = JobContext(
        job_run_id=job_id,
        tenant_id=head.tenant_id,
        kind=kind,
        request_id=request_id,
        payload=dict(claimed.job.payload_json or {}),
        attempt=attempt,
    )

    def failure(code: ErrorCode, message: str) -> ErrorReport:
        return system_report(
            code, message, attempt=attempt, max_attempts=max_attempts, request_id=request_id
        )

    if body is None:
        await _finish(
            head,
            job_id,
            attempt,
            "failed",
            None,
            failure(ErrorCode.INTERNAL_ERROR, f"no body is registered for {kind.value}"),
        )
        return "failed", None
    try:
        async with asyncio.timeout(policy.timeout_s) as deadline:
            try:
                outcome = await body(context)
            except TimeoutError:
                if deadline.expired():
                    raise
                raise _BodyTimeoutError from None
    except TimeoutError:
        log.warning("job.timeout", job_run_id=str(job_id), timeout_s=policy.timeout_s)
        await _finish(
            head,
            job_id,
            attempt,
            "failed",
            None,
            failure(ErrorCode.JOB_TIMEOUT, f"the job exceeded its {policy.timeout_s} s timeout"),
            zero_reservation=True,  # SI10 (CP-D19): every terminal path releases the hold
            alert_failure=kind in ALERT_EVERY_FAILURE,
        )
        return "timeout", None
    except JobFailed as exc:
        await _finish(
            head,
            job_id,
            attempt,
            "failed",
            None,
            exc.report,
            persist=exc.persist,
            zero_reservation=exc.zero_reservation,
            result=exc.result,
            alert_failure=exc.alert,
        )
        return "failed", None
    except RetryableJobError as exc:
        await _retry_or_dead_letter(head, job_id, policy, attempt, max_attempts, exc, failure)
        return "dead_letter", None
    except asyncio.CancelledError:
        await asyncio.shield(_release_shutdown(head, job_id, attempt))
        raise
    except Exception as exc:  # the body's own failure: recorded, never re-raised to the queue
        if policy.retry_transport and is_transient_db_error(exc):
            # S26 T13: the database connection was lost under the body (a terminated backend, a
            # failover): retried like a transport failure, the row back to `queued`.
            log.warning("job.db_connection_lost", job_run_id=str(job_id), attempt=attempt)
            await _retry_or_dead_letter(
                head,
                job_id,
                policy,
                attempt,
                max_attempts,
                RetryableJobError(ErrorCode.INTERNAL_ERROR),
                failure,
            )
            return "dead_letter", None
        name = "TimeoutError" if isinstance(exc, _BodyTimeoutError) else type(exc).__name__
        # in run_job's tagged isolation scope; the message never leaves (it may quote a cell)
        sentry_sdk.capture_exception(crash_for_sentry(exc, name))
        _crash_log.error(
            "job.body_failed",
            job_run_id=str(job_id),
            kind=kind.value,
            error_class=name,
            stack=crash_stack(exc),
        )
        await _finish(
            head,
            job_id,
            attempt,
            "failed",
            None,
            failure(ErrorCode.INTERNAL_ERROR, f"the job failed ({name})"),
            zero_reservation=True,  # SI10 (CP-D19)
            alert_failure=kind in ALERT_EVERY_FAILURE,
        )
        return "failed", name
    await _finish(
        head,
        job_id,
        attempt,
        outcome.status,
        outcome,
        outcome.error,
        persist=outcome.persist,
        zero_reservation=outcome.zero_reservation,
    )
    return outcome.status, None


async def alert_dead_letter(
    tenant_id: UUID, job_id: UUID, job_kind: str, error_code: str | None
) -> None:
    """The `job_dead_lettered` alert for a committed dead letter: deduped per job id per UTC day
    (the wrapper and the reaper never count one job twice), at most 20 per job kind per 15
    minutes (the storm cap; the periodic check sends the summary)."""
    now = datetime.now(UTC)
    await alert(
        "job_dead_lettered",
        key=str(job_id),
        window_start=day_window(now),
        now=now,
        cap=dead_letter_cap(job_kind),
        tenant_id=tenant_id,
        job_id=job_id,
        job_kind=job_kind,
        error_code=error_code or ErrorCode.INTERNAL_ERROR.value,
    )


def last_line(job: JobRun, reason: ErrorCode | None = None) -> dict[str, str | None]:
    """What a job's last log line adds to its id and status (N09): the kind, the listing (None for
    a job on no listing) and why it ended, as an error code (None for a success). Never the
    report's message, which may quote a value."""
    return {
        "kind": job.kind,
        "listing_id": None if job.listing_id is None else str(job.listing_id),
        "reason": job.error_code if reason is None else reason.value,
    }


class _BodyTimeoutError(Exception):
    """A `TimeoutError` the body raised itself (not our deadline): an ordinary failure."""


async def _finish(
    head: JobHead,
    job_id: UUID,
    attempt: int,
    status: str,
    outcome: Outcome | None,
    report: ErrorReport | None,
    *,
    persist: Persist | None = None,
    zero_reservation: bool = False,
    result: dict[str, Any] | None = None,
    alert_failure: bool = False,
    reason: ErrorCode | None = None,
) -> None:
    """The one terminal transaction (module docstring, steps 5-6). `result` is the failure
    path's `result_json` (SI3; read after `persist` ran, so it may add keys; an empty dict is
    stored as NULL); an `Outcome` carries its own. `reason` is for the log line only, when it
    says more than the stored code (a dead letter's last fault)."""
    report_json: dict[str, Any] | None = None if report is None else report.model_dump(mode="json")
    tenant = head.tenant_id

    async def write() -> bool:
        async with unit_of_work(tenant) as session:
            repo = JobRunRepository(session, tenant)
            if persist is not None:
                if await repo.lock_running(job_id, attempt) is None:
                    log.warning("job.stale_write_dropped", job_run_id=str(job_id), attempt=attempt)
                    return False
                await persist(repositories_on(session, tenant))
            job = await repo.finish(
                job_id,
                attempt,
                status=status,
                result_json=(result or None) if outcome is None else outcome.result,
                error_report_json=report_json,
                error_code=(
                    None if report is None or report.error_code is None else report.error_code.value
                ),
                zero_reservation=zero_reservation,
            )
            if job is None:
                log.warning("job.stale_write_dropped", job_run_id=str(job_id), attempt=attempt)
                return False
            if outcome is not None and outcome.after is not None:
                await outcome.after(repositories_on(session, tenant))
            await run_terminal_hook(session, job, outcome)
        facts = last_line(job, reason)
        log.info("job.finished", job_run_id=str(job_id), status=status, attempt=attempt, **facts)
        return True

    # a shutdown arriving during the terminal write never leaves it half done
    try:
        written = await asyncio.shield(write())
        if written:
            await _free_slot(head)
        # after the commit only (S23 T23). V1 hardening #13: a publish that ends `failed` on a
        # timeout or a crash alerts like a dead letter, since at launch volume the error-rate
        # check (20 jobs minimum) never sees it
        if written and (status == "dead_letter" or alert_failure):
            code = None if report is None or report.error_code is None else report.error_code.value
            await alert_dead_letter(head.tenant_id, job_id, head.kind, code)
    except Exception as exc:  # the terminal transaction rolled back whole
        log.error(
            "job.persist_error",
            job_run_id=str(job_id),
            tenant_id=str(tenant),
            kind=head.kind,
            error_class=type(exc).__name__,
        )
        await asyncio.shield(_fallback_finish(head, job_id, attempt))


def fallback_report(
    kind: str, attempt: int, max_attempts: int, request_id: str | None
) -> ErrorReport:
    """The fixed report of a terminal write that failed (CP11): no exception text."""
    generate = kind == JobKind.LISTING_GENERATE.value
    item = ErrorItem(
        field="listing" if generate else "request",
        error_code=ErrorCode.INTERNAL_ERROR,
        message="generation failed" if generate else "the job's terminal write failed",
        source=ErrorSource.SYSTEM,
        retryable=False,
    )
    return ErrorReport(
        status="failed",
        error_code=ErrorCode.INTERNAL_ERROR,
        retryable=False,
        attempts_used=min(attempt, 3),
        max_attempts=max(1, min(max_attempts, 3)),
        errors=[item],
        request_id=request_id,
    )


async def _fallback_finish(head: JobHead, job_id: UUID, attempt: int) -> None:
    """`failed` + `INTERNAL_ERROR` and the kind's hook, the reservation kept. A failure here is
    logged and left to the reaper (the row stays `running`)."""
    tenant = head.tenant_id
    try:
        async with unit_of_work(tenant) as session:
            repo = JobRunRepository(session, tenant)
            current = await repo.lock_running(job_id, attempt)
            if current is None:
                log.warning("job.stale_write_dropped", job_run_id=str(job_id), attempt=attempt)
                return
            report = fallback_report(
                head.kind, attempt, current.max_attempts, current.request_id or head.request_id
            )
            job = await repo.finish(
                job_id,
                attempt,
                status="failed",
                error_report_json=report.model_dump(mode="json"),
                error_code=ErrorCode.INTERNAL_ERROR.value,
            )
            if job is None:
                return
            await run_terminal_hook(session, job, None)
        facts = last_line(job)
        log.info("job.finished", job_run_id=str(job_id), status="failed", attempt=attempt, **facts)
        await _free_slot(head)
    except Exception as exc:  # recorded; the reaper recovers the running row
        log.error(
            "job.fallback_failed",
            job_run_id=str(job_id),
            tenant_id=str(tenant),
            error_class=type(exc).__name__,
        )


async def _free_slot(head: JobHead) -> None:
    """B19: after a generation's terminal commit, its tenant's oldest waiting generation takes the
    freed slot, in a transaction of its own (`generation_backlog.promote_tenant`; never raises)."""
    if head.kind == JobKind.LISTING_GENERATE.value:
        await asyncio.shield(promote_tenant(head.tenant_id))


async def _retry_or_dead_letter(
    head: JobHead,
    job_id: UUID,
    policy: JobPolicy,
    attempt: int,
    max_attempts: int,
    exc: RetryableJobError,
    failure: Any,
) -> None:
    if policy.retry_transport and attempt < max_attempts:
        async with unit_of_work(head.tenant_id) as session:
            released = await JobRunRepository(session, head.tenant_id).release_retry(
                job_id, attempt
            )
        if not released:
            log.warning("job.stale_write_dropped", job_run_id=str(job_id), attempt=attempt)
            return
        delay = backoff_s(attempt, _rand.random())
        log.info("job.retry_scheduled", job_run_id=str(job_id), attempt=attempt, code=exc.code)
        raise RetryLater(delay)
    report = failure(ErrorCode.RETRY_EXHAUSTED, f"retries exhausted after {exc.code.value}")
    await _finish(head, job_id, attempt, "dead_letter", None, report, reason=exc.code)


async def _release_shutdown(head: JobHead, job_id: UUID, attempt: int) -> None:
    async with unit_of_work(head.tenant_id) as session:
        released = await JobRunRepository(session, head.tenant_id).release_shutdown(job_id, attempt)
    if released:
        log.info("job.released_on_shutdown", job_run_id=str(job_id), attempt=attempt)
    else:
        log.warning("job.stale_write_dropped", job_run_id=str(job_id), attempt=attempt)
