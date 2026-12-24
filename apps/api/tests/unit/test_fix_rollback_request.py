"""DOC 2.13: asking for a rollback never moves the fix it names, and neither does its end.

`request_rollback`, `fixes.fix_views` and `verify.on_verify_scan_terminal` on fakes that hold the
fixes by id. The fakes write only through `move`, so an unexpected write shows up in `moves`. The
routes, the locks and the constraint are proved in `tests/integration/test_health_fix_rollback.py`.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.repositories.fix_events import ROLLBACK
from app.repositories.listing_health import OPEN_FIX_STATES, SENT_FIX_STATES
from app.services import generation_context
from app.services import health_fix_requests as requests
from app.services import health_fix_rollback as rollback
from app.services.listing_health import fixes, verify
from app.services.listing_health.fix_rollback import RollbackRefusedError, undone_fix
from mkos_schemas.codes import ErrorCode

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
# a report whose hard gates fail
REPORT: dict[str, Any] = json.loads((FIXTURES / "HealthReport.critical.json").read_text("utf-8"))
GATES: list[str] = list(REPORT["hard_gates"])
AT = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
LISTING = uuid.uuid4()


def _fix(state: str = "verified_live", **over: Any) -> Any:
    ids = ("id", "before_version_id", "after_version_id", "before_scan_id")
    return SimpleNamespace(
        **{**{k: uuid.uuid4() for k in ids}, "listing_id": LISTING, "state": state, **over}
    )


class _Store:
    """The fixes of one listing, and which of them are rollbacks of which version."""

    def __init__(self, *rows: Any, undoes: dict[uuid.UUID, uuid.UUID] | None = None) -> None:
        self.rows = {r.id: r for r in rows}
        self.undoes = undoes or {}
        self.moves: list[tuple[uuid.UUID, str]] = []

    async def get(self, fix_id: uuid.UUID) -> Any:
        return self.rows.get(fix_id)

    async def by_after_version(self, version_id: uuid.UUID) -> Any:
        return next((r for r in self.rows.values() if r.after_version_id == version_id), None)

    async def ids_by_after_version(self, versions: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
        return {
            r.after_version_id: i for i, r in self.rows.items() if r.after_version_id in versions
        }

    async def sent_ids(self, ids: list[uuid.UUID]) -> set[uuid.UUID]:
        return {i for i in ids if self.rows[i].state in SENT_FIX_STATES}

    async def open_for_listing(self, _listing: uuid.UUID, *, for_update: bool = False) -> Any:
        assert for_update
        return next((r for r in self.rows.values() if r.state in OPEN_FIX_STATES), None)

    async def move(self, fix_id: uuid.UUID, *, from_states: Any, to: str, at: Any) -> bool:
        if self.rows[fix_id].state not in from_states:
            return False
        self.moves.append((fix_id, to))
        self.rows[fix_id].state = to
        return True

    async def set_verify_scan(self, fix_id: uuid.UUID, _scan: uuid.UUID) -> bool:
        return bool(self.rows[fix_id].state == "published")

    # fix_events
    async def request_of(self, fix_id: uuid.UUID) -> Any:
        version = self.undoes.get(fix_id)
        return SimpleNamespace(reason_code=ROLLBACK if version else None, version_id=version)

    async def rollbacks_for(self, _listings: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
        return list(self.undoes.items())


# ---- the request ----


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What `request_rollback` hands to `start_fix`, with a valid scan and stored texts."""
    started: list[dict[str, Any]] = []

    async def nothing(*_a: Any) -> None:
        return None

    async def start(*_a: Any) -> Any:
        return uuid.uuid4(), uuid.uuid4()

    async def text(_uow: Any, _listing: Any, _undone: Any, _base: Any) -> Any:
        return (SimpleNamespace(field_path="content.title"),)

    async def start_fix(*_a: Any, **kw: Any) -> Any:
        started.append(kw)
        return {"id": uuid.uuid4()}, SimpleNamespace()

    async def live(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(rollback, "_gate", lambda _l: None)
    monkeypatch.setattr(rollback, "reconcile", nothing)
    monkeypatch.setattr(rollback, "_start", start)
    monkeypatch.setattr(rollback, "live_is_base", live)
    monkeypatch.setattr(rollback, "earlier_text", text)
    monkeypatch.setattr(rollback, "earlier_report", nothing)
    monkeypatch.setattr(rollback, "start_fix", start_fix)
    monkeypatch.setattr(generation_context, "previous_listing", lambda *_a: object())
    return started


async def _request(store: _Store, fix: Any) -> Any:
    async def found(*_a: Any) -> Any:
        return SimpleNamespace(id=LISTING)

    uow: Any = SimpleNamespace(
        optimization_versions=store,
        listings=SimpleNamespace(get_for_update=found),
        listing_versions=SimpleNamespace(get=found),
    )
    return await rollback.request_rollback(
        uow,
        SimpleNamespace(),  # type: ignore[arg-type]
        "k",
        fix.id,
        uuid.uuid4(),
        available=True,
    )


@pytest.mark.parametrize("state", ["verified_live", "verify_failed"])
async def test_a_settled_fix_starts_a_rollback_and_stays_as_it_is(
    asked: list[dict[str, Any]], state: str
) -> None:
    fix = _fix(state)
    store = _Store(fix)
    await _request(store, fix)
    [started] = asked
    assert started["undone"] is fix and started["targets"] == ["content.title"]
    assert (fix.state, store.moves) == (state, [])


async def test_a_fix_still_being_proved_live_refuses_and_keeps_its_proof(
    asked: list[dict[str, Any]],
) -> None:
    """One open fix per listing (`uq_optimization_versions_open` counts `published`): a rollback
    beside it could only start by ending its proof, which a dropped rollback could not give back."""
    fix = _fix("published")
    store = _Store(fix)
    with pytest.raises(RollbackRefusedError) as refused:
        await _request(store, fix)
    assert refused.value.code is ErrorCode.INVALID_STATUS_TRANSITION
    assert refused.value.loc == ("fix", "still_checking")
    assert refused.value.message == rollback.STILL_CHECKING
    assert (fix.state, store.moves, asked) == ("published", [], [])


async def test_a_fix_proved_live_before_the_lock_is_judged_on_what_the_lock_shows(
    asked: list[dict[str, Any]],
) -> None:
    """The proof ended between the first read and the lock: no open fix is left."""
    fix = _fix("published")
    settled = _fix(**{**vars(fix), "state": "verified_live"})
    store = _Store(settled)
    reads = iter([fix])

    async def first_read(_id: uuid.UUID) -> Any:
        return next(reads)

    store.get = first_read  # type: ignore[method-assign,assignment]
    await _request(store, fix)
    assert len(asked) == 1 and store.moves == []


@pytest.mark.parametrize("state", OPEN_FIX_STATES)
async def test_any_other_open_fix_a_waiting_rollback_too_makes_the_listing_busy(
    asked: list[dict[str, Any]], state: str
) -> None:
    fix, other = _fix("verified_live"), _fix(state)
    store = _Store(fix, other, undoes={other.id: fix.after_version_id})
    with pytest.raises(ConflictError) as refused:
        await _request(store, fix)
    assert refused.value.code is ErrorCode.LISTING_BUSY
    assert (other.state, store.moves, asked) == (state, [], [])


@pytest.mark.parametrize("state", ["proposed", "validated", "approved", "rejected"])
async def test_a_fix_that_was_not_sent_has_nothing_to_put_back(
    asked: list[dict[str, Any]], state: str
) -> None:
    fix = _fix(state)
    with pytest.raises(RollbackRefusedError) as refused:
        await _request(_Store(fix), fix)
    assert (refused.value.cause, asked) == ("not_sent", [])


async def test_a_sent_rollback_can_be_rolled_back_itself(asked: list[dict[str, Any]]) -> None:
    fix, back = _fix("verified_live"), _fix("verified_live")
    store = _Store(fix, back, undoes={back.id: fix.after_version_id})
    await _request(store, back)
    [started] = asked
    assert started["undone"] is back  # the rollback, never the fix it undid
    assert store.moves == []


@pytest.mark.parametrize("rejected", [True, False])
async def test_asking_again_after_a_rejected_rollback_starts_from_the_live_text(
    rejected: bool,
) -> None:
    """A rejected version stays the listing's current one, and its own after-scan is the newest
    scan. Its text is the earlier text already, but the fix's text is what is live: that is what
    the next rollback replaces. An edit that waits is no rejected fix, so it is the start."""
    fix = _fix("verified_live")
    back = _fix("rejected", before_version_id=fix.after_version_id)
    current = back.after_version_id if rejected else uuid.uuid4()
    listing = SimpleNamespace(
        id=LISTING, current_version_id=current, published_version_id=fix.after_version_id
    )
    snapshot = SimpleNamespace(listing_id=LISTING, content_digest=b"live")
    draft = SimpleNamespace(
        id=uuid.uuid4(), status="succeeded", report=REPORT, listing_id=LISTING,
        listing_version_id=current, snapshot_id=None,
    )  # fmt: skip
    live = SimpleNamespace(
        **{**vars(draft), "id": uuid.uuid4(), "listing_version_id": None, "snapshot_id": 1}
    )
    scans = {s.id: s for s in (draft, live)}

    async def scan(scan_id: uuid.UUID) -> Any:
        return scans[scan_id]

    async def read(*_a: Any) -> Any:
        return snapshot

    async def no(*_a: Any) -> bool:
        return False

    uow: Any = SimpleNamespace(
        optimization_versions=_Store(fix, back, undoes={back.id: fix.after_version_id}),
        health_scans=SimpleNamespace(get=scan),
        listing_snapshots=SimpleNamespace(get=read, latest_for_listing=read),
        listing_items=SimpleNamespace(),
        listings=SimpleNamespace(import_rooted=no),
    )
    start = fix.after_version_id if rejected else current
    right, wrong = (live, draft) if rejected else (draft, live)
    assert await rollback._fits(uow, listing, right) == start
    assert await rollback._fits(uow, listing, wrong) is None
    assert await rollback._start(uow, listing, right.id) == (start, right.id)
    assert await rollback._start(uow, listing, wrong.id) == (start, None)


@pytest.mark.parametrize("read_live", [True, False])
async def test_a_check_of_our_own_draft_does_not_stand_in_for_the_live_copy(
    read_live: bool,
) -> None:
    """The live copy may have changed on the marketplace since the fix's draft was checked. Only a
    listing whose live copy was never read starts from the check of its published version."""
    fix = _fix("verified_live")
    version = fix.after_version_id
    listing = SimpleNamespace(id=LISTING, current_version_id=version, published_version_id=version)
    draft = SimpleNamespace(
        id=uuid.uuid4(), status="succeeded", report=REPORT, listing_id=LISTING,
        listing_version_id=version, snapshot_id=None,
    )  # fmt: skip

    async def latest(*_a: Any) -> Any:
        return SimpleNamespace(content_digest=b"changed") if read_live else None

    uow: Any = SimpleNamespace(
        optimization_versions=_Store(fix),
        listing_snapshots=SimpleNamespace(latest_for_listing=latest),
    )
    assert await rollback._fits(uow, listing, draft) == (None if read_live else version)


@pytest.mark.parametrize("adopted", [True, False])
@pytest.mark.parametrize("scanned", ["edit", "live"])
async def test_an_edit_that_is_not_published_refuses_with_its_cause(
    monkeypatch: pytest.MonkeyPatch, adopted: bool, scanned: str
) -> None:
    """A rollback would go out with that edit. A new scan never helps: a brought-in listing is
    always scanned live, and a draft scan of a Kuinn listing is a check of the edit itself."""
    fix = _fix("verified_live")
    edit = uuid.uuid4()
    listing = SimpleNamespace(
        id=LISTING, current_version_id=edit, published_version_id=fix.after_version_id
    )
    scan = SimpleNamespace(
        id=uuid.uuid4(), status="succeeded", report=REPORT, listing_id=LISTING,
        listing_version_id=edit if scanned == "edit" else None,
        snapshot_id=None if scanned == "edit" else uuid.uuid4(),
    )  # fmt: skip
    started: list[Any] = []

    async def nothing(*_a: Any) -> None:
        return None

    async def text(*_a: Any) -> Any:  # the edit is of another field
        return (SimpleNamespace(field_path="content.title"),)

    async def start_fix(*a: Any, **_kw: Any) -> Any:
        started.append(a)
        return {"id": uuid.uuid4()}, SimpleNamespace()

    def reads(value: Any) -> Any:
        async def read(*_a: Any) -> Any:
            return value

        return read

    monkeypatch.setattr(rollback, "_gate", lambda _l: None)
    monkeypatch.setattr(rollback, "reconcile", nothing)
    monkeypatch.setattr(rollback, "earlier_text", text)
    monkeypatch.setattr(rollback, "earlier_report", nothing)
    monkeypatch.setattr(rollback, "start_fix", start_fix)
    monkeypatch.setattr(generation_context, "previous_listing", lambda *_a: object())
    snapshot = SimpleNamespace(listing_id=LISTING, content_digest=b"live")
    store = _Store(fix)
    uow: Any = SimpleNamespace(
        optimization_versions=store,
        listings=SimpleNamespace(get_for_update=reads(listing), import_rooted=reads(adopted)),
        listing_versions=SimpleNamespace(get=reads(SimpleNamespace(id=edit))),
        health_scans=SimpleNamespace(get=reads(scan)),
        listing_snapshots=SimpleNamespace(get=reads(snapshot), latest_for_listing=reads(snapshot)),
    )
    who: Any = SimpleNamespace()
    # what `find_scan` found, or nothing
    for scan_id in (scan.id, None):
        with pytest.raises(ConflictError) as refused:
            await rollback.request_rollback(uow, who, "k", fix.id, scan_id, available=True)
        assert isinstance(refused.value, requests.EditNotPublishedError), refused.value.code
        assert refused.value.loc == ("listing", "unpublished_edit")
    assert (started, store.moves) == ([], [])


# ---- the fix as it reads while a rollback of it lives and ends ----


@pytest.mark.parametrize(
    ("state", "sent"),
    [
        ("proposed", False),
        ("validated", False),
        ("approved", False),
        ("rejected", False),
        ("published", True),
        ("verified_live", True),
        ("verify_failed", True),
    ],
)
async def test_a_fix_reads_rolled_back_only_once_the_rollback_was_sent(
    state: str, sent: bool
) -> None:
    fix, back = _fix(), _fix(state)
    store = _Store(fix, back, undoes={back.id: fix.after_version_id})
    uow: Any = SimpleNamespace(optimization_versions=store, fix_events=store)
    undone, taken_back = await fixes._rollbacks(uow, [fix, back])
    assert undone == {back.id: fix.id}
    assert taken_back == ({fix.after_version_id: back.id} if sent else {})


async def test_a_dropped_second_rollback_does_not_hide_the_one_that_was_sent() -> None:
    fix, first, second = _fix(), _fix("verified_live"), _fix("rejected")
    undoes = {first.id: fix.after_version_id, second.id: fix.after_version_id}
    store = _Store(fix, first, second, undoes=undoes)
    uow: Any = SimpleNamespace(optimization_versions=store, fix_events=store)
    _undone, taken_back = await fixes._rollbacks(uow, [fix])
    assert taken_back == {fix.after_version_id: first.id}


# ---- the proof scan ----


def _verify_uow(store: _Store, gates: dict[uuid.UUID, list[str]]) -> Any:
    async def scan(scan_id: uuid.UUID) -> Any:
        return SimpleNamespace(hard_gates=gates.get(scan_id, []))

    async def version(*_a: Any) -> Any:
        return SimpleNamespace(changed_paths=["content.title"])

    async def none(*_a: Any) -> Any:
        return None

    async def issues(_scan: Any) -> list[Any]:
        return [SimpleNamespace(fix=None, check_ids=["T03"])]

    return SimpleNamespace(
        optimization_versions=store,
        fix_events=store,
        health_scans=SimpleNamespace(get=scan),
        health_issues=SimpleNamespace(for_scan=issues),
        listing_versions=SimpleNamespace(get=version),
        listing_snapshots=SimpleNamespace(latest_for_listing=none),
        listings=SimpleNamespace(get=none),
    )


def _proof() -> Any:
    """A finished proof scan: T03 is weak, and `GATES` fail."""
    issue = {
        **REPORT["issues"][0], "issue_key": "t03:x", "check_ids": ["T03"], "severity": "high"
    }  # fmt: skip
    report = {**REPORT, "issues": [issue]}
    return SimpleNamespace(
        id=uuid.uuid4(), status="succeeded", report=report, snapshot_id=uuid.uuid4()
    )


async def test_a_late_proof_scan_of_the_first_fix_never_touches_the_rollback() -> None:
    """The first fix's wait ended (its window passed) and a rollback started; then its queued
    proof scan finishes."""
    fix, back = _fix("verify_failed"), _fix("validated")
    store = _Store(fix, back, undoes={back.id: fix.after_version_id})
    await verify.on_verify_scan_terminal(_verify_uow(store, {}), fix.id, _proof(), AT)
    assert (fix.state, back.state, store.moves) == ("verify_failed", "validated", [])


@pytest.mark.parametrize("had", [True, False])
async def test_a_rollback_goes_live_with_only_the_problems_its_text_had(
    monkeypatch: pytest.MonkeyPatch, had: bool
) -> None:
    """The weak T03 the first fix solved is back: that is what was asked for. The hard gates that
    fail are the earlier text's own (`had`), or new: then the rollback is not proved live."""
    marked: list[uuid.UUID] = []

    async def mark(_uow: Any, _listing: Any, fix: Any, *_a: Any) -> None:
        marked.append(fix.id)

    async def listing(_id: Any) -> Any:
        return SimpleNamespace(id=LISTING)

    monkeypatch.setattr(verify, "mark_verify_failed", mark)
    fix, back = _fix("verified_live"), _fix("published")
    store = _Store(fix, back, undoes={back.id: fix.after_version_id})
    uow = _verify_uow(store, {fix.before_scan_id: GATES if had else []})
    uow.listings = SimpleNamespace(get=listing)
    await verify.on_verify_scan_terminal(uow, back.id, _proof(), AT)
    assert GATES and fix.state == "verified_live"
    assert store.moves == ([(back.id, "verified_live")] if had else [])
    assert marked == ([] if had else [back.id])


async def test_the_rollback_of_a_rollback_is_judged_on_the_text_that_one_replaced() -> None:
    fix, back, again = _fix(), _fix(), _fix("published")
    store = _Store(
        fix, back, again, undoes={back.id: fix.after_version_id, again.id: back.after_version_id}
    )
    uow = _verify_uow(store, {back.before_scan_id: GATES})
    for one, undoes in ((again, back), (back, fix), (fix, None)):
        assert await undone_fix(uow, one.id) is undoes
    await verify.on_verify_scan_terminal(uow, again.id, _proof(), AT)
    assert store.moves == [(again.id, "verified_live")]
