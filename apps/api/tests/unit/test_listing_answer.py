"""V2 week 2 T48: one plain answer per live listing, from stored rows only (no database)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories.listing_health import SnapshotSide
from app.services.issue_kind import row_kind
from app.services.listing_answer import (
    GOOD,
    NEEDS_YOU,
    NOT_READ_SINCE,
    PROBLEM,
    ListingAnswer,
    listing_answer,
)
from app.services.monitoring.inbox import (
    ACTION_TEXTS,
    ASIN_TEXT,
    MESSAGES,
    OUT_OF_STOCK,
    gone_text,
    monitor_key,
)
from app.services.status_sync import DELTAS
from mkos_schemas.codes import ErrorCode as E

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)
A, B = "SKU-A", "SKU-B"
BUY, SHOW = "BUYABLE", "DISCOVERABLE"


def _listing(**kw: Any) -> Any:
    read = kw.pop("read", NOW - 3 * H)
    base: dict[str, Any] = {
        "id": uuid.UUID(int=1),
        "status": "published",
        "status_reason": None,
        "marketplace_state": "live",
        "live_confirmed_at": NOW - timedelta(days=20),
        "last_synced_at": read,
        "next_sync_at": None if read is None else read + 24 * H,
        "sync_poll_count": 1,
        "paused_at": None,
        "archived_at": None,
    }
    return SimpleNamespace(**{**base, **kw})


def _item(sku: str = A, **kw: Any) -> Any:
    base: dict[str, Any] = {
        "seller_sku": sku,
        "item_role": "standalone",
        "marketplace_state": "live",
        "state_changed_at": NOW - timedelta(days=20),
        "live_confirmed_at": NOW - timedelta(days=20),
    }
    return SimpleNamespace(**{**base, **kw})


def _side(**kw: Any) -> SnapshotSide:
    base: dict[str, Any] = {
        "snapshot_id": uuid.uuid4(),
        "created_at": NOW - 3 * H,
        "fetched_at": NOW - 3 * H,
        "content_digest": b"x",
        "field_digests": None,
        "normalised_errors": (),
        "statuses": (BUY, SHOW),
        "suppressed": False,
        "price": None,
        "stock": 5,
        "enforced": {},
    }
    return SnapshotSide(**{**base, **kw})


def _row(code: E, field: str = "listing", sku: str = A, **kw: Any) -> Any:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "source": "monitor",
        "error_code": code.value,
        "error_class": "unknown",
        "field_path": field,
        "marketplace_code": None,
        "severity": "warning",
        "message": MESSAGES.get(code, "A text."),
        "dedupe_key": monitor_key(field, code, sku),
        "status": "open",
        "created_at": NOW - 5 * H,
        "last_seen_at": NOW - 5 * H,
    }
    return SimpleNamespace(**{**base, **kw})


def _amazon(code: E, field: str, **kw: Any) -> Any:
    return _row(
        code,
        field,
        **{
            "source": "amazon_adapter",
            "severity": "error",
            "message": "Amazon said no.",
            "dedupe_key": f"amazon_adapter|{field}|{code.value}|1",
            **kw,
        },
    )


def _ask(listing: Any = None, **kw: Any) -> ListingAnswer | None:
    base: dict[str, Any] = {
        "items": [_item()],
        "sides": {A: _side()},
        "account_active": True,
        "open_rows": [],
        "newest": [],
        "sold_at": {},
        "reading": False,
        "now": NOW,
    }
    return listing_answer(_listing() if listing is None else listing, **{**base, **kw})


def _word(listing: Any = None, **kw: Any) -> str | None:
    got = _ask(listing, **kw)
    return None if got is None else got.answer


def test_four_listings_four_answers() -> None:
    read = NOW - 3 * H
    assert _ask() == ListingAnswer(GOOD, None, None, read)
    assert _ask(open_rows=[_row(E.LISTING_SUPPRESSED)]) == ListingAnswer(
        NEEDS_YOU, MESSAGES[E.LISTING_SUPPRESSED], "hidden", read
    )
    assert _ask(open_rows=[_row(E.LISTING_NOT_BUYABLE, message=OUT_OF_STOCK)]) == ListingAnswer(
        NEEDS_YOU, OUT_OF_STOCK, "not_for_sale", read
    )
    old = NOW - timedelta(days=3)
    assert _ask(_listing(read=old)) == ListingAnswer(NOT_READ_SINCE, None, None, old)


# ---- never good ----


def test_never_live_has_no_answer() -> None:
    assert _ask(_listing(live_confirmed_at=None)) is None
    assert _ask(_listing(live_confirmed_at=None), open_rows=[_row(E.LISTING_SUPPRESSED)]) is None
    assert _ask(_listing(archived_at=NOW)) is None


def test_paused_or_disconnected_is_not_good() -> None:
    assert _word(_listing(paused_at=NOW)) == NOT_READ_SINCE
    assert _word(account_active=False) == NOT_READ_SINCE


def test_a_known_problem_wins_over_an_old_read() -> None:
    old = NOW - timedelta(days=3)
    for listing, active in (
        (_listing(read=old), True),
        (_listing(read=old, paused_at=NOW), True),
        (_listing(read=old), False),
    ):
        got = _ask(listing, account_active=active, open_rows=[_row(E.LISTING_SUPPRESSED)])
        assert got is not None and (got.answer, got.last_read_at) == (NEEDS_YOU, old)


def test_facts_of_an_old_read_are_no_reason() -> None:
    """Nothing is open and the read is old: what it showed then may be over."""
    sides = {A: _side(suppressed=True)}
    assert _word(_listing(read=NOW - timedelta(days=3)), sides=sides) == NOT_READ_SINCE


# ---- late ----


@pytest.mark.parametrize(
    ("read_h", "next_h", "late"),
    [
        (25, -0.5, False),  # a daily slot with its spread
        (26.5, 1.5, False),  # due 1.5 h ago
        (27.5, 2.5, True),  # due 2.5 h ago
        (5, 3, True),  # a short gap long overdue
        (3, None, False),  # nothing planned (yet), but read today
        (27, None, True),
        (40, -9, True),  # a failed read moved the slot to the next day
        (None, -1, True),  # never answered
    ],
)
def test_late(read_h: float | None, next_h: float | None, late: bool) -> None:
    listing = _listing(
        last_synced_at=None if read_h is None else NOW - read_h * H,
        next_sync_at=None if next_h is None else NOW - next_h * H,
    )
    assert _word(listing) == (NOT_READ_SINCE if late else GOOD)


def test_a_planned_48h_gap_is_not_late() -> None:
    read = NOW - 40 * H
    waiting = {"read": read, "sync_poll_count": 8, "marketplace_state": "processing"}
    planned = _listing(**waiting, next_sync_at=read + DELTAS[8] + H)
    assert _word(planned) == GOOD
    # a failed read before it: the same count, but the last answer is older than the plan
    failed = _listing(**waiting, next_sync_at=read + DELTAS[7] + DELTAS[8])
    assert _word(failed) == NOT_READ_SINCE
    # a live listing is read every day, whatever its old count
    live = _listing(read=read, sync_poll_count=8, next_sync_at=read + DELTAS[8])
    assert _word(live) == NOT_READ_SINCE


def test_a_read_that_runs_now_ends_its_gap() -> None:
    """The enqueue clears `next_sync_at`; the job in the queue says that the read is on its way."""
    waiting = {"sync_poll_count": 8, "marketplace_state": "processing", "next_sync_at": None}
    assert _word(_listing(**waiting, read=NOW - 49 * H), reading=True) == GOOD
    assert _word(_listing(**waiting, read=NOW - 49 * H), reading=False) == NOT_READ_SINCE
    assert _word(_listing(**waiting, read=NOW - 53 * H), reading=True) == NOT_READ_SINCE
    assert _word(_listing(read=NOW - 40 * H, next_sync_at=None), reading=True) == NOT_READ_SINCE


# ---- open problems ----


def test_the_first_reason_is_the_heaviest_one() -> None:
    rows = [
        _row(E.CONTENT_DRIFT, "content.title"),
        _row(E.VALUE_NOT_ALLOWED, "attributes", message="value"),
        _row(E.CONTENT_DRIFT, "images[0]", message="lost photo"),
        _row(E.CONTENT_DRIFT, "asin", message=ASIN_TEXT),
        _amazon(E.VALUE_NOT_ALLOWED, "facts.selling_price"),
        _row(E.LISTING_NOT_BUYABLE, message=OUT_OF_STOCK),
        _row(E.LISTING_NOT_BUYABLE, sku=B, message=ACTION_TEXTS["buying_stopped"] + " Why: x"),
        _row(E.LISTING_SUPPRESSED),
        _row(E.LISTING_NOT_BUYABLE, message=gone_text()),
    ]
    kinds: list[str | None] = []
    while rows:
        got = _ask(open_rows=rows)
        want = rows.pop()
        kinds.append(None if got is None else got.kind)
        assert got is not None and got.reason == want.message
        assert got.kind == row_kind(want)
    assert _word(open_rows=[]) == GOOD
    sale, changed = ["not_for_sale"] * 2, ["changed"] * 2
    assert kinds == ["gone", "hidden", *sale, "price", *changed, "other", "changed"]


def test_of_two_equal_problems_the_older_one_is_first() -> None:
    old = _amazon(E.VALUE_NOT_ALLOWED, "attributes.color", message="old", created_at=NOW - 9 * H)
    new = _amazon(E.VALUE_NOT_ALLOWED, "attributes.size", message="new")
    for rows in ([old, new], [new, old]):
        got = _ask(open_rows=rows)
        assert got is not None and got.reason == "old"


def test_advice_is_no_problem() -> None:
    """A lower health score, and an Amazon note that stops nothing, are open in the Inbox, but
    the listing is on sale as it should be."""
    note = _amazon(E.VALUE_NOT_ALLOWED, "attributes.color", severity="warning")
    assert _word(open_rows=[_row(E.HEALTH_SCORE_DROP), note]) == GOOD


def test_a_reason_never_names_an_api_call() -> None:
    got = _ask(open_rows=[_amazon(E.VALUE_NOT_ALLOWED, "x", message="Bad. Call GET /api/v1/x")])
    assert got is not None and got.reason is not None and "/api/" not in got.reason


# ---- the marketplace's facts ----


@pytest.mark.parametrize("status", ["blocked", "failed", "needs_review", "approved"])
def test_amazon_shows_it_good_whatever_kuinn_says(status: str) -> None:
    listing = _listing(status=status, marketplace_state="removed")
    item = _item(marketplace_state="removed", state_changed_at=NOW - timedelta(days=9))
    assert _word(listing, items=[item]) == GOOD


@pytest.mark.parametrize(
    ("side", "reason", "code"),
    [
        ({"suppressed": True}, MESSAGES[E.LISTING_SUPPRESSED], E.LISTING_SUPPRESSED),
        ({"statuses": (SHOW,), "stock": 0}, OUT_OF_STOCK, E.LISTING_NOT_BUYABLE),
        (
            {"enforced": {"buying_stopped": ""}},
            ACTION_TEXTS["buying_stopped"],
            E.LISTING_NOT_BUYABLE,
        ),
        (
            {"suppressed": True, "enforced": {"buying_stopped": ""}},
            ACTION_TEXTS["buying_stopped"],
            E.LISTING_NOT_BUYABLE,
        ),
        ({"normalised_errors": ({"raw_code": "1", "severity": "error"},)}, PROBLEM, None),
    ],
)
def test_a_bad_fact_is_never_good_before_its_alert_is_there(
    side: dict[str, Any], reason: str, code: E | None
) -> None:
    """Its kind is the one its alert will have; an unnamed problem is `other`."""
    got = _ask(_listing(status="blocked"), sides={A: _side(**side)})
    assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, reason)
    assert got.kind == ("other" if code is None else row_kind(_row(code, message=reason)))


def test_an_error_on_a_published_listing_has_its_own_row() -> None:
    errors = ({"raw_code": "1", "severity": "error"},)
    assert _word(sides={A: _side(normalised_errors=errors)}) == GOOD


@pytest.mark.parametrize(
    ("exemption", "word"),
    [
        ({"exemption": "EXEMPT"}, GOOD),
        ({"exemption": "EXEMPT_UNTIL_EXPIRY_DATE", "expiry_date": "2999-01-01T00:00:00Z"}, GOOD),
        ({"exemption": "EXEMPT_UNTIL_EXPIRY_DATE", "expiry_date": "2020-01-01T00:00:00Z"}, None),
        ({"exemption": "NOT_EXEMPT"}, None),
        ({}, None),
    ],
)
async def test_an_error_amazon_exempts_is_no_problem(
    exemption: dict[str, str], word: str | None
) -> None:
    """A real read of an item that is for sale, stored as the read stores it."""
    from app.adapters.amazon.snapshot import enforced_actions
    from tests.adapters.amazon_support import amazon_adapter
    from tests.support.fake_marketplace import build_fake

    from .test_amazon_adapter import _five

    app, sent = build_fake(), _five()
    adapter = amazon_adapter(app)
    await adapter.create_listing(sent)
    app.state.fake.spapi_get[sent.seller_sku] = "buyable"
    app.state.fake.spapi_enforcement[sent.seller_sku] = {
        "action": "ATTRIBUTE_SUPPRESSED",
        **exemption,
    }
    got = await adapter.get_listing(sent.seller_sku, with_snapshot=True)
    assert got.snapshot is not None
    side = _side(
        normalised_errors=got.snapshot.normalised_errors,
        enforced=enforced_actions(got.snapshot.issues),
        statuses=got.snapshot.statuses,
    )
    answer = _word(_listing(status="failed"), sides={A: side})
    assert answer == (word or NEEDS_YOU)


def test_a_removed_item_stays_gone_until_a_newer_read_shows_it() -> None:
    listing = _listing(status="blocked", marketplace_state="removed")
    item = _item(marketplace_state="removed", state_changed_at=NOW - 2 * H)
    got = _ask(listing, items=[item])
    assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, gone_text())
    assert got.kind == "gone"
    assert _word(listing, items=[item], sides={A: _side(created_at=NOW - H)}) == GOOD


@pytest.mark.parametrize("alert", ["open", "dismissed", None])
def test_a_listing_not_found_once_is_never_good(alert: str | None) -> None:
    """Still `published` and `live` until the second look: the answer follows the item, with its
    alert open, put away, or not there (monitoring just switched on)."""
    missed = NOW - 2 * H
    listing = _listing(read=missed, next_sync_at=missed + 6 * H)
    item = _item(marketplace_state="removed", state_changed_at=missed)
    row = _row(
        E.LISTING_NOT_BUYABLE, message=gone_text(), status=alert or "open", last_seen_at=missed
    )
    rows = {
        "open_rows": [row] if alert == "open" else [],
        "newest": [] if alert is None else [row],
    }
    got = _ask(listing, items=[item], **rows)
    assert got is not None and (got.answer, got.reason, got.kind) == (
        NEEDS_YOU,
        gone_text(),
        "gone",
    )
    # found again: the item is live, its read is stored, and the daily pass closed the alert
    row.status = "resolved" if alert == "open" else row.status
    assert (
        _word(
            _listing(read=NOW - H),
            items=[_item(state_changed_at=NOW - H)],
            sides={A: _side(created_at=NOW - H)},
            newest=rows["newest"],
        )
        == GOOD
    )


def test_an_alert_put_away_does_not_hold_the_other_sizes() -> None:
    away = _row(E.LISTING_NOT_BUYABLE, status="dismissed", message=OUT_OF_STOCK)
    out = _side(statuses=(SHOW,), stock=0)
    two = [_item(A), _item(B)]
    assert _word(items=two, sides={A: out, B: _side()}, newest=[away]) == GOOD
    # an alert that closed by itself was not put away
    away.status = "resolved"
    assert _word(items=two, sides={A: out, B: _side()}, newest=[away]) == NEEDS_YOU
    # nothing of the listing can be bought: put away or not, it is not good
    away.status = "dismissed"
    got = _ask(items=[_item(A)], sides={A: out}, newest=[away])
    assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, OUT_OF_STOCK)


@pytest.mark.parametrize(
    ("code", "side", "reason"),
    [
        (E.LISTING_NOT_BUYABLE, {"statuses": (SHOW,), "stock": 0}, OUT_OF_STOCK),
        (
            E.LISTING_NOT_BUYABLE,
            {"suppressed": True, "enforced": {"buying_stopped": ""}},
            ACTION_TEXTS["buying_stopped"],
        ),
        (E.LISTING_SUPPRESSED, {"suppressed": True}, MESSAGES[E.LISTING_SUPPRESSED]),
    ],
)
def test_an_alert_put_away_ends_when_the_size_was_on_sale_again(
    code: E, side: dict[str, Any], reason: str
) -> None:
    """Dismissed, on sale again, out again: a new problem, said before the daily pass opens its
    row. The dismissal counts from the last raise (`last_seen_at`), as in that pass: a sale before
    the seller put it away, but after the raise, ends it too."""
    raised = NOW - timedelta(days=11)
    away = _row(
        code,
        status="dismissed",
        message=reason,
        last_seen_at=raised,
        resolved_at=NOW - timedelta(days=10),
    )
    ask: dict[str, Any] = {
        "items": [_item(A), _item(B)],
        "sides": {A: _side(**side), B: _side()},
        "newest": [away],
    }
    for sold in (NOW - timedelta(days=1), raised + H):
        got = _ask(**ask, sold_at={A: sold})
        assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, reason)
    # the same problem since the raise; another size on sale is no news of this one
    for held in ({}, {A: raised}, {A: raised - H}, {B: NOW - H}):
        assert _word(**ask, sold_at=held) == GOOD


def test_a_gone_listing_put_away_is_still_gone() -> None:
    away = _row(E.LISTING_NOT_BUYABLE, status="dismissed", message=gone_text(), last_seen_at=NOW)
    two = [_item(A), _item(B)]
    got = _ask(_listing(status="blocked"), items=two, sides={A: _side(), B: _side()}, newest=[away])
    assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, gone_text())
    one = _row(E.LISTING_NOT_BUYABLE, status="dismissed", message=gone_text(A), last_seen_at=NOW)
    assert _word(items=two, sides={A: _side(), B: _side()}, newest=[one]) == GOOD
    # one size is found and sold again: the alert of the whole listing still tells of the other
    away.last_seen_at = NOW - 5 * H
    sides = {A: _side(), B: _side(created_at=NOW - 9 * H)}
    for sold_at in ({}, {A: NOW - 3 * H}):
        got = _ask(items=two, sides=sides, newest=[away], sold_at=sold_at)
        assert got is not None and (got.answer, got.reason) == (NEEDS_YOU, gone_text(B))


def test_a_size_amazon_never_showed_does_not_count_against_the_listing() -> None:
    new = _item(B, live_confirmed_at=None, marketplace_state="processing")
    assert _word(items=[_item(A), new], sides={A: _side()}) == GOOD
    assert _word(items=[_item(A), new], sides={A: _side(), B: _side(statuses=())}) == GOOD


def test_the_family_row_itself_is_not_sold() -> None:
    parent = _item("P", item_role="parent")
    assert _word(items=[parent, _item(A)], sides={"P": _side(statuses=()), A: _side()}) == GOOD


def test_a_resent_listing_amazon_still_works_on_has_no_answer_yet() -> None:
    sent = _listing(marketplace_state="processing")
    assert _ask(sent, sides={A: _side(statuses=(SHOW,))}) is None
    assert _word(sent) == GOOD  # the last read still shows it on sale
    assert _word(sent, open_rows=[_row(E.LISTING_SUPPRESSED)]) == NEEDS_YOU


def test_no_stored_fact_is_no_good_answer() -> None:
    """Before the first stored read: a published item Amazon showed live is good; else nothing
    is known."""
    assert _word(sides={}) == GOOD
    assert _ask(_listing(status="blocked"), sides={}) is None
    assert _ask(items=[], sides={}) is None
