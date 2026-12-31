"""SI11 T7 (CP-D16): the `listing_status_sync` terminal hook routes by body; a dry run never
counts a poll, a status read still does, and both then enqueue a pending check."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import get_settings
from app.services import issue_questions, job_hooks, remote_preview
from app.services import status_sync_outcome as sso
from app.services.status_sync import GONE_RECHECK


def _job(op: str | None) -> Any:
    payload: dict[str, Any] = {"v": 1, "listing_id": str(uuid.uuid4())}
    if op is not None:
        payload["op"] = op
    return SimpleNamespace(
        kind="listing_status_sync",
        status="dead_letter",
        payload_json=payload,
        listing_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
    )


@pytest.mark.parametrize(
    ("op", "polls", "previews"), [(None, 1, 0), ("sync", 1, 0), ("preview", 0, 1)]
)
async def test_hook_routes_by_op(
    monkeypatch: pytest.MonkeyPatch, op: str | None, polls: int, previews: int
) -> None:
    calls: dict[str, int] = {"poll": 0, "preview": 0, "pending": 0, "settled": 0}

    async def poll(session: Any, job: Any, outcome: Any) -> None:
        calls["poll"] += 1

    async def preview(session: Any, job: Any, outcome: Any) -> None:
        calls["preview"] += 1

    async def pending(session: Any, job: Any) -> None:
        calls["pending"] += 1

    async def settled(uow: Any, listing_id: Any) -> None:
        assert calls["pending"] == 1  # it is the last step
        calls["settled"] += 1

    monkeypatch.setattr(issue_questions, "close_settled_questions", settled)
    monkeypatch.setattr(sso, "count_failed_poll", poll)
    monkeypatch.setattr(remote_preview, "on_terminal", preview)
    monkeypatch.setattr(remote_preview, "enqueue_pending", pending)
    await job_hooks.on_sync_terminal(object(), _job(op), None)
    assert calls == {"poll": polls, "preview": previews, "pending": 1, "settled": 1}


# ---- V2 week 2, T40: a watched read only looks ----


@pytest.mark.parametrize(
    ("result", "resolved"),
    [({"skus": 1}, 1), ({"skus": 1, "watch": True}, 0), ({"skipped": True}, 1), (None, 1)],
)
async def test_a_watched_read_runs_no_resolution(
    monkeypatch: pytest.MonkeyPatch, result: Any, resolved: int
) -> None:
    """The money and "never send" guard: the resolution step can start a paid fix or an automatic
    resend. A check that waited behind the read (`enqueue_pending`) still gets its own job."""
    calls = {"read": 0, "pending": 0}

    async def read(session: Any, job: Any) -> None:
        calls["read"] += 1

    async def pending(session: Any, job: Any) -> None:
        calls["pending"] += 1

    async def settled(uow: Any, listing_id: Any) -> None:
        return None

    monkeypatch.setattr(issue_questions, "close_settled_questions", settled)
    monkeypatch.setattr(job_hooks, "_read_entry", read)
    monkeypatch.setattr(remote_preview, "enqueue_pending", pending)
    job = _job(None)
    job.status, job.result_json = "succeeded", result
    await job_hooks.on_sync_terminal(object(), job, None)
    assert calls == {"read": resolved, "pending": 1}


class _Slots:
    def __init__(self, **listing: Any) -> None:
        base: dict[str, Any] = {
            "id": uuid.uuid4(),
            "status": "blocked",
            "status_reason": "marketplace_action_required",
            "live_confirmed_at": datetime(2026, 12, 1, tzinfo=UTC),
            "paused_at": None,
            "archived_at": None,
            "next_sync_at": None,
            "live_version_id": None,
            "published_version_id": None,
        }
        self.listing = SimpleNamespace(**{**base, **listing})
        self.writes: list[dict[str, Any]] = []

    async def get_for_update(self, listing_id: Any) -> Any:
        return self.listing

    async def set_columns(self, listing_id: Any, **values: Any) -> bool:
        self.writes.append(values)
        return True


@pytest.mark.parametrize(
    ("switch", "listing", "writes"),
    [
        ("on", {}, 1),
        ("on", {"status": "needs_review", "status_reason": None}, 1),
        ("off", {}, 0),  # with the snapshots off nothing is watched
        ("on", {"live_confirmed_at": None}, 0),
        ("on", {"next_sync_at": datetime(2026, 12, 28, tzinfo=UTC)}, 0),
        ("on", {"status": "publishing"}, 0),
    ],
)
async def test_a_failed_watched_read_is_tried_again_the_next_day(
    monkeypatch: pytest.MonkeyPatch, switch: str, listing: dict[str, Any], writes: int
) -> None:
    slots = _Slots(**listing)
    monkeypatch.setattr(sso, "repositories_on", lambda *_: SimpleNamespace(listings=slots))
    settings = get_settings().model_copy(update={"listing_health_enabled": switch})
    monkeypatch.setattr(sso, "get_settings", lambda: settings, raising=False)
    await sso.count_failed_poll(object(), _job(None), None)
    assert len(slots.writes) == writes
    for values in slots.writes:
        assert set(values) == {"next_sync_at"}  # no poll count, no status move
        assert timedelta(hours=24) <= values["next_sync_at"].offset < timedelta(hours=25)


# ---- a live listing that waits for its second look ----


def _family(*states: str) -> Any:
    class _Items:
        async def for_listing(self, listing_id: Any) -> list[Any]:
            return [SimpleNamespace(item_role="child", marketplace_state=s) for s in states]

    return _Items()


@pytest.mark.parametrize(
    ("status", "state", "items", "resolved"),
    [
        ("published", "live", ("removed",), 0),
        ("published", "partially_live", ("removed", "rejected"), 0),
        ("published", "partially_live", ("removed", "live"), 1),
        ("published", "live", ("live",), 1),
        ("blocked", "removed", ("removed",), 1),  # the second miss: as before
    ],
)
async def test_a_first_miss_starts_no_resolution(
    monkeypatch: pytest.MonkeyPatch, status: str, state: str, items: tuple[str, ...], resolved: int
) -> None:
    from app.repositories import uow as uow_module
    from app.services.resolution import run

    calls = 0

    async def resolve(*args: Any, **kw: Any) -> None:
        nonlocal calls
        calls += 1

    listing = SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        status_reason="marketplace_action_required" if status == "blocked" else None,
        marketplace_state=state,
    )

    class _Listings:
        async def get(self, listing_id: Any) -> Any:
            return listing

    monkeypatch.setattr(run, "resolve", resolve)
    monkeypatch.setattr(
        uow_module,
        "repositories_on",
        lambda *_: SimpleNamespace(listings=_Listings(), listing_items=_family(*items)),
    )
    await job_hooks._read_entry(object(), _job(None))
    assert calls == resolved


@pytest.mark.parametrize(
    ("items", "gap"), [(("removed",), GONE_RECHECK), (("live",), timedelta(hours=24))]
)
async def test_a_failed_second_look_is_tried_again_after_the_same_gap(
    monkeypatch: pytest.MonkeyPatch, items: tuple[str, ...], gap: timedelta
) -> None:
    """A read that failed is no answer: nothing is counted, and the real answer comes soon."""
    slots = _Slots(status="published", status_reason=None, marketplace_state="live")
    monkeypatch.setattr(
        sso,
        "repositories_on",
        lambda *_: SimpleNamespace(listings=slots, listing_items=_family(*items)),
    )
    await sso.count_failed_poll(object(), _job(None), None)
    (values,) = slots.writes
    assert set(values) == {"next_sync_at"}
    assert gap <= values["next_sync_at"].offset < gap + timedelta(hours=1)
