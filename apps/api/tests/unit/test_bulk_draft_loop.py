"""v2-2 T20 (AC3, AC4; B2-B4, B7, B14): the bulk draft chunk loop, with fakes for the units of
work, the repositories, `request_generation`, `promote` and the allowance."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from app.core.errors import ConflictError, DomainError, InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.listings import ListingFacts
from app.services.bulk_draft import budget as draft_budget
from app.services.bulk_draft import driver
from app.services.bulk_draft.driver import Tally, drive, refusal_bucket, run_draft
from app.services.bulk_draft.items import DraftItem
from app.services.generation import ItemAccepted, ItemRefused
from app.services.imports.runner import StaleAttempt
from app.workers.errors import RetryableJobError
from app.workers.registry import JobContext, Outcome
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from sqlalchemy.exc import DBAPIError, IntegrityError

TENANT = uuid.uuid4()
USER = uuid.uuid4()
BATCH = uuid.uuid4()
OPERATOR = Principal(USER, TENANT, "operator", "op@acme.test", "job:x")
CTX = JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "req", {}, attempt=1)


def items(n: int, market: str = "amazon") -> list[DraftItem]:
    return sorted(DraftItem(uuid.UUID(int=k + 1), market) for k in range(n))


class World:
    def __init__(self) -> None:
        self.allowances: list[int] = []
        self.stop: str | None = None
        self.listings: dict[tuple[uuid.UUID, str], ListingFacts] = {}
        self.sent: set[uuid.UUID] = set()
        self.sent_requests: list[list[Any]] = []
        self.refuse: dict[uuid.UUID, Exception] = {}
        self.results: list[dict[str, Any]] = []
        self.fence = True
        self.uow_users: list[uuid.UUID | None] = []
        self.rollbacks = 0
        self.promotes = 0
        self.fail_with: Exception | None = None

    def allowance(self) -> tuple[int, str | None]:
        if self.stop is not None:
            return 0, self.stop
        if self.allowances:
            return self.allowances.pop(0), None
        return 10_000, None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def chunk_allowance(tenant: Any, now: Any) -> tuple[int, str | None]:
        return w.allowance()

    class _Jobs:
        async def lock_generate_enqueue(self) -> None:
            return None

        async def sent_in_batch(self, batch: Any) -> set[uuid.UUID]:
            return set(w.sent)

        async def set_result(self, job: Any, attempt: int, result: dict[str, Any]) -> bool:
            w.results.append(result)
            return w.fence

    class _Listings:
        async def statuses_for_pairs(self, pairs: Any) -> dict[Any, ListingFacts]:
            return {p: w.listings[p] for p in pairs if p in w.listings}

        async def lock_pairs(self, pairs: Any) -> dict[Any, ListingFacts]:
            if w.fail_with is not None:
                raise w.fail_with
            return {p: w.listings[p] for p in pairs if p in w.listings}

    @asynccontextmanager
    async def tenant_uow(tenant: Any, *, user_id: Any = None) -> Any:
        w.uow_users.append(user_id)
        try:
            yield SimpleNamespace(job_runs=_Jobs(), listings=_Listings())
        except BaseException:
            w.rollbacks += 1
            raise

    async def request_generation(
        uow: Any, actor: Any, key: str, gen: list[Any], *, wait: bool, batch_id: Any
    ) -> list[Any]:
        assert gen, "request_generation refuses an empty list"
        assert key == f"bulk-draft:{BATCH}" and wait is True and batch_id == BATCH
        w.sent_requests.append(list(gen))
        out: list[Any] = []
        for item in gen:
            if item.product_id in w.refuse:
                out.append(ItemRefused(w.refuse[item.product_id]))  # type: ignore[arg-type]
                continue
            listing = uuid.uuid4()
            w.sent.add(listing)
            out.append(ItemAccepted(job_id=uuid.uuid4(), listing_id=listing))
        return out

    async def promote(jobs: Any) -> list[Any]:
        w.promotes += 1
        return []

    monkeypatch.setattr(draft_budget, "chunk_allowance", chunk_allowance)
    monkeypatch.setattr(driver, "tenant_uow", tenant_uow)
    monkeypatch.setattr(driver, "request_generation", request_generation)
    monkeypatch.setattr(driver, "promote", promote)
    return w


async def test_450_items_unlimited(world: World) -> None:
    tally = await drive(CTX, OPERATOR, BATCH, items(450))
    assert tally.sent_now == 450 and tally.not_sent == 0 and tally.stopped_reason is None
    assert [r["progress_pct"] for r in world.results] == [20, 40, 60, 80, 100]
    assert [len(r) for r in world.sent_requests] == [100, 100, 100, 100, 50]
    assert world.results[-1]["sent"] == 450


async def test_allowance_120_stops_at_the_wall(world: World) -> None:
    world.allowances = [100, 20]
    tally = await drive(CTX, OPERATOR, BATCH, items(450))
    assert tally.sent_now == 120 and tally.not_sent == 330
    assert tally.stopped_reason == "budget"
    assert [len(r) for r in world.sent_requests] == [100, 20]


async def test_a_refusal_before_a_chunk_counts_the_rest_unsent(world: World) -> None:
    world.allowances = [100]
    calls = 0

    def allowance() -> tuple[int, str | None]:
        nonlocal calls
        calls += 1
        return (100, None) if calls == 1 else (0, "ai_paused")

    world.allowance = allowance  # type: ignore[method-assign]
    tally = await drive(CTX, OPERATOR, BATCH, items(250))
    assert (tally.sent_now, tally.not_sent, tally.stopped_reason) == (100, 150, "ai_paused")


async def test_an_item_already_sent_is_not_resent(world: World) -> None:
    run = items(3)
    done = uuid.uuid4()
    world.listings[(run[0].product_id, "amazon")] = ListingFacts(done, "generating", False, False)
    world.sent.add(done)
    tally = await drive(CTX, OPERATOR, BATCH, run)
    [sent] = world.sent_requests
    assert [g.product_id for g in sent] == [run[1].product_id, run[2].product_id]
    assert not tally.skipped  # silently skipped, not `busy`


@pytest.mark.parametrize(
    ("error", "bucket"),
    [
        (ConflictError(ErrorCode.LISTING_BUSY, "listings"), "busy"),
        (ConflictError(ErrorCode.LISTING_PAUSED, "paused"), "not_draftable"),
        (ConflictError(ErrorCode.LISTING_ARCHIVED, "archived"), "not_draftable"),
        (ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listings"), "not_draftable"),
        (InputError(ErrorCode.VALIDATION_FAILED, "category"), "no_category"),
        (InputError(ErrorCode.VALIDATION_FAILED, "product_id"), "not_draftable"),
        (NotFoundError("product_id"), "not_draftable"),
    ],
)
def test_bucket_table(error: DomainError, bucket: str) -> None:
    assert refusal_bucket(error) == bucket


async def test_refusals_land_in_their_buckets(world: World) -> None:
    run = items(2)
    world.refuse[run[0].product_id] = InputError(ErrorCode.VALIDATION_FAILED, "category")
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert tally.skipped == {"no_category": 1} and tally.sent_now == 1


async def test_a_lost_fence_raises_and_rolls_back(world: World) -> None:
    world.fence = False
    with pytest.raises(StaleAttempt):
        await drive(CTX, OPERATOR, BATCH, items(5))
    assert world.rollbacks == 1


async def test_chunks_run_in_the_requesters_unit_of_work(world: World) -> None:
    await drive(CTX, OPERATOR, BATCH, items(150))
    # the sent-set read first is a plain tenant read; each chunk runs as the requester
    assert world.uow_users == [None, USER, USER]


async def test_empty_send_lists_skip_generation_but_write_progress(world: World) -> None:
    """5c: a chunk fully sent, and a chunk where every item is skipped: no `request_generation`,
    no `promote`, progress still written, and the loop goes on."""
    run = items(200)
    for item in run[:100]:
        listing = uuid.uuid4()
        world.listings[(item.product_id, "amazon")] = ListingFacts(
            listing, "generating", False, False
        )
        world.sent.add(listing)
    for item in run[100:]:
        world.listings[(item.product_id, "amazon")] = ListingFacts(
            uuid.uuid4(), "validated", False, False
        )
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert world.sent_requests == [] and world.promotes == 0
    assert [r["progress_pct"] for r in world.results] == [50, 100]
    assert tally.skipped == {"not_draftable": 100}


def _db_lost() -> DBAPIError:
    return DBAPIError("SELECT 1", {}, Exception("gone"), connection_invalidated=True)


class _Lost(psycopg.OperationalError):
    sqlstate = "08006"


@pytest.mark.parametrize(
    "error", [_db_lost(), _Lost("lost"), OSError("reset"), TimeoutError()], ids=str
)
async def test_transient_errors_retry(world: World, error: Exception) -> None:
    world.fail_with = error
    with pytest.raises(RetryableJobError) as caught:
        await drive(CTX, OPERATOR, BATCH, items(3))
    assert caught.value.code is ErrorCode.INTERNAL_ERROR


@pytest.mark.parametrize(
    "error", [IntegrityError("INSERT", {}, Exception("dup")), ValueError("bug")], ids=str
)
async def test_other_errors_are_not_retried(world: World, error: Exception) -> None:
    world.fail_with = error
    with pytest.raises(type(error)):
        await drive(CTX, OPERATOR, BATCH, items(3))


async def test_failed_is_forced_and_validated_is_not(world: World) -> None:
    run = items(2)
    world.listings[(run[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "failed", False, False
    )
    world.listings[(run[1].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "validated", False, False
    )
    tally = await drive(CTX, OPERATOR, BATCH, run)
    [sent] = world.sent_requests
    assert [(g.product_id, g.force_regenerate) for g in sent] == [(run[0].product_id, True)]
    assert tally.skipped == {"not_draftable": 1}


async def test_a_role_without_regenerate_skips_failed(world: World) -> None:
    run = items(1)
    world.listings[(run[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "failed", False, False
    )
    # no role in the matrix holds `listing:generate` without `listing:regenerate` today
    no_regen = Principal(USER, TENANT, "ghost", "g@acme.test", "job:x")  # type: ignore[arg-type]
    tally = await drive(CTX, no_regen, BATCH, run)
    assert tally.skipped == {"no_permission": 1} and world.sent_requests == []


def test_result_has_no_import_id_and_stays_small() -> None:
    tally = Tally(sent_now=20_000, not_sent=0)
    tally.skipped.update(dict.fromkeys(
        ["variant_style_taken", "archived", "not_draftable", "busy", "no_category",
         "no_template", "category_off", "no_permission"], 20_000))  # fmt: skip
    result = tally.result(BATCH, 100, 20_000)
    assert "import_id" not in result
    assert len(json.dumps(result).encode()) < 4096


# ---- fix round 1 (F32, F33; AC3, AC5; B3, B14): a retried attempt at the budget wall ----
# A retried attempt (a transient error, a killed worker, a staff requeue) walks the same list
# from chunk 0; the earlier attempt's sends sit in the tenant's budget, so the first allowance can
# be 0. Before the fix the run reported `sent` plus `not_sent` above the item count, progress 0
# and `partial`. Moved from the round's repro r1 tester.


def _already_sent(w: World, run: list[DraftItem]) -> None:
    """An earlier attempt sent `run`: each listing exists (now `generating`) and carries a
    `listing_generate` job of this batch."""
    for item in run:
        listing = uuid.uuid4()
        w.listings[(item.product_id, item.marketplace)] = ListingFacts(
            listing, "generating", False, False
        )
        w.sent.add(listing)


async def test_resume_at_the_wall_does_not_count_sent_items_as_not_sent(world: World) -> None:
    run = items(300)
    _already_sent(world, run[:200])  # attempt 1 sent chunks 0 and 1, then the worker died
    world.stop = "budget"  # attempt 2: those 200 now price the brand to the wall
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert (tally.not_sent, tally.stopped_reason) == (100, "budget")
    assert world.sent_requests == []


async def test_chunks_sent_whole_ask_no_allowance(world: World) -> None:
    run = items(250)
    _already_sent(world, run)
    world.stop = "budget"  # no room at all
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert (tally.not_sent, tally.stopped_reason) == (0, None)
    assert world.sent_requests == []
    assert [r["progress_pct"] for r in world.results] == [33, 66, 100]


async def test_a_cut_counts_only_the_unsent_rest(world: World) -> None:
    run = items(300)
    _already_sent(world, run[200:])  # an earlier attempt sent the last chunk
    world.allowances = [10_000, 50]
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert tally.sent_now == 150
    assert (tally.not_sent, tally.stopped_reason) == (50, "budget")


def _ctx() -> JobContext:
    return JobContext(
        CTX.job_run_id,
        CTX.tenant_id,
        CTX.kind,
        CTX.request_id,
        {"op": "import_draft", "batch_id": str(BATCH), "marketplaces": ["amazon"]},
        attempt=2,
    )


@pytest.fixture
def wired(world: World, monkeypatch: pytest.MonkeyPatch) -> list[DraftItem]:
    """`run_draft` over the loop fakes: an `import_draft` job of `BATCH` whose requester is
    `OPERATOR`, over 250 items."""
    run = items(250)

    class _Job:
        entity_type = "import_draft"
        entity_id = BATCH
        tenant_id = CTX.tenant_id
        created_by = OPERATOR.user_id

    async def get_by_id(_job_id: Any) -> Any:
        return _Job()

    async def actor_for(*_a: Any) -> Any:
        return OPERATOR

    async def run_items(*_a: Any) -> Any:
        return run, Counter()

    fake_uow: Any = vars(driver)["tenant_uow"]  # the loop fakes' unit of work

    @asynccontextmanager
    async def uow(tenant: Any, *, user_id: Any = None) -> Any:
        async with fake_uow(tenant, user_id=user_id) as inner:
            inner.job_runs.get_by_id = get_by_id
            yield inner

    monkeypatch.setattr(driver, "tenant_uow", uow)
    monkeypatch.setattr(driver, "actor_for", actor_for)
    monkeypatch.setattr(driver, "_items", run_items)
    monkeypatch.setattr(driver, "get_settings", lambda: None)
    monkeypatch.setattr(driver, "v2_feature_on", lambda *_a: True)
    return run


async def test_resume_after_every_item_was_sent_settles_succeeded(
    world: World, wired: list[DraftItem]
) -> None:
    """Attempt 1 committed every chunk and died before the job settled; attempt 2 finds no
    room. The run settles `succeeded`, not `partial` with every item `not_sent`."""
    _already_sent(world, wired)
    world.stop = "budget"
    outcome = await run_draft(_ctx())
    result = outcome.result or {}
    assert (result["sent"], result["not_sent"], result["progress_pct"]) == (250, 0, 100)
    assert outcome.status == "succeeded", (outcome.status, result)


async def test_not_sent_is_capped_at_the_items_the_batch_has_not_sent(
    world: World, wired: list[DraftItem], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slip in the loop's counting cannot report a fully sent run `partial`."""
    _already_sent(world, wired)

    async def over_count(*_a: Any) -> Tally:
        return Tally(not_sent=len(wired), stopped_reason="budget")

    monkeypatch.setattr(driver, "drive", over_count)
    outcome: Outcome = await run_draft(_ctx())
    result = outcome.result or {}
    assert (result["sent"], result["not_sent"]) == (250, 0)
    assert outcome.status == "succeeded"


# Round 2 (F34-F36): a resumed attempt at the wall must sort a not-whole chunk before it stops.
# An item an earlier attempt skipped is never in the sent set, so its chunk is not sent whole;
# the stop may count as `not_sent` only an item `_pick` would send. Moved from repro r2 tester.


async def test_attempt_one_settles_succeeded_with_one_skip(
    world: World, wired: list[DraftItem]
) -> None:
    """Control: the batch on its first attempt (room for every send)."""
    world.listings[(wired[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "validated", False, False
    )
    outcome = await run_draft(_ctx())
    result = outcome.result or {}
    assert outcome.status == "succeeded", result
    assert (result["sent"], result["not_sent"], result["skipped"]) == (
        249,
        0,
        {"not_draftable": 1},
    )


@pytest.mark.parametrize("stop", ["budget", "ai_paused"])
async def test_resume_at_the_wall_sorts_a_skipped_item_before_stopping(
    world: World, wired: list[DraftItem], stop: str
) -> None:
    """Attempt 1 sent 249 items and skipped one (`validated`), then died before settling. At
    the wall attempt 2 gives the answer attempt 1 would have given."""
    world.listings[(wired[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "validated", False, False
    )
    _already_sent(world, wired[1:])
    world.stop = stop
    outcome = await run_draft(_ctx())
    result = outcome.result or {}
    assert outcome.status == "succeeded", (outcome.status, result)
    assert (result["sent"], result["not_sent"], result["skipped"]) == (
        249,
        0,
        {"not_draftable": 1},
    ), result
    assert (result["progress_pct"], result["stopped_reason"]) == (100, None)
    assert world.sent_requests == []


async def test_a_stop_counts_only_items_it_would_send(world: World) -> None:
    """At the wall, a chunk of published items and one fresh item: the published ones are
    `skipped`, only the fresh one is `not_sent`, and the stop keeps its reason."""
    run = items(100)
    for item in run[:99]:
        world.listings[(item.product_id, "amazon")] = ListingFacts(
            uuid.uuid4(), "published", False, False
        )
    world.stop = "ai_paused"
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert (tally.not_sent, tally.stopped_reason) == (1, "ai_paused")
    assert tally.skipped == Counter({"not_draftable": 99})
    assert world.sent_requests == []


async def test_a_no_room_chunk_with_nothing_to_send_does_not_stop_the_run(
    world: World,
) -> None:
    """Round 3: a resumed attempt finds no room for chunk 1, which holds only sent and skipped
    items, then room for chunk 2. Chunk 1 is not a stop: chunk 2 is sent and the run reports no
    stop reason."""
    run = items(200)
    world.listings[(run[0].product_id, "amazon")] = ListingFacts(
        uuid.uuid4(), "published", False, False
    )
    _already_sent(world, run[1:100])
    world.allowances = [0, 100]
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert (tally.sent_now, tally.not_sent, tally.stopped_reason) == (100, 0, None)
    assert tally.skipped == Counter({"not_draftable": 1})
    assert [len(r) for r in world.sent_requests] == [100]
    assert [r["progress_pct"] for r in world.results] == [50, 100]
