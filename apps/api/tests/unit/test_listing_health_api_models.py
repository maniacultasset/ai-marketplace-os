"""v2-0 T24a (AC16; M1-02): the final `/listing-health/*` API models."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.schemas.listing_health import (
    MAX_BODY_ITEMS,
    MAX_FIX_ISSUES,
    AdoptOut,
    HealthFixAcceptedOut,
    HealthFixIn,
    HealthFixOut,
    HealthReportOut,
    HealthScanBatchOut,
    HealthScanCreateIn,
    HealthScanOut,
    HealthScanPage,
    HealthScanTarget,
    ListingSnapshotOut,
    ListingSnapshotPage,
)
from pydantic import BaseModel, ValidationError

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
A = "0b1c2d3e-0000-4000-8000-00000000a001"
B = "0b1c2d3e-0000-4000-8000-00000000a002"
C = "0b1c2d3e-0000-4000-8000-00000000a003"
T = "2026-12-01T10:00:00Z"

SUMMARY: dict[str, Any] = {
    "id": A,
    "status": "succeeded",
    "reason": "manual",
    "listing_id": B,
    "listing_version_id": C,
    "snapshot_id": None,
    "score": "78.8",
    "band": "needs_work",
    "coverage": "1.0",
    "confidence": "high",
    "hard_gates": [],
    "checks_version": 1,
    "engine_version": "health-1.0",
    "created_at": T,
    "finished_at": T,
}
FIX: dict[str, Any] = {
    "id": A,
    "listing_id": B,
    "state": "proposed",
    "before_version_id": C,
    "after_version_id": None,
    "before_scan_id": A,
    "after_scan_id": None,
    "verify_scan_id": None,
    "before_score": "62.0",
    "after_score": None,
    "verify_score": None,
    "changed_paths": ["content.title"],
    "job_id": B,
    "proposed_at": T,
    "approved_at": None,
    "published_at": None,
    "verified_at": None,
}
SNAPSHOT: dict[str, Any] = {
    "id": A,
    "marketplace_account_id": B,
    "marketplace": "amazon",
    "seller_sku": "FAB-KUR-001",
    "asin": "B0CXYZ1234",
    "listing_id": None,
    "in_kuinn": False,
    "origin": "catalog_import",
    "product_type": "KURTA",
    "statuses": ["BUYABLE", "DISCOVERABLE"],
    "suppressed": False,
    "suppressed_signal": None,
    "title": "Cotton Kurta Set",
    "price": {"amount": "1499.00", "currency": "INR"},
    "content_digest": "ab" * 32,
    "fetched_at": T,
}


def _report() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
    return raw


def _round_trip(model: type[BaseModel], data: dict[str, Any]) -> None:
    parsed = model.model_validate(data)
    assert model.model_validate_json(parsed.model_dump_json()) == parsed


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (HealthScanBatchOut, {"data": [SUMMARY]}),
        (HealthScanOut, {**SUMMARY, "report": _report(), "error_code": None}),
        (
            HealthScanOut,
            {**SUMMARY, "status": "queued", "score": None, "band": None, "finished_at": None},
        ),
        (
            HealthScanPage,
            {"data": [SUMMARY], "page": {"next_cursor": None, "has_more": False, "limit": 50}},
        ),
        (HealthFixOut, FIX),
        (
            HealthFixAcceptedOut,
            {
                "fix": FIX,
                "asks": [{"issue_key": "a03:x", "check_ids": ["A03"], "task_id": None}],
                "skipped": [{"issue_key": "k01:y", "reason": "below_threshold"}],
            },
        ),
        (HealthFixAcceptedOut, {"fix": None, "asks": [], "skipped": []}),
        (AdoptOut, {"product_id": A, "listing_id": B, "listing_version_id": C, "created": True}),
        (ListingSnapshotOut, SNAPSHOT),
        (
            ListingSnapshotPage,
            {"data": [SNAPSHOT], "page": {"next_cursor": None, "has_more": False, "limit": 50}},
        ),
    ],
)
def test_models_round_trip(model: type[BaseModel], data: dict[str, Any]) -> None:
    _round_trip(model, data)


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (HealthScanTarget, {"listing_id": A, "extra": 1}),
        (HealthScanCreateIn, {"targets": [{"listing_id": A}], "tenant_id": B}),
        (HealthFixIn, {"issue_keys": ["a03:x"], "force": True}),
    ],
)
def test_inputs_refuse_extra_keys(model: type[BaseModel], data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(data)


@pytest.mark.parametrize("data", [{}, {"listing_id": A, "snapshot_id": B}, {"listing_id": None}])
def test_target_needs_exactly_one_id(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        HealthScanTarget.model_validate(data)


def test_target_accepts_either_id() -> None:
    assert HealthScanTarget.model_validate({"listing_id": A}).snapshot_id is None
    assert HealthScanTarget.model_validate({"snapshot_id": A}).listing_id is None


def test_create_refuses_empty_and_duplicate_targets() -> None:
    with pytest.raises(ValidationError):
        HealthScanCreateIn.model_validate({"targets": []})
    with pytest.raises(ValidationError, match="unique"):
        HealthScanCreateIn.model_validate({"targets": [{"listing_id": A}, {"listing_id": A}]})


def _targets(count: int) -> list[dict[str, str]]:
    return [{"listing_id": f"0b1c2d3e-0000-4000-8000-{i:012x}"} for i in range(count)]


def test_create_model_maximum_is_above_the_service_cap() -> None:
    # 201..1000 pass the model, so the service refuses them with its own code (v2-3 B10)
    for count in (201, MAX_BODY_ITEMS):
        assert len(HealthScanCreateIn.model_validate({"targets": _targets(count)}).targets) == count


def test_create_refuses_more_than_the_model_maximum() -> None:
    with pytest.raises(ValidationError, match="at most 1000"):
        HealthScanCreateIn.model_validate({"targets": _targets(MAX_BODY_ITEMS + 1)})


def test_fix_in_keys() -> None:
    assert HealthFixIn.model_validate({}).issue_keys is None
    assert HealthFixIn.model_validate({"issue_keys": None}).issue_keys is None
    for bad in ([], ["a03:x", "a03:x"], ["Ünicode"], [f"k:{i}" for i in range(MAX_FIX_ISSUES + 1)]):
        with pytest.raises(ValidationError):
            HealthFixIn.model_validate({"issue_keys": bad})


def test_report_out_hides_agent_runs() -> None:
    schema = HealthReportOut.model_json_schema()
    assert "agent_runs" not in schema["properties"]
    report = HealthReportOut.model_validate(_report())
    assert "agent_runs" not in report.model_dump(mode="json")


def test_snapshot_out_carries_no_raw_jsonb() -> None:
    assert not {"attributes", "issues", "offers", "changes", "content"} & set(
        ListingSnapshotOut.model_fields
    )
    with pytest.raises(ValidationError):
        ListingSnapshotOut.model_validate({**SNAPSHOT, "content_digest": "XYZ"})
