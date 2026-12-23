"""0046: the fix hooks treat a `validated` fix (it passed its safety checks and waits for review)
as an open, drafted fix: approval and rejection move it, and a newer current version supersedes
it (DESIGN 2.5). Nothing writes `validated` yet; the hooks must not strand one when it comes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.services.listing_health import fixes


class _Fixes:
    def __init__(self, fix: Any) -> None:
        self.fix = fix
        self.events: list[str] = []
        self.moves: list[dict[str, Any]] = []

    async def by_after_version(self, version_id: uuid.UUID) -> Any:
        return self.fix if version_id == self.fix.after_version_id else None

    async def open_for_listing(self, listing_id: uuid.UUID, **_: Any) -> Any:
        return self.fix if listing_id == self.fix.listing_id else None

    async def add_event(self, *_a: Any, reason_code: str, **_k: Any) -> None:
        self.events.append(reason_code)

    async def move(self, fix_id: uuid.UUID, *, from_states: list[str], to: str, at: Any) -> bool:
        self.moves.append({"from_states": from_states, "to": to})
        return self.fix.state in from_states


def _world() -> tuple[Any, _Fixes]:
    fix = SimpleNamespace(
        id=uuid.uuid4(), listing_id=uuid.uuid4(), after_version_id=uuid.uuid4(), state="validated"
    )
    store = _Fixes(fix)
    return SimpleNamespace(optimization_versions=store, fix_events=store), store


async def test_a_validated_fix_is_approved() -> None:
    uow, store = _world()
    assert await fixes.on_approved(uow, store.fix.listing_id, store.fix.after_version_id)
    assert store.moves[-1]["to"] == "approved"


async def test_a_validated_fix_is_rejected() -> None:
    uow, store = _world()
    assert await fixes.on_rejected(uow, store.fix.listing_id, store.fix.after_version_id)
    assert store.moves[-1]["to"] == "rejected"


async def test_a_newer_current_version_supersedes_a_validated_fix() -> None:
    uow, store = _world()
    listing = SimpleNamespace(
        id=store.fix.listing_id, current_version_id=uuid.uuid4(), published_version_id=None
    )
    await fixes.reconcile(uow, listing)
    assert store.moves == [{"from_states": ["proposed", "validated", "approved"], "to": "rejected"}]
    assert store.events == ["superseded"]
