"""v2-2 T11 (AC17): the bulk draft wire models, their bounds and closed key sets."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.api.v1.schemas.batches import (
    COUNT_STATES,
    SKIP_REASONS,
    BatchDraftAccepted,
    BatchDraftRequest,
    BatchDriverOut,
    BatchEnvelope,
    ImportDraftRequest,
)
from pydantic import ValidationError

IDS = [str(uuid.uuid4()) for _ in range(201)]
ZERO = dict.fromkeys(COUNT_STATES, 0)


@pytest.mark.parametrize(
    "body",
    [
        {"product_ids": [], "marketplaces": ["amazon"]},
        {"product_ids": IDS, "marketplaces": ["amazon"]},
        {"product_ids": IDS[:1], "marketplaces": []},
        {"product_ids": IDS[:1], "marketplaces": ["amazon", "flipkart", "amazon"]},
        {"product_ids": IDS[:1], "marketplaces": ["amazon", "amazon"]},
        {"product_ids": [IDS[0], IDS[0]], "marketplaces": ["amazon"]},
        {"product_ids": IDS[:1], "marketplaces": ["amazon_in"]},
        {"product_ids": IDS[:1], "marketplaces": ["amazon"], "extra": 1},
    ],
    ids=[
        "0_ids",
        "201_ids",
        "0_markets",
        "3_markets",
        "dup_market",
        "dup_id",
        "amazon_in",
        "extra",
    ],
)
def test_selection_bounds(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BatchDraftRequest.model_validate(body)


def test_selection_edges_pass() -> None:
    BatchDraftRequest.model_validate({"product_ids": IDS[:200], "marketplaces": ["amazon"]})
    two = BatchDraftRequest.model_validate(
        {"product_ids": IDS[:1], "marketplaces": ["amazon", "flipkart"]}
    )
    assert [m.value for m in two.marketplaces] == ["amazon", "flipkart"]


@pytest.mark.parametrize(
    "body",
    [{"marketplaces": []}, {"marketplaces": ["amazon", "amazon"]}, {"marketplaces": ["x"]}, {}],
)
def test_import_draft_bounds(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ImportDraftRequest.model_validate(body)


def test_import_draft_refuses_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ImportDraftRequest.model_validate({"marketplaces": ["amazon"], "import_id": IDS[0]})


@pytest.mark.parametrize("count", [0, 20_001])
def test_accepted_item_count_bounds(count: int) -> None:
    with pytest.raises(ValidationError):
        BatchDraftAccepted.model_validate(
            {"batch_id": IDS[0], "job_id": IDS[1], "item_count": count, "poll_url": "/a",
             "batch_url": "/b"}
        )  # fmt: skip


def envelope(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "batch_id": IDS[0],
        "kind": "generate",
        "item_count": 400,
        "import_id": IDS[1],
        "counts_by_state": dict(ZERO),
        "driver": {
            "job_id": IDS[2],
            "status": "running",
            "sent": 100,
            "skipped": {"busy": 2},
            "not_sent": 0,
            "stopped_reason": None,
        },
        "created_at": datetime(2026, 12, 5, tzinfo=UTC).isoformat(),
    }
    body.update(over)
    return body


@pytest.mark.parametrize(
    "counts",
    [
        {k: v for k, v in ZERO.items() if k != "waiting"},
        {**ZERO, "blocked": 0},
        {**ZERO, "queued": -1},
    ],
    ids=["missing_key", "unknown_key", "negative"],
)
def test_counts_by_state_is_closed(counts: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        BatchEnvelope.model_validate(envelope(counts_by_state=counts))


def test_counts_keys_are_the_closed_set() -> None:
    assert COUNT_STATES == (
        "waiting", "queued", "running", "succeeded", "partial", "failed", "cancelled",
        "dead_letter",
    )  # fmt: skip
    assert set(SKIP_REASONS) == {
        "variant_style_taken", "archived", "not_draftable", "busy", "no_category", "no_template",
        "category_off", "no_permission",
    }  # fmt: skip


@pytest.mark.parametrize("skipped", [{"other": 1}, {"busy": -1}])
def test_driver_skipped_is_closed(skipped: dict[str, int]) -> None:
    driver = {**envelope()["driver"], "skipped": skipped}
    with pytest.raises(ValidationError):
        BatchDriverOut.model_validate(driver)


def test_driver_stopped_reason_values() -> None:
    for reason in ("budget", "ai_paused", None):
        BatchDriverOut.model_validate({**envelope()["driver"], "stopped_reason": reason})
    with pytest.raises(ValidationError):
        BatchDriverOut.model_validate({**envelope()["driver"], "stopped_reason": "switch_off"})


def test_round_trip_json() -> None:
    model = BatchEnvelope.model_validate(envelope())
    again = BatchEnvelope.model_validate_json(model.model_dump_json())
    assert again == model
    no_driver = BatchEnvelope.model_validate(envelope(driver=None, import_id=None, kind="approve"))
    assert BatchEnvelope.model_validate_json(no_driver.model_dump_json()) == no_driver
