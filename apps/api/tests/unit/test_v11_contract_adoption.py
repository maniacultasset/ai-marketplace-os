"""Contract 3.0.0 v1.1 in the backend: the three contract-only marketplaces stay switched off, and
the split report is read and stored the documented way."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.schemas.batches import BatchDraftRequest, ImportDraftRequest
from app.api.v1.schemas.marketplaces import ConnectRequest
from app.services.listing_health import report_fields as rf
from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace
from mkos_schemas.health import HealthReport
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures"
NEW = sorted(set(Marketplace) - set(ADAPTER_MARKETPLACES))


def _report(name: str = "HealthReport") -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def test_three_marketplaces_are_contract_only() -> None:
    assert [m.value for m in NEW] == ["meesho", "myntra", "nykaa"]


@pytest.mark.parametrize("market", NEW)
def test_new_marketplace_is_off_everywhere(market: Marketplace) -> None:
    from app.core.config import Settings
    from app.core.flags import enabled_marketplaces, marketplace_enabled, publish_enabled

    on = Settings.model_validate(
        {"app_env": "local", "flipkart_enabled": True, "amazon_publish_enabled": True}
    )
    assert marketplace_enabled(market, on) is False
    assert publish_enabled(market, on) is False
    assert market.value not in enabled_marketplaces(on)


@pytest.mark.parametrize("market", NEW)
def test_bulk_draft_refuses_a_new_marketplace(market: Marketplace) -> None:
    body = {"product_ids": ["8d3f9a1e-2b4c-4d5e-8f60-718293a4b5c6"], "marketplaces": [market]}
    with pytest.raises(ValidationError, match="cannot draft for this marketplace yet"):
        BatchDraftRequest.model_validate(body)


@pytest.mark.parametrize("market", NEW)
def test_import_draft_refuses_a_new_marketplace(market: Marketplace) -> None:
    with pytest.raises(ValidationError, match="cannot draft for this marketplace yet"):
        ImportDraftRequest.model_validate({"marketplaces": [market]})


@pytest.mark.parametrize("market", NEW)
def test_connect_refuses_a_new_marketplace(market: Marketplace) -> None:
    with pytest.raises(ValidationError, match="cannot connect this marketplace yet"):
        ConnectRequest.model_validate({"marketplace": market})


def test_connect_takes_an_adapter_marketplace() -> None:
    assert (
        ConnectRequest.model_validate({"marketplace": "amazon"}).marketplace == Marketplace.AMAZON
    )


def test_v10_stored_report_is_not_readable() -> None:
    raw = _report()
    assert rf.readable_stored(raw) is True
    old = {k: v for k, v in raw.items() if k not in ("content_quality", "compliance_status")}
    old.pop("overall")
    old.update(score="78.8", band="needs_work", coverage="1.0", confidence="high")
    assert rf.readable_stored(old) is False
    assert rf.readable_stored(None) is False


def test_summary_columns_hold_content_quality_and_overall() -> None:
    report = HealthReport.model_validate(_report("HealthReport.critical"))
    columns = rf.summary_columns(report)
    quality = report.content_quality
    assert (columns["score"], columns["coverage"], columns["confidence"]) == (
        quality.score,
        quality.coverage,
        quality.confidence,
    )
    assert columns["band"] == report.overall == "critical"
