"""In-memory fakes for the per-row bulk draft run (Week 1 item 5): `batch_items` rows, the batch's
jobs and listings, `request_generation` and the units of work.

`RowWorld.install(monkeypatch)` patches `ledger`, `hooks`, `driver` and `resume`. A unit of work
snapshots the world on entry and restores it when its body raises, so a failure mid-chunk (a
worker killed, a lost connection) leaves exactly what a rolled-back transaction would. A row
move is fenced on the state it leaves, as the real UPDATEs are.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import DomainError
from app.repositories.batch_items import ItemCounts
from app.repositories.listings import ListingFacts
from app.services.bulk_draft import budget as draft_budget
from app.services.bulk_draft import driver, hooks, ledger, resume
from app.services.bulk_draft.items import DraftItem
from app.services.generation import ItemAccepted, ItemRefused

TENANT = uuid.UUID(int=0xA)
USER = uuid.UUID(int=0xB)
BATCH = uuid.UUID(int=0xC)
END = frozenset({"drafted", "failed", "skipped"})


def products(n: int, market: str = "amazon") -> list[DraftItem]:
    return sorted(DraftItem(uuid.UUID(int=1000 + k), market) for k in range(n))


@dataclass
class Row:
    id: uuid.UUID
    batch_id: uuid.UUID
    position: int
    product_id: uuid.UUID
    marketplace: str
    state: str = "queued"
    skip_reason: str | None = None
    error_code: str | None = None
    retryable: bool | None = None
    message: str | None = None
    listing_id: uuid.UUID | None = None
    job_run_id: uuid.UUID | None = None
    attempts: int = 0
    next_attempt_at: datetime | None = None
    cost_usd: Decimal = Decimal(0)
    finished_at: datetime | None = None

    def check(self) -> None:
        """The 0046 CHECKs the fakes can break."""
        assert (self.state == "skipped") == (self.skip_reason is not None), self
        assert self.state != "failed" or self.error_code is not None, self
        assert self.retryable is None or self.error_code is not None, self
        assert self.state != "drafting" or self.attempts >= 1, self
        assert self.next_attempt_at is None or self.state == "queued", self
        assert (self.finished_at is not None) == (self.state in END), self
        assert self.cost_usd >= 0, self


@dataclass
class Job:
    id: uuid.UUID
    tenant_id: uuid.UUID
    listing_id: uuid.UUID | None
    batch_id: uuid.UUID | None
    key: str
    status: str = "queued"
    error_code: str | None = None
    kind: str = "listing_generate"
    entity_type: str = "listing"
    payload_json: dict[str, Any] = field(default_factory=dict)
    created_by: uuid.UUID | None = USER
    entity_id: uuid.UUID | None = None
    error_report_json: dict[str, Any] | None = None
    result_json: dict[str, Any] | None = None


@dataclass
class State:
    rows: dict[uuid.UUID, Row] = field(default_factory=dict)
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    order: list[uuid.UUID] = field(default_factory=list)  # jobs in queue order
    listings: dict[tuple[uuid.UUID, str], ListingFacts] = field(default_factory=dict)
    costs: dict[uuid.UUID, Decimal] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)


class RowWorld:
    def __init__(self) -> None:
        self.s = State()
        self.allowances: list[tuple[int, str | None]] = []
        self.refuse: dict[uuid.UUID, DomainError] = {}
        self.crash_on_send: int | None = None  # raise on the n-th request_generation call
        self.crash_with: BaseException = ConnectionError("worker killed")
        self.sends: list[tuple[str, list[Any]]] = []
        self.calls = 0
        self.fence = True
        self.rollbacks = 0
        self.job_reads = 0
        self.live_reads = 0
        self.drafting_reads = 0
        self.expanded: list[DraftItem] = []
        self.archived: list[DraftItem] = []
        self.lock_free = True  # the tenant import lock (the sweep's try)

    # ---- helpers ----

    def rows(self) -> list[Row]:
        out = sorted(self.s.rows.values(), key=lambda r: r.position)
        for row in out:
            row.check()
        return out

    def states(self) -> list[str]:
        return [r.state for r in self.rows()]

    def end_job(
        self,
        job_id: uuid.UUID,
        status: str,
        code: str | None = None,
        retryable: bool | None = None,
    ) -> Job:
        job = self.s.jobs[job_id]
        job.status, job.error_code = status, code
        if code is not None:
            job.error_report_json = {"error_code": code, "retryable": retryable is not False}
        pair = next(p for p, f in self.s.listings.items() if f.listing_id == job.listing_id)
        drafted = status in ("succeeded", "partial")
        assert job.listing_id is not None
        self.s.listings[pair] = ListingFacts(
            job.listing_id, "needs_review" if drafted else "failed", False, False
        )
        return job

    def drafted_listings(self) -> list[uuid.UUID]:
        """Every listing a generation drafted, once per successful job."""
        return [j.listing_id for j in self.s.jobs.values() if j.status == "succeeded"]  # type: ignore[misc]

    # ---- the fakes ----

    def items_repo(self) -> type:
        world = self

        class FakeItems:
            def __init__(self, session: Any, tenant: uuid.UUID) -> None:
                assert tenant == TENANT

            async def has_items(self, batch_id: uuid.UUID) -> bool:
                return any(r.batch_id == batch_id for r in world.s.rows.values())

            async def add_many(
                self,
                batch_id: uuid.UUID,
                items: Sequence[tuple[int, uuid.UUID, str]],
                *,
                skip_reason: str | None = None,
                now: datetime | None = None,
            ) -> int:
                assert (skip_reason is None) == (now is None)
                taken = {(r.product_id, r.marketplace) for r in world.s.rows.values()}
                positions = {r.position for r in world.s.rows.values()}
                n = 0
                for pos, product, market in items:
                    if (product, market) in taken or pos in positions:
                        continue
                    row = Row(uuid.uuid4(), batch_id, pos, product, market)
                    if skip_reason is not None:
                        row.state, row.skip_reason, row.finished_at = "skipped", skip_reason, now
                    world.s.rows[row.id] = row
                    n += 1
                return n

            async def due(
                self, batch_id: uuid.UUID, now: datetime, *, retries_only: bool = False
            ) -> list[Row]:
                return [
                    copy.copy(r)
                    for r in world.rows()
                    if r.batch_id == batch_id
                    and r.state == "queued"
                    and (
                        (r.next_attempt_at is not None and r.next_attempt_at <= now)
                        if retries_only
                        else (r.next_attempt_at is None or r.next_attempt_at <= now)
                    )
                ]

            async def lock_queued(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Row]:
                return {
                    i: copy.copy(world.s.rows[i])
                    for i in ids
                    if i in world.s.rows and world.s.rows[i].state == "queued"
                }

            async def claim(
                self, item_id: uuid.UUID, job_id: uuid.UUID, listing: uuid.UUID
            ) -> bool:
                row = world.s.rows[item_id]
                if row.state != "queued":
                    return False
                row.state, row.job_run_id, row.listing_id = "drafting", job_id, listing
                row.attempts += 1
                row.next_attempt_at = row.error_code = row.retryable = row.message = None
                return True

            async def skip(
                self, item_id: uuid.UUID, reason: str, now: datetime, listing: Any = None
            ) -> bool:
                row = world.s.rows[item_id]
                if row.state != "queued":
                    return False
                row.state, row.skip_reason, row.finished_at = "skipped", reason, now
                row.next_attempt_at = None
                if listing is not None:
                    row.listing_id = listing
                return True

            async def park(self, batch_id: uuid.UUID, ids: Any = None) -> int:
                n = 0
                for row in world.s.rows.values():
                    due = row.state == "queued" and row.next_attempt_at is not None
                    if due and (ids is None or row.id in ids):
                        row.next_attempt_at = None
                        n += 1
                return n

            async def for_job(self, job_id: uuid.UUID, batch_id: uuid.UUID | None) -> Row | None:
                for row in world.rows():
                    if (
                        row.job_run_id == job_id
                        and row.batch_id == batch_id
                        and row.state == "drafting"
                    ):
                        return copy.copy(row)
                return None

            async def drafting_jobs(self, batch_id: uuid.UUID) -> list[tuple[uuid.UUID, Any]]:
                world.drafting_reads += 1
                return [
                    (r.id, r.job_run_id)
                    for r in world.rows()
                    if r.batch_id == batch_id and r.state == "drafting" and r.job_run_id
                ]

            async def batch_job_for(
                self, batch_id: uuid.UUID, listing_id: uuid.UUID
            ) -> uuid.UUID | None:
                found = [
                    i
                    for i in world.s.order
                    if world.s.jobs[i].batch_id == batch_id
                    and world.s.jobs[i].listing_id == listing_id
                    and world.s.jobs[i].kind == "listing_generate"
                ]
                return found[-1] if found else None

            async def skip_counts(self, batch_id: uuid.UUID) -> dict[str, int]:
                out: dict[str, int] = {}
                for r in world.rows():
                    if r.batch_id == batch_id and r.state == "skipped" and r.skip_reason:
                        out[r.skip_reason] = out.get(r.skip_reason, 0) + 1
                return out

            async def finish(self, item_id: uuid.UUID, job_id: uuid.UUID, **kw: Any) -> bool:
                row = world.s.rows[item_id]
                if row.state != "drafting" or row.job_run_id != job_id:
                    return False
                state = kw["state"]
                row.state = state
                row.error_code = kw.get("error_code")
                row.retryable = kw.get("retryable")
                row.message = kw.get("message")
                row.skip_reason = kw.get("skip_reason")
                row.next_attempt_at = kw.get("next_attempt_at")
                row.finished_at = None if state == "queued" else kw["now"]
                row.cost_usd += kw["cost_usd"]
                return True

            async def drafting(self, batch_id: uuid.UUID) -> list[Row]:
                return [copy.copy(r) for r in world.rows() if r.state == "drafting"]

            async def job_cost(self, job_id: uuid.UUID) -> Decimal:
                return world.s.costs.get(job_id, Decimal(0))

            async def requeue_failed(self, batch_id: uuid.UUID) -> int:
                n = 0
                for row in world.s.rows.values():
                    if row.state == "failed":
                        row.state, row.finished_at, row.next_attempt_at = "queued", None, None
                        n += 1
                return n

            async def counts(self, batch_id: uuid.UUID) -> ItemCounts:
                by = dict.fromkeys(("queued", "drafting", "drafted", "failed", "skipped"), 0)
                for row in world.s.rows.values():
                    by[row.state] += 1
                return ItemCounts(
                    by_state=by,
                    cost_usd=sum((r.cost_usd for r in world.s.rows.values()), Decimal(0)),
                    retry_waiting=sum(
                        1
                        for r in world.s.rows.values()
                        if r.state == "queued" and r.next_attempt_at is not None
                    ),
                )

        return FakeItems

    def uow(self) -> Any:
        world = self

        class Jobs:
            async def lock_generate_enqueue(self) -> None:
                return None

            async def sent_in_batch(self, batch_id: uuid.UUID) -> set[uuid.UUID]:
                return {
                    j.listing_id  # type: ignore[misc]
                    for j in world.s.jobs.values()
                    if j.batch_id == batch_id and j.kind == "listing_generate"
                }

            async def set_result(self, job: Any, attempt: int, result: dict[str, Any]) -> bool:
                world.s.results.append(result)
                return world.fence

            async def get_by_id(self, job_id: uuid.UUID) -> Job | None:
                world.job_reads += 1
                return world.s.jobs.get(job_id)

            async def live_among(self, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
                world.live_reads += 1
                return {
                    i
                    for i in ids
                    if i in world.s.jobs and world.s.jobs[i].status in ("queued", "running")
                }

            async def latest_for_entity(self, entity_type: str, entity_id: uuid.UUID) -> Any:
                drivers = [
                    world.s.jobs[i]
                    for i in world.s.order
                    if world.s.jobs[i].entity_type == entity_type
                    and world.s.jobs[i].entity_id == entity_id
                ]
                return drivers[-1] if drivers else None

            async def live_draft_run(self) -> Any:
                for i in world.s.order:
                    job = world.s.jobs[i]
                    if job.entity_type == "import_draft" and job.status in ("queued", "running"):
                        return job
                return None

            async def enqueue(self, spec: Any) -> Any:
                job = Job(
                    uuid.uuid4(), TENANT, None, None, "", kind=spec.kind.value,
                    entity_type=spec.entity_type, payload_json=dict(spec.payload),
                    created_by=spec.created_by, entity_id=spec.entity_id,
                )  # fmt: skip
                world.s.jobs[job.id] = job
                world.s.order.append(job.id)
                return SimpleNamespace(job=job, created=True)

        class Listings:
            async def lock_pairs(self, pairs: Any) -> dict[Any, ListingFacts]:
                return {p: world.s.listings[p] for p in pairs if p in world.s.listings}

            async def latest_generate_job_id(self, listing_id: uuid.UUID) -> uuid.UUID | None:
                found = [
                    i
                    for i in world.s.order
                    if world.s.jobs[i].listing_id == listing_id
                    and world.s.jobs[i].kind == "listing_generate"
                ]
                return found[-1] if found else None

        class Batches:
            async def get_by_id(self, batch_id: uuid.UUID) -> Any:
                return SimpleNamespace(id=batch_id, kind="generate", created_by_user_id=USER)

        return SimpleNamespace(
            session=SimpleNamespace(), job_runs=Jobs(), listings=Listings(), batches=Batches()
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self
        fake_items = self.items_repo()

        @asynccontextmanager
        async def tenant_uow(tenant: Any, *, user_id: Any = None) -> AsyncIterator[Any]:
            saved = copy.deepcopy(world.s)
            try:
                yield world.uow()
            except BaseException:
                world.s = saved
                world.rollbacks += 1
                raise

        async def chunk_allowance(tenant: Any, now: Any) -> tuple[int, str | None]:
            return world.allowances.pop(0) if world.allowances else (10_000, None)

        async def request_generation(
            uow: Any, actor: Any, key: str, gen: list[Any], *, wait: bool, batch_id: Any
        ) -> list[Any]:
            assert gen and wait is True and batch_id == BATCH
            world.calls += 1
            if world.crash_on_send == world.calls:
                raise world.crash_with
            world.sends.append((key, list(gen)))
            out: list[Any] = []
            for item in gen:
                if item.product_id in world.refuse:
                    out.append(ItemRefused(world.refuse[item.product_id]))
                    continue
                pair = (item.product_id, str(item.marketplace))
                facts = world.s.listings.get(pair)
                listing = facts.listing_id if facts is not None else uuid.uuid4()
                job_key = f"{key}:{listing}"
                assert all(j.key != job_key for j in world.s.jobs.values()), "a job key reused"
                job = Job(uuid.uuid4(), TENANT, listing, batch_id, job_key)
                world.s.jobs[job.id] = job
                world.s.order.append(job.id)
                world.s.listings[pair] = ListingFacts(listing, "generating", False, False)
                out.append(ItemAccepted(job_id=job.id, listing_id=listing))
            return out

        async def promote(jobs: Any) -> list[Any]:
            return []

        async def run_items(ctx: Any, payload: Any, markets: Any) -> Any:
            from collections import Counter

            return list(world.expanded), Counter()

        async def run_expand(ctx: Any, payload: Any, markets: Any) -> Any:
            return list(world.expanded), list(world.archived)

        monkeypatch.setattr(draft_budget, "chunk_allowance", chunk_allowance)
        for module in (ledger, hooks, driver, resume):
            if hasattr(module, "tenant_uow"):
                monkeypatch.setattr(module, "tenant_uow", tenant_uow)
            if hasattr(module, "BatchItemRepository"):
                monkeypatch.setattr(module, "BatchItemRepository", fake_items)
        monkeypatch.setattr(driver, "request_generation", request_generation)
        monkeypatch.setattr(driver, "promote", promote)
        monkeypatch.setattr(driver, "_items", run_items)
        monkeypatch.setattr(ledger, "_expand", run_expand)

        class Listings:
            def __init__(self, session: Any, tenant: Any) -> None:
                pass

            async def latest_generate_job_id(self, listing_id: uuid.UUID) -> uuid.UUID | None:
                found: uuid.UUID | None = await world.uow().listings.latest_generate_job_id(
                    listing_id
                )
                return found

        monkeypatch.setattr(hooks, "ListingRepository", Listings)


def now() -> datetime:
    return datetime.now(UTC)
