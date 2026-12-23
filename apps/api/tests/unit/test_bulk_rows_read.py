"""Week 1 item 5 (DOC:304-305): the per-row reads of a bulk draft run (`bulk_draft.read`): the
summary on the batch read, the failed-rows view, the CSV (formula-safe) and the wire models."""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.batches import BatchEnvelope, BatchItemsOut, FailedItemPage
from app.core.errors import InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.batch_items import ItemCounts
from app.services.bulk_draft import read

TENANT = uuid.UUID(int=0xA)
BATCH = uuid.UUID(int=0xC)
OPERATOR = Principal(uuid.UUID(int=0xB), TENANT, "operator", "op@acme.test", "jti")
T = datetime(2026, 12, 8, 10, tzinfo=UTC)


def counts(cost: str = "0", pending: bool = False, **by: Any) -> ItemCounts:
    base = dict.fromkeys(("queued", "drafting", "drafted", "failed", "skipped"), 0)
    base.update(by)
    waiting = base["queued"] if pending else 0
    return ItemCounts(by_state=base, cost_usd=Decimal(cost), retry_waiting=waiting)


def test_a_batch_with_no_rows_has_no_summary() -> None:
    assert read.items_view(BATCH, counts(), driver_live=False) is None


def test_the_summary_reads_partial_and_cost_per_drafted() -> None:
    view = read.items_view(
        BATCH, counts("0.912", drafted=177, failed=20, skipped=3), driver_live=False
    )
    assert view is not None
    assert view["outcome"] == "partial" and view["needs_attention"] == 20
    assert view["cost_usd_per_drafted"] == Decimal("0.005153")
    model = BatchItemsOut.model_validate(view)
    dumped = model.model_dump(mode="json")
    assert dumped["cost_usd"] == "0.912" and dumped["cost_usd_per_drafted"] == "0.005153"
    assert dumped["retry_url"] == f"/api/v1/batches/{BATCH}/retry-failed"


def test_the_summary_counts_the_drafted_rows_that_are_blocked() -> None:
    view = read.items_view(BATCH, counts(drafted=200), driver_live=False, drafted_blocked=33)
    assert view is not None
    # `drafted`, `needs_attention` and the outcome keep their meaning
    assert (view["drafted_blocked"], view["counts"]["drafted"]) == (33, 200)
    assert (view["needs_attention"], view["outcome"]) == (0, "succeeded")
    assert BatchItemsOut.model_validate(view).drafted_blocked == 33
    del view["drafted_blocked"]
    assert BatchItemsOut.model_validate(view).drafted_blocked == 0


def test_no_drafted_row_has_no_cost_per_drafted() -> None:
    view = read.items_view(BATCH, counts("0.01", failed=2), driver_live=False)
    assert view is not None and view["cost_usd_per_drafted"] is None
    assert view["outcome"] == "failed"


@pytest.mark.parametrize(
    ("live", "pending", "by", "expected"),
    [
        (True, False, {"queued": 3}, "running"),
        (False, True, {"queued": 1, "drafted": 1}, "running"),
        (False, False, {"queued": 1, "drafted": 1}, "stopped"),
        (False, False, {"drafted": 2, "skipped": 1}, "succeeded"),
        # some rows failed while others were skipped (already drafted): partial, not failed
        (False, False, {"failed": 20, "skipped": 180}, "partial"),
        (False, False, {"failed": 3}, "failed"),
    ],
)
def test_the_summary_outcome(live: bool, pending: bool, by: dict[str, Any], expected: str) -> None:
    view = read.items_view(BATCH, counts(pending=pending, **by), driver_live=live)
    assert view is not None and view["outcome"] == expected


def test_the_envelope_takes_the_summary_and_an_older_batch_without_it() -> None:
    envelope = {
        "batch_id": BATCH, "kind": "generate", "item_count": 3, "import_id": None,
        "counts_by_state": dict.fromkeys(read.COUNT_STATES, 0), "driver": None,
        "created_at": T,
    }  # fmt: skip
    assert BatchEnvelope.model_validate(envelope).items is None
    summary = read.items_view(BATCH, counts(drafted=3), driver_live=False)
    assert BatchEnvelope.model_validate({**envelope, "items": summary}).items is not None


def item(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(), "position": 3, "product_id": uuid.uuid4(), "marketplace": "amazon",
        "listing_id": None, "error_code": "GENERATION_FAILED", "retryable": False,
        "message": None, "attempts": 1, "cost_usd": Decimal("0.0041"), "finished_at": T,
        "created_at": T,
    }  # fmt: skip
    base.update(kw)
    return SimpleNamespace(**base)


def test_a_failed_row_reads_its_reason_and_next_step() -> None:
    view = read.failed_view(item(), "KURTA-1")
    assert view["reason"] == "Kuinn could not write a listing from this product's data."
    assert view["next_step"].startswith("Check the product's facts")
    stored = read.failed_view(item(message="Drafting failed.", retryable=None), None)
    assert stored["reason"] == "Drafting failed." and stored["retryable"] is False
    page = FailedItemPage.model_validate(
        {"data": [view], "page": {"next_cursor": None, "has_more": False, "limit": 50}}
    )
    assert page.model_dump(mode="json")["data"][0]["cost_usd"] == "0.0041"


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        ("=HYPERLINK(1)", "'=HYPERLINK(1)"),
        ("+1", "'+1"),
        ("-2", "'-2"),
        ("@SUM", "'@SUM"),
        ("\tx", "'\tx"),
        ("KURTA-1", "KURTA-1"),
        (None, ""),
        (7, "7"),
        (True, "true"),
        (False, "false"),
    ],
)
def test_csv_cells_are_formula_safe(value: object, cell: str) -> None:
    assert read._cell(value) == cell


class Items:
    def __init__(self, rows: Sequence[tuple[Any, str | None]], positions: dict[uuid.UUID, int]):
        self.rows, self.positions, self.calls = rows, positions, 0

    async def failed_rows(self, batch_id: Any, *, after: int, limit: int) -> list[Any]:
        self.calls += 1
        return [r for r in self.rows if r[0].position > after][:limit]

    async def position_of(self, batch_id: Any, item_id: uuid.UUID) -> int | None:
        return self.positions.get(item_id)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"batch": True, "items": Items([], {})}

    @asynccontextmanager
    async def tenant_uow(tenant: Any) -> Any:
        async def get_by_id(_id: Any) -> Any:
            return object() if state["batch"] else None

        yield SimpleNamespace(session=None, batches=SimpleNamespace(get_by_id=get_by_id))

    monkeypatch.setattr(read, "tenant_uow", tenant_uow)
    monkeypatch.setattr(read, "BatchItemRepository", lambda *_a: state["items"])
    return state


async def test_failed_page_pages_after_the_cursor_row(world: dict[str, Any]) -> None:
    rows = [(item(position=p), f"S{p}") for p in (1, 4, 9)]
    world["items"] = Items(rows, {rows[0][0].id: 1})
    first = await read.failed_page(OPERATOR, BATCH, after_id=None, limit=2)
    assert [r["position"] for r in first.rows] == [1, 4] and first.has_more
    assert first.last_id == rows[1][0].id
    rest = await read.failed_page(OPERATOR, BATCH, after_id=rows[0][0].id, limit=2)
    assert [r["position"] for r in rest.rows] == [4, 9] and not rest.has_more


async def test_a_cursor_from_another_batch_is_422(world: dict[str, Any]) -> None:
    with pytest.raises(InputError):
        await read.failed_page(OPERATOR, BATCH, after_id=uuid.uuid4(), limit=2)


async def test_a_missing_batch_is_404(world: dict[str, Any]) -> None:
    world["batch"] = False
    with pytest.raises(NotFoundError):
        await read.failed_page(OPERATOR, BATCH, after_id=None, limit=2)
    with pytest.raises(NotFoundError):
        await read.failed_csv(OPERATOR, BATCH)


async def test_the_csv_holds_every_failed_row(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "CSV_PAGE", 2)
    rows = [(item(position=p), "=X" if p == 0 else f"S{p}") for p in range(5)]
    world["items"] = Items(rows, {})
    body = (await read.failed_csv(OPERATOR, BATCH)).decode("utf-8")
    assert body.endswith("\r\n")
    parsed = list(csv.reader(io.StringIO(body)))
    assert tuple(parsed[0]) == read.CSV_HEADER
    assert [r[0] for r in parsed[1:]] == ["0", "1", "2", "3", "4"]
    assert parsed[1][1] == "'=X"
    assert parsed[1][read.CSV_HEADER.index("retryable")] == "false"
    assert world["items"].calls == 3


def test_unsent_rows_are_queued_rows_without_a_retry_time() -> None:
    c = ItemCounts(
        by_state={"queued": 5, "drafting": 0, "drafted": 1, "failed": 0, "skipped": 0},
        cost_usd=Decimal(0),
        retry_waiting=2,
    )
    assert c.unsent == 3 and c.retry_pending


# ---- the stale-row repair on the batch read (DATABASE.md Appendix C, Rollback) ----


@pytest.mark.parametrize(
    ("drafting", "driver_live", "jobs", "expected"),
    [
        (2, False, {}, True),
        (2, False, {"succeeded": 4, "failed": 1}, True),
        (0, False, {}, False),
        (2, True, {}, False),
        (2, False, {"running": 1}, False),
        (2, False, {"waiting": 1}, False),
        (2, False, {"queued": 1}, False),
    ],
)
def test_rows_are_stale_only_when_nothing_of_the_batch_is_live(
    drafting: int, driver_live: bool, jobs: dict[str, int], expected: bool
) -> None:
    assert read.stale_rows(counts(drafting=drafting), jobs, driver_live) is expected


class Reads:
    """`_read_batch` on a script: each call answers the next (body, stale) pair."""

    def __init__(self, answers: list[tuple[dict[str, Any], bool]]) -> None:
        self.answers, self.calls = answers, 0

    async def __call__(self, principal: Any, batch_id: Any) -> tuple[dict[str, Any], bool]:
        self.calls += 1
        return self.answers.pop(0)


async def test_a_stale_read_reconciles_then_reads_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.bulk_draft import ledger

    reads = Reads([({"v": 1}, True), ({"v": 2}, False)])
    seen: list[Any] = []

    async def reconcile(tenant: Any, batch: Any) -> int:
        seen.append((tenant, batch))
        return 2

    monkeypatch.setattr(read, "_read_batch", reads)
    monkeypatch.setattr(ledger, "reconcile", reconcile)
    assert await read.read_batch(OPERATOR, BATCH) == {"v": 2}
    assert seen == [(TENANT, BATCH)] and reads.calls == 2


async def test_a_fresh_read_never_reconciles(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.bulk_draft import ledger

    async def reconcile(tenant: Any, batch: Any) -> int:
        raise AssertionError("no repair on a fresh read")

    monkeypatch.setattr(read, "_read_batch", Reads([({"v": 1}, False)]))
    monkeypatch.setattr(ledger, "reconcile", reconcile)
    assert await read.read_batch(OPERATOR, BATCH) == {"v": 1}


async def test_a_failed_repair_still_answers_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.bulk_draft import ledger

    async def reconcile(tenant: Any, batch: Any) -> int:
        raise OSError("lock timeout")

    reads = Reads([({"v": 1}, True)])
    monkeypatch.setattr(read, "_read_batch", reads)
    monkeypatch.setattr(ledger, "reconcile", reconcile)
    assert await read.read_batch(OPERATOR, BATCH) == {"v": 1} and reads.calls == 1
