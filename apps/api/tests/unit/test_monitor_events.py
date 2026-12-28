"""v2-4 T3/T4 over V2-W2 design 5.3: `classify` on a snapshot pair. Status, suppression and
price from the NOT NULL columns; content and errors only when both sides recorded them."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.repositories.listing_health import SnapshotEventRow, SnapshotSide
from app.services.monitoring.events import (
    EVENT_SEVERITY,
    RESCORE_KINDS,
    MonitorEventKind,
    Severity,
    classify,
    classify_rows,
    publish_window,
)

K = MonitorEventKind
T0 = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)
ACCOUNT, LISTING = uuid.uuid4(), uuid.uuid4()
H1, H2 = "1" * 64, "2" * 64
MAP = {"title": H1, "bullets[0]": H1, "attributes.color": H1, "price": H1, "status": H1}
ERR = {
    "raw_code": "8541",
    "field_hint": "attributes.color",
    "severity": "error",
    "error_code": "MARKETPLACE_REJECTED",
    "raw_text": "secret seller text",
}


def _side(**kw: Any) -> SnapshotSide:
    base: dict[str, Any] = {
        "snapshot_id": uuid.uuid4(),
        "created_at": T0,
        "fetched_at": T0,
        "content_digest": b"c1",
        "field_digests": dict(MAP),
        "normalised_errors": (),
        "statuses": ("BUYABLE", "DISCOVERABLE"),
        "suppressed": False,
        "price": "499.00",
    }
    return SnapshotSide(**{**base, **kw})


def _row(previous: SnapshotSide | None, **new: Any) -> SnapshotEventRow:
    return SnapshotEventRow(
        account_id=ACCOUNT,
        seller_sku="SKU-1",
        listing_id=LISTING,
        new=_side(**new),
        previous=previous,
    )


PREV = _side(created_at=T0 - timedelta(days=1))


def _kinds(row: SnapshotEventRow, **kw: Any) -> list[MonitorEventKind]:
    return [e.kind for e in classify(row, published_in_window=False, **kw)]


def test_an_unchanged_daily_row_gives_no_event() -> None:
    assert _kinds(_row(PREV)) == []


def test_the_row_of_a_listing_found_again_unchanged_gives_no_event() -> None:
    """V2 week 2: hours after the row before it, and stored only to say the listing is back."""
    back = _row(_side(created_at=T0 - timedelta(hours=6)))
    assert classify_rows([back], []) == []


def test_a_first_row_raises_only_already_suppressed() -> None:
    assert _kinds(_row(None)) == []
    (event,) = classify(_row(None, suppressed=True), published_in_window=False)
    assert event.kind is K.SUPPRESSED and event.detail == {"first": True}


def test_release_boundary_null_era_row_gives_no_content_or_error_alert() -> None:
    """Design 8: a NULL-era row, then a train-era row with a different content digest, gives
    no drift and no new error (a quiet day, never an alert storm)."""
    null_era = _side(
        created_at=T0 - timedelta(days=1),
        field_digests=None,
        normalised_errors=None,
        content_digest=b"old",
    )
    row = _row(null_era, content_digest=b"new", normalised_errors=(ERR,))
    events = classify(row, published_in_window=False)
    assert [e.kind for e in events] == [K.CONTENT_CHANGED]
    assert events[0].detail["compared_by_field"] is False
    assert K.CONTENT_CHANGED not in RESCORE_KINDS  # and no model call for it


def test_suppression_and_statuses_from_the_columns() -> None:
    row = _row(PREV, suppressed=True, statuses=("DISCOVERABLE",))
    assert _kinds(row) == [K.SUPPRESSED, K.BUYABLE_LOST]
    back = _row(replace(PREV, suppressed=True, statuses=("DISCOVERABLE",)))
    assert _kinds(back) == [K.UNSUPPRESSED, K.STATUS_CHANGE]


def test_status_and_price_events_work_across_null_maps() -> None:
    null_prev = replace(PREV, field_digests=None, normalised_errors=None)
    row = _row(null_prev, field_digests=None, statuses=("BUYABLE",), price="599.00")
    assert _kinds(row) == [K.STATUS_CHANGE, K.PRICE_CHANGE]


def test_a_new_error_by_raw_code_and_field_hint_carries_codes_only() -> None:
    (event,) = classify(_row(PREV, normalised_errors=(ERR,)), published_in_window=False)
    assert event.kind is K.MARKETPLACE_ERROR
    assert event.detail == {
        "raw_code": "8541",
        "field_hint": "attributes.color",
        "error_code": "MARKETPLACE_REJECTED",
    }
    assert "secret" not in str(event.detail)
    assert _kinds(_row(replace(PREV, normalised_errors=(ERR,)), normalised_errors=(ERR,))) == []


def test_a_changed_content_path_is_drift() -> None:
    row = _row(PREV, field_digests={**MAP, "title": H2}, content_digest=b"c2")
    (event,) = classify(row, published_in_window=False)
    assert event.kind is K.CONTENT_DRIFT and event.detail == {"paths": ["title"]}
    assert event.severity is Severity.HIGH
    # our own publish in the window
    own = classify(row, published_in_window=True)
    assert [e.kind for e in own] == [K.CONTENT_PUBLISHED]


def test_price_or_status_digest_only_is_no_content_event() -> None:
    row = _row(PREV, field_digests={**MAP, "price": H2, "status": H2}, content_digest=b"c2")
    assert _kinds(row) == []


def test_an_attribute_merged_by_the_marketplace_is_timeline_only() -> None:
    row = _row(PREV, field_digests={**MAP, "attributes.material": H2}, content_digest=b"c2")
    assert _kinds(row) == [K.CONTENT_CHANGED]


def test_classify_is_deterministic_and_ordered() -> None:
    other = {**ERR, "raw_code": "1000"}
    row = _row(
        PREV,
        normalised_errors=(ERR, other),
        suppressed=True,
        price="1.00",
        field_digests={**MAP, "title": H2},
        content_digest=b"x",
    )
    first = classify(row, published_in_window=False)
    assert first == classify(row, published_in_window=False)
    assert [e.kind for e in first] == [
        K.SUPPRESSED,
        K.MARKETPLACE_ERROR,
        K.MARKETPLACE_ERROR,
        K.CONTENT_DRIFT,
        K.PRICE_CHANGE,
    ]
    assert [e.detail.get("raw_code") for e in first[1:3]] == ["1000", "8541"]


@pytest.mark.parametrize("junk", [({"severity": "error"},), ({"raw_code": None},), ()])
def test_junk_error_items_never_raise(junk: Any) -> None:
    assert _kinds(_row(PREV, normalised_errors=junk)) == []


def test_every_kind_has_a_severity_and_price_is_never_rescored() -> None:
    assert set(EVENT_SEVERITY) == set(MonitorEventKind)
    assert K.PRICE_CHANGE not in RESCORE_KINDS and K.CONTENT_DRIFT in RESCORE_KINDS


def test_publish_window() -> None:
    assert publish_window(_row(None)) is None
    start, end = publish_window(_row(PREV)) or (None, None)
    assert end == T0 and start == PREV.created_at - timedelta(hours=48)


# ---- V2 week 2, T42: what Amazon stopped ----


def _told(previous: SnapshotSide | None, **new: Any) -> list[tuple[str, Any]]:
    events = classify(_row(previous, **new), published_in_window=False)
    return [(e.kind.value, e.detail.get("action")) for e in events]


def _acts(*actions: str) -> dict[str, str]:
    return dict.fromkeys(actions, "Reason text")


def test_a_stopped_listing_is_not_called_hidden() -> None:
    live = _side(enforced={})
    stopped = {"suppressed": True, "statuses": (), "enforced": _acts("buying_stopped")}
    assert _told(live, **stopped) == [("buyable_lost", None), ("enforced", "buying_stopped")]
    hidden = {"suppressed": True, "enforced": _acts("search_hidden")}
    assert _told(live, **hidden) == [("suppressed", None)]
    # out of the stop, never hidden: no "shown in search again" either
    assert _told(_side(**stopped), enforced={}) == [("status_change", None)]
    assert _told(_side(**hidden), enforced={}) == [("unsuppressed", None)]
    # hidden first, then also stopped
    both = {**stopped, "enforced": _acts("search_hidden", "buying_stopped")}
    assert ("suppressed", None) not in _told(_side(**hidden), **both)


def test_each_new_action_is_one_event_and_an_old_one_none() -> None:
    live = _side(enforced={})
    acts = _acts("catalog_removed", "value_rejected")
    assert _told(live, enforced=acts) == [
        ("enforced", "catalog_removed"),
        ("enforced", "value_rejected"),
    ]
    assert _told(_side(enforced=acts), enforced=acts) == []
    assert _told(_side(enforced=acts), enforced={}) == []
    assert _told(_side(enforced=None), enforced=acts) == []  # not known before: not new
    assert EVENT_SEVERITY[K.ENFORCED] is Severity.HIGH and K.ENFORCED not in RESCORE_KINDS


def test_a_first_row_tells_what_is_stopped_already() -> None:
    stopped = {"suppressed": True, "statuses": (), "enforced": _acts("buying_stopped")}
    assert _told(None, **stopped) == [("enforced", "buying_stopped")]
    assert _told(None, suppressed=True, enforced=_acts("search_hidden")) == [("suppressed", None)]
    assert _told(None, enforced={}) == []
    # a caller that does not load the actions reads `suppressed` as before
    assert _told(None, suppressed=True) == [("suppressed", None)]
