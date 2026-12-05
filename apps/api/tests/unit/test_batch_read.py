"""v2-2 T22 (AC5): the batch read's shaping. Every state key is present, the driver's counts come
from its `result_json` (a missing or bad value reads as 0, an unknown skip reason is dropped),
and the service's closed sets match the wire model's."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.api.v1.schemas.batches import COUNT_STATES, SKIP_REASONS, BatchDriverOut
from app.services.bulk_draft import read


def test_closed_sets_match_the_wire_model() -> None:
    assert read.COUNT_STATES == COUNT_STATES
    assert set(SKIP_REASONS) == read.SKIP_REASONS


def test_driver_view_reads_its_result() -> None:
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="partial",
        result_json={
            "sent": 120,
            "skipped": {"busy": 2, "unknown": 9, "archived": -1},
            "not_sent": 330,
            "stopped_reason": "budget",
        },
    )
    view = read.driver_view(job)
    assert view["sent"] == 120 and view["not_sent"] == 330
    assert view["skipped"] == {"busy": 2, "archived": 0}
    assert view["stopped_reason"] == "budget"
    BatchDriverOut.model_validate(view)


def test_driver_view_of_a_fresh_driver() -> None:
    job = SimpleNamespace(id=uuid.uuid4(), status="queued", result_json=None)
    view = read.driver_view(job)
    assert (view["sent"], view["skipped"], view["not_sent"], view["stopped_reason"]) == (
        0, {}, 0, None,
    )  # fmt: skip
    BatchDriverOut.model_validate(view)


def test_driver_view_drops_a_bad_reason_and_counts() -> None:
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        result_json={"sent": True, "not_sent": "9", "stopped_reason": "switch_off"},
    )
    view = read.driver_view(job)
    assert (view["sent"], view["not_sent"], view["stopped_reason"]) == (0, 0, None)
