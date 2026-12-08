"""Contract 3.0.0 v1.1 in the backend: the split report is read and stored the documented way."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.services.listing_health import report_fields as rf
from mkos_schemas.health import HealthReport

FIXTURES = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures"


def _report(name: str = "HealthReport") -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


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
