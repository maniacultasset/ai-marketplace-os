"""Week 1 item 5 (DOC:302-304, M3-05): the per-row bulk draft run (`bulk_draft.ledger`), its row
hook (`bulk_draft.hooks`) and its restarts (`bulk_draft.resume`), on in-memory fakes.

The acceptance in one place: a run resumes from the first unfinished row after a worker dies, a
row already drafted is never drafted again (retry, resume, a duplicate job, a worker kill),
temporary failures retry with backoff up to 3 times as new jobs, permanent ones fail at once
with their reason, and a batch with a failed row ends `partial`."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import ConflictError, InputError
from app.core.rbac import Principal
from app.repositories.listings import ListingFacts
from app.services.bulk_draft import driver, hooks, ledger, resume, rows
from app.services.bulk_draft.ledger import run_rows
from app.workers.errors import RetryableJobError
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from tests.support.bulk_rows_fakes import BATCH, TENANT, USER, RowWorld, products

OPERATOR = Principal(USER, TENANT, "operator", "op@acme.test", "job:x")
PAYLOAD = {"op": "import_draft", "batch_id": str(BATCH), "rows": 1, "marketplaces": ["amazon"]}


def ctx(attempt: int = 1) -> JobContext:
    return JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "req", dict(PAYLOAD), attempt)


class Session:
    """The terminal transaction's session: a SAVEPOINT that rolls the world back on a raise."""

    def __init__(self, world: RowWorld) -> None:
        self.world = world

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        import copy

        saved = copy.deepcopy(self.world.s)
        try:
            yield
        except BaseException:
            self.world.s = saved
            raise


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> RowWorld:
    w = RowWorld()
    w.install(monkeypatch)
    return w


async def run(world: RowWorld, actor: Principal = OPERATOR, attempt: int = 1) -> Any:
    return await run_rows(ctx(attempt), actor, BATCH, ["amazon"])


async def end(
    world: RowWorld,
    job_id: uuid.UUID,
    status: str,
    code: str | None = None,
    retryable: bool | None = None,
) -> None:
    """A generation ends: the listing moves, then the hook settles its row."""
    job = world.end_job(job_id, status, code, retryable)
    await hooks.on_row_terminal(Session(world), job)  # type: ignore[arg-type]


def live_jobs(world: RowWorld) -> list[uuid.UUID]:
    return [
        j.id
        for j in world.s.jobs.values()
        if j.kind == "listing_generate" and j.status in ("queued", "running")
    ]


async def draft_all(world: RowWorld) -> None:
    for job_id in live_jobs(world):
        await end(world, job_id, "succeeded")


def past(world: RowWorld) -> None:
    """Every retry time has come."""
    for row in world.s.rows.values():
        if row.next_attempt_at is not None:
            row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)


# ---- rows, sends, resume ----


async def test_the_first_run_writes_one_row_per_item_and_sends_each_once(world: RowWorld) -> None:
    world.expanded = products(5)
    outcome = await run(world)
    assert [r.position for r in world.rows()] == [0, 1, 2, 3, 4]
    assert world.states() == ["drafting"] * 5
    assert all(r.attempts == 1 and r.job_run_id for r in world.rows())
    [(key, sent)] = world.sends
    assert key == f"bulk-draft:{BATCH}" and len(sent) == 5
    assert outcome.status == "succeeded" and outcome.result["sent"] == 5
    await draft_all(world)
    assert world.states() == ["drafted"] * 5


async def test_rows_are_written_once_and_never_expanded_again(world: RowWorld) -> None:
    world.expanded = products(3)
    await run(world)
    world.expanded = products(5)  # the import changed since: the rows are the run's list
    await run(world)
    assert len(world.rows()) == 3


async def test_a_worker_killed_mid_run_resumes_from_the_first_unfinished_row(
    world: RowWorld,
) -> None:
    world.expanded = products(250)
    world.crash_on_send = 2  # the second chunk dies inside its transaction
    with pytest.raises(RetryableJobError):
        await run(world)
    assert world.rollbacks >= 1
    assert world.states() == ["drafting"] * 100 + ["queued"] * 150
    world.crash_on_send = None
    await run(world, attempt=2)
    assert world.states() == ["drafting"] * 250
    sent = [g.product_id for _, gens in world.sends for g in gens]
    assert len(sent) == len(set(sent)) == 250  # the first 100 were never sent again
    assert world.sends[1][1][0].product_id == world.rows()[100].product_id


async def test_a_bug_mid_chunk_fails_the_job_and_rolls_the_chunk_back(world: RowWorld) -> None:
    world.expanded = products(3)
    world.crash_on_send = 1
    world.crash_with = ValueError("a bug")
    with pytest.raises(ValueError, match="a bug"):
        await run(world)
    assert world.states() == ["queued"] * 3 and not world.s.jobs


async def test_a_duplicate_run_sends_nothing(world: RowWorld) -> None:
    world.expanded = products(4)
    await run(world)
    again = await run(world)  # a duplicate job, or the reaper's retry after the commit
    assert len(world.sends) == 1
    assert again.result["sent"] == 4


async def test_a_drafted_row_is_never_drafted_again(world: RowWorld) -> None:
    world.expanded = products(3)
    await run(world)
    await draft_all(world)
    for _ in range(3):  # resume, a duplicate job, a retry with nothing failed
        await run(world)
    past(world)
    await run(world)
    assert len(world.sends) == 1 and world.states() == ["drafted"] * 3
    assert len(world.drafted_listings()) == 3
    # even a row forced back to queued finds its listing drafted and skips it
    row = world.rows()[0]
    world.s.rows[row.id].state, world.s.rows[row.id].finished_at = "queued", None
    await run(world)
    assert len(world.sends) == 1
    assert world.s.rows[row.id].state == "skipped"
    assert world.s.rows[row.id].skip_reason == "not_draftable"


async def test_a_lost_fence_rolls_the_chunk_back(world: RowWorld) -> None:
    from app.services.imports.runner import StaleAttempt

    world.expanded = products(2)
    world.fence = False
    with pytest.raises(StaleAttempt):
        await run(world)
    assert world.states() == ["queued", "queued"] and not world.s.jobs


# ---- retries ----


async def test_a_temporary_failure_retries_as_new_jobs_up_to_three_times(world: RowWorld) -> None:
    world.expanded = products(2)
    await run(world)
    first, second = world.rows()
    await end(world, second.job_run_id, "succeeded")  # type: ignore[arg-type]
    for attempt in range(1, rows.MAX_TRIES + 1):
        row = world.s.rows[first.id]
        assert row.state == "drafting" and row.attempts == attempt
        await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
        row = world.s.rows[first.id]
        if attempt < rows.MAX_TRIES:
            assert row.state == "queued" and row.retryable is True
            assert row.next_attempt_at is not None
            await run(world)  # not due yet: nothing is sent
            assert world.s.rows[first.id].state == "queued"
            past(world)
            await run(world)
    row = world.s.rows[first.id]
    assert (row.state, row.error_code, row.retryable) == ("failed", "MODEL_UNAVAILABLE", True)
    assert row.message == rows.reason_for("MODEL_UNAVAILABLE")
    keys = [key for key, _ in world.sends]
    assert keys == [f"bulk-draft:{BATCH}"] + [f"bulk-draft:{BATCH}:{n}" for n in (2, 3, 4)]
    jobs = [j for j in world.s.jobs.values() if j.listing_id == row.listing_id]
    assert len(jobs) == rows.MAX_TRIES  # 1 try + 3 retries, each its own job
    assert world.s.rows[second.id].state == "drafted"


async def test_a_permanent_failure_does_not_retry(world: RowWorld) -> None:
    world.expanded = products(2)
    await run(world)
    first, second = world.rows()
    await end(world, first.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    await end(world, second.job_run_id, "succeeded")  # type: ignore[arg-type]
    row = world.s.rows[first.id]
    assert (row.state, row.attempts, row.retryable) == ("failed", 1, False)
    past(world)
    outcome = await run(world)
    assert len(world.sends) == 1
    assert outcome.status == "partial"  # 1 drafted, 1 needs attention


async def test_a_retry_regenerates_and_needs_the_regenerate_role(
    world: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "TIMEOUT")  # type: ignore[arg-type]
    past(world)
    await run(world)
    assert world.sends[-1][1][0].force_regenerate is True
    # a role that may generate but not regenerate skips the retry instead
    monkeypatch.setattr(ledger, "allows", lambda role, action: action.value != "listing:regenerate")
    await end(world, world.s.rows[row.id].job_run_id, "failed", "TIMEOUT")  # type: ignore[arg-type]
    past(world)
    await run(world)
    assert world.s.rows[row.id].state == "skipped"
    assert world.s.rows[row.id].skip_reason == "no_permission"


async def test_cost_adds_up_over_tries(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    world.s.costs[row.job_run_id] = Decimal("0.004")  # type: ignore[index]
    await end(world, row.job_run_id, "failed", "RATE_LIMITED")  # type: ignore[arg-type]
    past(world)
    await run(world)
    job = world.s.rows[row.id].job_run_id
    world.s.costs[job] = Decimal("0.005")  # type: ignore[index]
    await end(world, job, "succeeded")  # type: ignore[arg-type]
    assert world.s.rows[row.id].cost_usd == Decimal("0.009")


async def test_a_failure_its_report_calls_permanent_is_not_retried(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE", retryable=False)  # type: ignore[arg-type]
    settled = world.s.rows[row.id]
    assert (settled.state, settled.attempts, settled.retryable) == ("failed", 1, False)


# ---- the hook ----


async def test_the_hook_ignores_a_job_outside_a_batch() -> None:
    job = SimpleNamespace(batch_id=None)
    await hooks.on_row_terminal(object(), job)  # type: ignore[arg-type]  # no session use at all


async def test_the_hook_never_raises_and_leaves_the_row_drafting(
    world: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(hooks, "settle_row", boom)
    await end(world, row.job_run_id, "succeeded")  # type: ignore[arg-type]
    assert world.s.rows[row.id].state == "drafting"
    monkeypatch.undo()
    world.install(monkeypatch)
    await run(world)  # the next run reconciles it from job_runs
    assert world.s.rows[row.id].state == "drafted"


async def test_an_old_job_never_settles_a_newer_try(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    old = row.job_run_id
    await end(world, old, "failed", "TIMEOUT")  # type: ignore[arg-type]
    past(world)
    await run(world)
    # the old job's hook runs again (the reaper's late pass): the row is the new job's now
    assert old is not None
    await hooks.on_row_terminal(Session(world), world.s.jobs[old])  # type: ignore[arg-type]
    assert world.s.rows[row.id].state == "drafting"
    assert world.s.rows[row.id].job_run_id != old


async def test_a_cancelled_generation_skips_and_a_superseded_one_too(world: RowWorld) -> None:
    world.expanded = products(2)
    await run(world)
    first, second = world.rows()
    await end(world, first.job_run_id, "cancelled")  # type: ignore[arg-type]
    # a seller regenerated the second listing by hand while its bulk try was failing
    manual = uuid.uuid4()
    world.s.jobs[manual] = type(world.s.jobs[second.job_run_id])(  # type: ignore[index]
        manual, TENANT, second.listing_id, None, "manual"
    )
    world.s.order.append(manual)
    await end(world, second.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    assert world.s.rows[first.id].skip_reason == "cancelled"
    assert world.s.rows[second.id].skip_reason == "superseded"


# ---- skips, stops, the old image ----


async def test_skips_and_refusals_are_recorded_per_row(world: RowWorld) -> None:
    world.expanded = products(4)
    p = world.expanded
    world.s.listings[(p[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "needs_review", False, False
    )
    world.s.listings[(p[1].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "generating", False, False
    )
    world.refuse[p[2].product_id] = InputError(ErrorCode.VALIDATION_FAILED, "category")
    outcome = await run(world)
    reasons = [r.skip_reason for r in world.rows()]
    assert reasons == ["not_draftable", "busy", "no_category", None]
    assert outcome.result["skipped"] == {"busy": 1, "no_category": 1, "not_draftable": 1}
    assert outcome.result["sent"] == 1


async def test_a_busy_refusal_is_a_skip(world: RowWorld) -> None:
    world.expanded = products(1)
    world.refuse[world.expanded[0].product_id] = ConflictError(ErrorCode.LISTING_BUSY, "listings")
    await run(world)
    assert world.rows()[0].skip_reason == "busy"


async def test_the_budget_stops_the_run_and_parks_the_rest(world: RowWorld) -> None:
    world.expanded = products(150)
    world.allowances = [(60, None), (0, "budget")]
    outcome = await run(world)
    assert world.states().count("drafting") == 60
    assert world.states().count("queued") == 90
    assert outcome.status == "partial" and outcome.result["not_sent"] == 90
    assert outcome.result["stopped_reason"] == "budget"
    assert all(r.next_attempt_at is None for r in world.rows())
    assert (
        rows.outcome(
            (await world.items_repo()(None, TENANT).counts(BATCH)).by_state,
            driver_live=False,
            retry_pending=False,
        )
        == "running"
    )  # 60 still drafting


async def test_a_stop_parks_retry_rows_so_the_sweep_does_not_spin(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    past(world)
    world.allowances = [(0, "ai_paused")]
    outcome = await run(world)
    assert outcome.result["stopped_reason"] == "ai_paused"
    assert world.s.rows[row.id].state == "queued"
    assert world.s.rows[row.id].next_attempt_at is None


async def test_a_listing_an_older_image_sent_is_adopted_not_resent(world: RowWorld) -> None:
    world.expanded = products(2)
    from tests.support.bulk_rows_fakes import Job

    first = world.expanded[0]
    listing = uuid.uuid4()
    old = Job(uuid.uuid4(), TENANT, listing, BATCH, "old-image", status="succeeded")
    world.s.jobs[old.id] = old
    world.s.order.append(old.id)
    world.s.listings[(first.product_id, "amazon")] = ListingFacts(
        listing, "generating", False, False
    )
    await run(world)
    [(_, sent)] = world.sends
    assert [g.product_id for g in sent] == [world.expanded[1].product_id]
    assert world.rows()[0].state == "drafted" and world.rows()[0].job_run_id == old.id


async def test_a_drafting_row_with_a_pruned_job_fails_closed(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    del world.s.jobs[row.job_run_id]  # type: ignore[arg-type]
    await ledger.reconcile(TENANT, BATCH)
    assert world.s.rows[row.id].state == "failed"
    assert world.s.rows[row.id].error_code == "INTERNAL_ERROR"


# ---- the driver's dispatch ----


async def test_a_job_without_the_marker_runs_the_v2_2_path(
    world: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def drive(*_a: Any) -> Any:
        calls.append("v2-2")
        return driver.Tally()

    async def run_rows(*_a: Any) -> Any:
        calls.append("rows")
        return None

    async def actor_for(*_a: Any) -> Principal:
        return OPERATOR

    @asynccontextmanager
    async def tenant_uow(tenant: Any, *, user_id: Any = None) -> Any:
        async def get_by_id(_id: Any) -> Any:
            return SimpleNamespace(
                entity_type="import_draft", entity_id=BATCH, tenant_id=TENANT, created_by=USER
            )

        async def sent_in_batch(_b: Any) -> set[Any]:
            return set()

        yield SimpleNamespace(
            job_runs=SimpleNamespace(get_by_id=get_by_id, sent_in_batch=sent_in_batch)
        )

    monkeypatch.setattr(driver, "tenant_uow", tenant_uow)
    monkeypatch.setattr(driver, "drive", drive)
    monkeypatch.setattr(driver, "actor_for", actor_for)
    monkeypatch.setattr(driver, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(ledger, "run_rows", run_rows)
    old = {k: v for k, v in PAYLOAD.items() if k != "rows"}
    await driver.run_draft(JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "r", old))
    await driver.run_draft(JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "r", PAYLOAD))
    assert calls == ["v2-2", "rows"]


async def test_a_run_with_no_requester_parks_its_retries(
    world: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers.errors import JobFailed

    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    assert world.s.rows[row.id].next_attempt_at is not None

    async def actor_for(*_a: Any) -> None:
        return None

    @asynccontextmanager
    async def driver_uow(tenant: Any, *, user_id: Any = None) -> Any:
        async def get_by_id(_id: Any) -> Any:
            return SimpleNamespace(
                entity_type="import_draft", entity_id=BATCH, tenant_id=TENANT, created_by=USER
            )

        yield SimpleNamespace(job_runs=SimpleNamespace(get_by_id=get_by_id))

    monkeypatch.setattr(driver, "tenant_uow", driver_uow)
    monkeypatch.setattr(driver, "actor_for", actor_for)
    monkeypatch.setattr(driver, "v2_feature_on", lambda *_a: True)
    with pytest.raises(JobFailed):
        await driver.run_draft(ctx())
    assert world.s.rows[row.id].next_attempt_at is None


# ---- restarts: the sweep and "retry failed only" ----


async def _with_driver(world: RowWorld, status: str = "succeeded", marker: bool = True) -> Any:
    from tests.support.bulk_rows_fakes import Job

    payload = dict(PAYLOAD) if marker else {k: v for k, v in PAYLOAD.items() if k != "rows"}
    job = Job(
        uuid.uuid4(), TENANT, None, None, "", status=status, kind="bulk_import",
        entity_type="import_draft", payload_json=payload, entity_id=BATCH,
    )  # fmt: skip
    world.s.jobs[job.id] = job
    world.s.order.append(job.id)
    return job


@pytest.fixture
def sweep(world: RowWorld, monkeypatch: pytest.MonkeyPatch) -> RowWorld:
    class Imports:
        def __init__(self, *_a: Any) -> None:
            pass

        async def lock_tenant_imports(self) -> None:
            return None

        async def try_lock_tenant_imports(self) -> bool:
            return world.lock_free

    monkeypatch.setattr(resume, "ImportRepository", Imports)
    monkeypatch.setattr(resume, "v2_feature_on", lambda *_a: True)
    return world


async def _one_retry_due(world: RowWorld) -> uuid.UUID:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    past(world)
    return row.id


async def test_the_sweep_starts_a_per_row_driver(sweep: RowWorld) -> None:
    await _one_retry_due(sweep)
    last = await _with_driver(sweep)
    assert await resume.resume_due(TENANT, BATCH) == "started"
    new = sweep.s.jobs[sweep.s.order[-1]]
    assert new.id != last.id and new.payload_json["rows"] == 1
    assert new.payload_json["marketplaces"] == ["amazon"] and new.created_by == USER


async def test_the_sweep_waits_while_a_run_is_live(sweep: RowWorld) -> None:
    row = await _one_retry_due(sweep)
    await _with_driver(sweep, status="running")
    assert await resume.resume_due(TENANT, BATCH) == "busy"
    assert sweep.s.rows[row].next_attempt_at is not None


@pytest.mark.parametrize(("status", "marker"), [("dead_letter", True), ("succeeded", False)])
async def test_the_sweep_parks_a_batch_it_cannot_run(
    sweep: RowWorld, status: str, marker: bool
) -> None:
    row = await _one_retry_due(sweep)
    await _with_driver(sweep, status=status, marker=marker)
    assert await resume.resume_due(TENANT, BATCH) == "parked"
    assert sweep.s.rows[row].next_attempt_at is None


async def test_the_sweep_parks_when_the_switch_is_off(
    sweep: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _one_retry_due(sweep)
    await _with_driver(sweep)
    monkeypatch.setattr(resume, "v2_feature_on", lambda *_a: False)
    assert await resume.resume_due(TENANT, BATCH) == "parked_off"
    assert sweep.s.rows[row].next_attempt_at is None


async def test_the_sweep_never_raises(sweep: RowWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any) -> Any:
        raise OSError("db down")

    monkeypatch.setattr(resume, "_resume", boom)
    assert await resume.resume_due(TENANT, BATCH) == "error"


@pytest.fixture
def retry(sweep: RowWorld, monkeypatch: pytest.MonkeyPatch) -> RowWorld:
    async def accept(principal: Any, key: str, path: str, payload: bytes, build: Any) -> Any:
        return await build(sweep.uow(), None)

    async def no_live_run(uow: Any) -> None:
        if await uow.job_runs.live_draft_run() is not None:
            from app.core.errors import LimitError

            raise LimitError("bulk draft runs per tenant")

    monkeypatch.setattr(resume, "_accept", accept)
    monkeypatch.setattr(resume, "_no_live_run", no_live_run)
    return sweep


async def test_retry_failed_requeues_only_failed_rows(retry: RowWorld) -> None:
    retry.expanded = products(3)
    await run(retry)
    a, b, c = retry.rows()
    await end(retry, a.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    await end(retry, b.job_run_id, "succeeded")  # type: ignore[arg-type]
    await end(retry, c.job_run_id, "failed", "BUDGET_EXCEEDED")  # type: ignore[arg-type]
    await _with_driver(retry)
    body = await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    assert body["item_count"] == 2 and body["batch_id"] == str(BATCH)
    assert [retry.s.rows[i].state for i in (a.id, b.id, c.id)] == ["queued", "drafted", "queued"]
    await run(retry)
    assert retry.s.rows[b.id].state == "drafted"
    sent = [g.product_id for g in retry.sends[-1][1]]
    assert sent == [a.product_id, c.product_id]  # the drafted row was not sent again


async def test_retry_failed_settles_a_stale_drafting_row_first(retry: RowWorld) -> None:
    """A row whose generation failed while its hook did not run (an older image) is reconciled
    before the retry, so it is retried now instead of reading `drafting` forever."""
    retry.expanded = products(1)
    await run(retry)
    [row] = retry.rows()
    retry.end_job(row.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    assert retry.s.rows[row.id].state == "drafting"  # no hook ran
    await _with_driver(retry)
    body = await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    assert body["item_count"] == 1 and retry.s.rows[row.id].state == "queued"


async def test_retry_failed_with_nothing_to_retry_is_409(retry: RowWorld) -> None:
    retry.expanded = products(1)
    await run(retry)
    await draft_all(retry)
    await _with_driver(retry)
    with pytest.raises(ConflictError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")


async def test_retry_failed_on_an_old_batch_is_409(retry: RowWorld) -> None:
    await _with_driver(retry, marker=False)
    with pytest.raises(ConflictError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")


async def test_retry_failed_while_a_run_is_live_is_429(retry: RowWorld) -> None:
    from app.core.errors import LimitError

    retry.expanded = products(1)
    await run(retry)
    [row] = retry.rows()
    await end(retry, row.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    await _with_driver(retry, status="running")
    with pytest.raises(LimitError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    assert retry.s.rows[row.id].state == "failed"


async def test_retry_failed_with_no_allowance_left_keeps_the_failed_rows(
    retry: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.budget import BudgetExceededError

    retry.expanded = products(1)
    await run(retry)
    [row] = retry.rows()
    await end(retry, row.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    await _with_driver(retry)

    async def none_left(*_a: Any) -> tuple[int, str]:
        return 0, "budget"

    monkeypatch.setattr("app.services.bulk_draft.budget.chunk_allowance", none_left)
    with pytest.raises(BudgetExceededError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    assert retry.s.rows[row.id].state == "failed"


# ---- the reaper's retry sweep ----


async def test_the_reaper_pass_resumes_each_due_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.repositories import batch_items
    from app.workers import periodic

    other = uuid.uuid4()

    @asynccontextmanager
    async def platform_scope() -> Any:
        yield object()

    async def due_batches(session: Any, now: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
        return [(TENANT, BATCH), (TENANT, other)]

    async def resume_due(tenant: uuid.UUID, batch: uuid.UUID) -> str:
        return "started" if batch == BATCH else "busy"

    monkeypatch.setattr(periodic, "platform_scope", platform_scope)
    monkeypatch.setattr(batch_items, "due_batches", due_batches)
    monkeypatch.setattr(resume, "resume_due", resume_due)
    result = periodic.ReapResult()
    await periodic._resume_bulk_retries(result)
    assert result.bulk_retries == {"started": 1, "busy": 1}


async def test_a_failed_sweep_read_is_logged_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.workers import periodic

    @asynccontextmanager
    async def platform_scope() -> Any:
        raise OSError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(periodic, "platform_scope", platform_scope)
    result = periodic.ReapResult()
    await periodic._resume_bulk_retries(result)
    assert result.bulk_retries == {}


# ---- review fixes: reconcile cost, adopt scope, sweep scope, result totals ----


def ctx_with(**extra: Any) -> JobContext:
    return JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "req", {**PAYLOAD, **extra}, 1)


async def test_reconcile_reads_job_states_in_one_set_read_and_loads_only_stale_jobs(
    world: RowWorld,
) -> None:
    world.expanded = products(300)
    await run(world)
    [stale] = [r for r in world.rows() if r.position == 7]
    world.end_job(stale.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    world.job_reads = world.live_reads = 0
    assert await ledger.reconcile(TENANT, BATCH) == 1
    assert world.live_reads == 1  # 300 job ids, one read
    assert world.job_reads == 1  # only the stale row's job is loaded
    assert world.s.rows[stale.id].state == "failed"
    assert world.states().count("drafting") == 299  # live rows are left to their hooks


async def test_reconcile_settles_at_most_its_cap_per_pass_and_the_driver_drains_all(
    world: RowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.expanded = products(5)
    await run(world)
    for row in world.rows():
        world.end_job(row.job_run_id, "succeeded")  # type: ignore[arg-type]
    assert await ledger.reconcile(TENANT, BATCH, limit=2) == 2
    assert world.states().count("drafting") == 3
    monkeypatch.setattr(ledger, "RECONCILE_CAP", 2)
    assert await ledger.reconcile_all(TENANT, BATCH) == 3
    assert world.states() == ["drafted"] * 5


async def test_the_adopt_takes_this_batchs_generation_not_a_later_v1_one(
    world: RowWorld,
) -> None:
    from tests.support.bulk_rows_fakes import Job

    world.expanded = products(1)
    [item] = world.expanded
    listing = uuid.uuid4()
    mine = Job(uuid.uuid4(), TENANT, listing, BATCH, "old-image", status="succeeded")
    v1 = Job(uuid.uuid4(), TENANT, listing, None, "v1-generate", status="running")
    for job in (mine, v1):
        world.s.jobs[job.id] = job
        world.s.order.append(job.id)
    world.s.listings[(item.product_id, "amazon")] = ListingFacts(
        listing, "generating", False, False
    )
    await run(world)
    assert not world.sends
    [row] = world.rows()
    assert row.job_run_id == mine.id and row.state == "drafted"


async def test_the_hook_settles_only_a_row_of_the_jobs_own_batch(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    job = world.end_job(row.job_run_id, "succeeded")  # type: ignore[arg-type]
    job.batch_id = uuid.uuid4()  # a job of another batch never settles this row
    await hooks.on_row_terminal(Session(world), job)  # type: ignore[arg-type]
    assert world.s.rows[row.id].state == "drafting"


async def test_archived_styles_are_skipped_rows_and_every_run_reports_the_same_totals(
    world: RowWorld,
) -> None:
    world.expanded = products(3)
    world.archived = [products(5)[4]]
    first = await run(world)
    assert world.rows()[-1].position == 3 and world.rows()[-1].skip_reason == "archived"
    assert first.result["skipped"] == {"archived": 1}
    again = await run(world, attempt=2)  # the worker's retry of the same job
    assert again.result["skipped"] == {"archived": 1} and again.result["sent"] == 3
    a, b, c = (r for r in world.rows() if r.state == "drafting")
    await end(world, a.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    await end(world, b.job_run_id, "cancelled")  # type: ignore[arg-type]
    past(world)
    swept: Any = await run_rows(ctx_with(retries_only=True), OPERATOR, BATCH, ["amazon"])
    # the cancelled row's reason is on the row only, never in the driver's closed keys
    assert swept.result["skipped"] == {"archived": 1}
    assert world.s.rows[c.id].state == "drafting"


async def test_a_sweep_run_sends_only_due_retries_and_reports_the_carried_stop(
    world: RowWorld,
) -> None:
    world.expanded = products(3)
    world.allowances = [(1, None)]
    first = await run(world)  # the budget lets one row through
    assert first.result["not_sent"] == 2
    [sent] = [r for r in world.rows() if r.state == "drafting"]
    await end(world, sent.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    past(world)
    swept: Any = await run_rows(
        ctx_with(retries_only=True, carried_stopped_reason="budget"), OPERATOR, BATCH, ["amazon"]
    )
    assert [g.product_id for g in world.sends[-1][1]] == [sent.product_id]
    assert world.states().count("queued") == 2  # the stopped rows wait for the seller
    assert swept.result["not_sent"] == 2 and swept.result["stopped_reason"] == "budget"
    assert swept.status == "partial"
    counts = await world.items_repo()(None, TENANT).counts(BATCH)
    assert counts.unsent == 2


async def test_without_unsent_rows_no_stop_is_reported(world: RowWorld) -> None:
    world.expanded = products(1)
    await run(world)
    [row] = world.rows()
    await end(world, row.job_run_id, "failed", "MODEL_UNAVAILABLE")  # type: ignore[arg-type]
    past(world)
    swept: Any = await run_rows(
        ctx_with(retries_only=True, carried_stopped_reason="budget"), OPERATOR, BATCH, ["amazon"]
    )
    assert swept.result["not_sent"] == 0 and swept.result["stopped_reason"] is None


async def test_the_sweep_driver_is_retries_only_and_carries_the_last_stop(
    sweep: RowWorld,
) -> None:
    await _one_retry_due(sweep)
    last = await _with_driver(sweep)
    last.result_json = {"stopped_reason": "ai_paused", "not_sent": 2}
    other = uuid.uuid4()
    last.created_by = other  # retry-failed by another user started the last run
    assert await resume.resume_due(TENANT, BATCH) == "started"
    new = sweep.s.jobs[sweep.s.order[-1]]
    assert new.payload_json["retries_only"] is True
    assert new.payload_json["carried_stopped_reason"] == "ai_paused"
    assert new.created_by == other


async def test_the_sweep_falls_back_to_the_requester_and_never_waits_for_the_lock(
    sweep: RowWorld,
) -> None:
    row = await _one_retry_due(sweep)
    last = await _with_driver(sweep)
    last.created_by = None
    sweep.lock_free = False
    assert await resume.resume_due(TENANT, BATCH) == "busy"
    assert sweep.s.rows[row].next_attempt_at is not None  # tried again next pass
    sweep.lock_free = True
    assert await resume.resume_due(TENANT, BATCH) == "started"
    assert sweep.s.jobs[sweep.s.order[-1]].created_by == USER


async def test_retry_failed_does_no_reconcile_work_before_its_checks(retry: RowWorld) -> None:
    from app.core.errors import LimitError

    retry.expanded = products(1)
    await run(retry)
    await _with_driver(retry, status="running")
    retry.drafting_reads = 0
    with pytest.raises(LimitError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    await _with_driver(retry, marker=False)
    with pytest.raises(ConflictError):
        await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    assert retry.drafting_reads == 0


async def test_retry_failed_does_not_carry_a_stop(retry: RowWorld) -> None:
    retry.expanded = products(1)
    await run(retry)
    [row] = retry.rows()
    await end(retry, row.job_run_id, "failed", "GENERATION_FAILED")  # type: ignore[arg-type]
    last = await _with_driver(retry)
    last.result_json = {"stopped_reason": "budget"}
    await resume.accept_retry_failed(OPERATOR, "k", "/p", BATCH, b"")
    new = retry.s.jobs[retry.s.order[-1]]
    assert "retries_only" not in new.payload_json
    assert "carried_stopped_reason" not in new.payload_json
