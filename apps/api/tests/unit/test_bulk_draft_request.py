"""v2-2 T16 (AC1; D2, B6): the bulk draft request's step order, with fakes.

The admission read runs before any unit of work; a refusal (or nothing to draft) raises inside
the idempotent handler, so nothing is written and no body is stored; the driver payload names the
batch and the source, never an item list."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import ConflictError, LimitError, NotFoundError
from app.core.rbac import Principal
from app.repositories.listings import ListingFacts
from app.repositories.products import ProductFacts
from app.services import budget
from app.services.budget import BudgetExceededError
from app.services.bulk_draft import request

PRINCIPAL = Principal(uuid.uuid4(), uuid.uuid4(), "operator", "op@acme.test", "jti")
IMPORT = uuid.uuid4()
PRODUCTS = [uuid.UUID(int=n) for n in range(1, 4)]


class World:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.specs: list[Any] = []
        self.batches: list[tuple[Any, ...]] = []
        self.live_run: object | None = None
        self.import_job_status = "succeeded"
        self.listing_status: str | None = None
        self.facts = [ProductFacts(p, None, None, "kurta") for p in PRODUCTS]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def admit(tenant: uuid.UUID, now: Any) -> None:
        w.events.append("admit")
        return None

    async def idempotent(
        p: Any, key: str, method: str, path: str, payload: bytes, handler: Any
    ) -> Any:
        w.events.append("uow")
        return await handler(object())

    class _Imports:
        def __init__(self, *_: Any) -> None:
            pass

        async def lock_tenant_imports(self) -> None:
            w.events.append("lock")

        async def get(self, import_id: uuid.UUID) -> Any:
            return (
                SimpleNamespace(id=import_id, job_id=uuid.uuid4()) if import_id == IMPORT else None
            )

    class _Jobs:
        async def get_by_id(self, _id: Any) -> Any:
            return SimpleNamespace(status=w.import_job_status)

        async def live_draft_run(self) -> Any:
            return w.live_run

        async def enqueue(self, spec: Any) -> Any:
            w.specs.append(spec)
            return SimpleNamespace(job=SimpleNamespace(id=uuid.uuid4()))

    class _Products:
        async def draft_facts_for_import(self, _id: Any) -> list[ProductFacts]:
            return w.facts

        async def draft_facts_for_ids(self, ids: Any) -> list[ProductFacts]:
            return [f for f in w.facts if f.id in set(ids)]

    class _Listings:
        async def statuses_for_pairs(self, pairs: Any) -> dict[Any, ListingFacts]:
            if w.listing_status is None:
                return {}
            return {p: ListingFacts(uuid.uuid4(), w.listing_status, False, False) for p in pairs}

    class _Batches:
        async def insert(self, *args: Any, **kw: Any) -> Any:
            w.batches.append((args, kw))
            return SimpleNamespace(id=uuid.uuid4())

    uow = SimpleNamespace(
        job_runs=_Jobs(), products=_Products(), listings=_Listings(), batches=_Batches()
    )
    monkeypatch.setattr(budget, "admit", admit)
    monkeypatch.setattr(request, "idempotent", idempotent)
    monkeypatch.setattr(request, "ImportRepository", _Imports)
    monkeypatch.setattr(request, "repositories_on", lambda s, t: uow)
    return w


async def draft_import(markets: list[str] | None = None) -> dict[str, Any]:
    return await request.accept_import_draft(
        PRINCIPAL, "k", "/p", IMPORT, markets or ["amazon"], b"{}"
    )


async def test_admission_runs_before_any_unit_of_work(world: World) -> None:
    body = await draft_import(["amazon", "flipkart"])
    assert world.events[:3] == ["admit", "uow", "lock"]
    assert body["item_count"] == 6
    assert body["batch_url"] == f"/api/v1/batches/{body['batch_id']}"
    assert body["poll_url"] == f"/api/v1/jobs/{body['job_id']}"


async def test_driver_payload_has_no_item_list(world: World) -> None:
    await draft_import()
    [spec] = world.specs
    assert spec.entity_type == "import_draft" and spec.kind.value == "bulk_import"
    # Week 1 item 5: the `rows` marker turns per-row state on for every run accepted now
    assert set(spec.payload) == {"op", "batch_id", "marketplaces", "import_id", "rows"}
    assert spec.payload["op"] == "import_draft" and spec.payload["rows"] == 1
    assert str(spec.entity_id) == spec.payload["batch_id"]
    args, kw = world.batches[0]
    assert args[:2] == ("generate", 3) and kw["import_id"] == IMPORT


async def test_a_refusal_writes_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(tenant: uuid.UUID, now: Any) -> str:
        return "tenant"

    monkeypatch.setattr(budget, "admit", refused)
    with pytest.raises(BudgetExceededError):
        await draft_import()
    assert world.batches == [] and world.specs == []


async def test_a_foreign_import_is_not_found(world: World) -> None:
    with pytest.raises(NotFoundError):
        await request.accept_import_draft(PRINCIPAL, "k", "/p", uuid.uuid4(), ["amazon"], b"{}")
    assert world.specs == []


async def test_a_live_import_job_is_409(world: World) -> None:
    world.import_job_status = "running"
    with pytest.raises(ConflictError):
        await draft_import()


async def test_a_live_run_is_429(world: World) -> None:
    world.live_run = object()
    with pytest.raises(LimitError):
        await draft_import()
    assert world.specs == []


@pytest.mark.parametrize("status", ["validated", "generating", "published"])
async def test_nothing_eligible_is_409_and_nothing_written(world: World, status: str) -> None:
    world.listing_status = status
    with pytest.raises(ConflictError):
        await draft_import()
    assert world.batches == [] and world.specs == []


async def test_failed_listings_are_eligible(world: World) -> None:
    world.listing_status = "failed"
    assert (await draft_import())["item_count"] == 3


async def test_selection_with_a_missing_id_is_404(world: World) -> None:
    with pytest.raises(NotFoundError) as caught:
        await request.accept_selection_draft(
            PRINCIPAL, "k", "/p", [PRODUCTS[0], uuid.uuid4()], ["amazon"], b"{}"
        )
    assert caught.value.field == "product_ids" and world.specs == []


async def test_selection_payload_names_the_products(world: World) -> None:
    body = await request.accept_selection_draft(
        PRINCIPAL, "k", "/p", PRODUCTS[:2], ["amazon"], b"{}"
    )
    assert body["item_count"] == 2
    [spec] = world.specs
    assert spec.payload["product_ids"] == [str(p) for p in PRODUCTS[:2]]
    assert world.batches[0][1]["import_id"] is None
    assert world.events[:3] == ["admit", "uow", "lock"]
