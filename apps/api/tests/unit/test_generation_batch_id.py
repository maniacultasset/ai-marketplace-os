"""v2-2 T14 (AC3): `batch_id` is additive on the generation path. The default writes no batch
(every V1 caller unchanged); a given id reaches the job on the generate and the regenerate path."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from app.core.rbac import Principal
from app.services import generation
from app.services.generation import GenerateItem, enqueue_generate
from mkos_schemas.enums import Marketplace

PRINCIPAL = Principal(uuid.uuid4(), uuid.uuid4(), "operator", "op@acme.test", "jti")
BATCH = uuid.uuid4()


@dataclass
class _Enqueued:
    created: bool = True
    job: Any = field(default_factory=lambda: type("J", (), {"id": uuid.uuid4()})())


class _JobRuns:
    def __init__(self) -> None:
        self.specs: list[Any] = []

    async def enqueue(self, spec: Any) -> _Enqueued:
        self.specs.append(spec)
        return _Enqueued()


class _Uow:
    def __init__(self) -> None:
        self.job_runs = _JobRuns()


async def test_default_writes_no_batch() -> None:
    uow = _Uow()
    await enqueue_generate(uow, PRINCIPAL, "k", uuid.uuid4(), None)  # type: ignore[arg-type]
    assert uow.job_runs.specs[0].batch_id is None


async def test_given_batch_reaches_the_job() -> None:
    uow = _Uow()
    await enqueue_generate(uow, PRINCIPAL, "k", uuid.uuid4(), None, batch_id=BATCH)  # type: ignore[arg-type]
    assert uow.job_runs.specs[0].batch_id == BATCH


class _Session:
    def begin_nested(self) -> Any:
        class _Nested:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Nested()


@pytest.mark.parametrize("batch", [None, BATCH])
async def test_request_generation_passes_the_batch_on_both_paths(
    monkeypatch: pytest.MonkeyPatch, batch: uuid.UUID | None
) -> None:
    """The generate path (`_generate_one` → `enqueue_generate`) and the regenerate path
    (`_regenerate_locked` → `enqueue_generate`) both forward the id."""
    seen: list[tuple[str, uuid.UUID | None]] = []

    async def enqueue(*args: Any, batch_id: uuid.UUID | None = None, **kw: Any) -> uuid.UUID:
        seen.append(("enqueue", batch_id))
        return uuid.uuid4()

    class _Listing:
        def __init__(self, status: str) -> None:
            self.id = uuid.uuid4()
            self.product_id = uuid.uuid4()
            self.status = status
            self.category = "kurta"
            self.paused_at = None
            self.archived_at = None
            self.current_version_id = uuid.uuid4()

    class _Product:
        id = uuid.uuid4()
        parent_product_id = None
        archived_at = None
        category = "kurta"

    listings = iter([_Listing("created"), _Listing("failed")])

    class _Repo:
        async def get_by_id(self, _id: Any) -> Any:
            return _Product()

        async def current(self, *_: Any) -> Any:
            return object()

        async def get_by_pair_for_update(self, *_: Any) -> Any:
            return next(listings)

        async def move(self, *_: Any, **__: Any) -> None:
            return None

        async def insert_regenerate_requested(self, *_: Any) -> None:
            return None

        async def write(self, **_: Any) -> None:
            return None

    repo = _Repo()

    class _FullUow:
        session = _Session()
        products = repo
        templates = repo
        listings = repo
        review_decisions = repo
        audit = repo

    judged: list[str] = []

    async def queue(*_: Any) -> int:
        judged.append("queue")
        return 0

    async def judge(*_: Any) -> None:
        judged.append("judge")

    monkeypatch.setattr(generation, "enqueue_generate", enqueue)
    monkeypatch.setattr(generation, "queue_photo_matches", queue)
    monkeypatch.setattr(generation, "refuse_open_clash", judge)
    items = [
        GenerateItem(product_id=uuid.uuid4(), marketplace=Marketplace.AMAZON),
        GenerateItem(
            product_id=uuid.uuid4(), marketplace=Marketplace.AMAZON, force_regenerate=True
        ),
    ]
    results = await generation.request_generation(
        _FullUow(), PRINCIPAL, "k", items, batch_id=batch  # type: ignore[arg-type]
    )
    assert all(isinstance(r, generation.ItemAccepted) for r in results), results
    assert seen == [("enqueue", batch), ("enqueue", batch)]
    # the photo checks are queued once, before any item; a bulk item is never refused on a clash
    # (its job ends on it, so its row says why)
    assert judged == (["queue", "judge", "judge"] if batch is None else ["queue"])
