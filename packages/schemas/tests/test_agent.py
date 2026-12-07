"""AgentRunRecord and Trigger vocabulary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from mkos_schemas.agent import AgentRunRecord
from pydantic import ValidationError

_TS = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_TID = UUID("11111111-1111-1111-1111-111111111111")


def _run(**overrides: object) -> AgentRunRecord:
    base = {
        "id": UUID("22222222-2222-2222-2222-222222222222"),
        "tenant_id": _TID,
        "request_id": "req-1",
        "agent_name": "content",
        "trigger": "generate",
        "status": "completed",
        "started_at": _TS,
        "created_at": _TS,
    }
    base.update(overrides)
    return AgentRunRecord.model_validate(base)


def test_t89_trigger_vocabulary() -> None:
    for t in ("generate", "correct", "embed", "vision", "evaluate"):
        _run(trigger=t)
    for bad in ("regenerate", "bulk_import", "evaluatex", "health"):
        with pytest.raises(ValidationError):
            _run(trigger=bad)


def test_agent_name_vocabulary() -> None:
    for name in (
        "content",
        "keyword",
        "attribute",
        "image",
        "correction",
        "embedding",
        "quality",
        "health",
    ):
        _run(agent_name=name)
    for bad in ("publish", "healthx", "listing_health", "evaluate"):
        with pytest.raises(ValidationError):
            _run(agent_name=bad)


def test_v2_health_run_record_validates() -> None:
    """V2 (3.0.0): the listing-health engine's run record is agent `health`, trigger `evaluate`."""
    run = _run(agent_name="health", trigger="evaluate", prompt_version="health/stub")
    assert (run.agent_name, run.trigger) == ("health", "evaluate")
    assert AgentRunRecord.model_validate_json(run.model_dump_json()) == run


def test_agent_run_record_cost_usd_numeric_12_6() -> None:
    _run(cost_usd=Decimal("123456.123456"))
    with pytest.raises(ValidationError):
        _run(cost_usd=Decimal("1234567.123456"))
    with pytest.raises(ValidationError):
        _run(cost_usd=Decimal("1.1234567"))
    dumped = json.loads(_run(cost_usd=Decimal("1.5")).model_dump_json())
    assert dumped["cost_usd"] == "1.500000"


def test_agent_run_record_counts_non_negative() -> None:
    _run(tokens={"input": 0, "output": 0, "cached_input": 0})
    with pytest.raises(ValidationError):
        _run(tokens={"input": -1, "output": 0, "cached_input": 0})


def test_agent_run_record_attempt_bounds() -> None:
    _run(attempt=3)
    with pytest.raises(ValidationError):
        _run(attempt=0)
    with pytest.raises(ValidationError):
        _run(attempt=4)


def test_agent_run_record_carries_tenant_id() -> None:
    assert _run().tenant_id == _TID


def test_agent_run_record_has_no_credential_fields() -> None:
    forbidden = {"api_key", "credentials", "secret"}
    for name in AgentRunRecord.model_fields:
        assert name not in forbidden
    schema = json.dumps(AgentRunRecord.model_json_schema())
    for word in forbidden:
        assert f'"{word}"' not in schema


@pytest.mark.parametrize("cost", [0.1 + 0.2, 0.000412500000001])
def test_agent_run_record_cost_usd_float_is_rejected_not_rounded(cost: float) -> None:
    # Round 1 R1-1: producers quantize to NUMERIC(12,6) before sending; the contract never rounds.
    with pytest.raises(ValidationError, match="decimal"):
        _run(cost_usd=cost)
    _run(cost_usd=Decimal(str(cost)).quantize(Decimal("0.000001")))
    description = AgentRunRecord.model_json_schema()["properties"]["cost_usd"]["description"]
    assert "6 decimal places" in description
    assert "ROUND_HALF_UP" in description
