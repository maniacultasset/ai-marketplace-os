"""The fixture health scan (v2-0 T25a, M1-02; CODE-PLAN B11 option a).

Until v2-3 builds the scan service (M4-02), `GET /listing-health/scans/{scan_id}` answers this
fixed report while Listing Health is on for the caller's tenant, so the dashboard can be built
against a real shape. It is a copy of the contract's golden `HealthReport.json`
(`fixtures/health_scan_stub.json`; a unit test keeps the two equal) and reads no table. It is also
the OpenAPI example of that op. v2-3 deletes this module and the copy.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any, Final

FIXTURE: Final = Path(__file__).resolve().parent / "fixtures" / "health_scan_stub.json"
STUB_EPOCH: Final = "2026-01-01T00:00:00Z"
STUB_REASON: Final = "manual"


@cache
def _report() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return raw


def stub_scan(scan_id: str) -> dict[str, Any]:
    """The `HealthScanOut` body of the fixture scan, under `scan_id`; no `agent_runs` and no
    `keywords` (the scan read hides both, v2-6)."""
    report = {k: v for k, v in _report().items() if k not in {"agent_runs", "keywords"}}
    ref = report["listing_ref"]
    return {
        "id": scan_id,
        "status": "succeeded",
        "reason": STUB_REASON,
        "listing_id": ref["listing_id"],
        "listing_version_id": ref["listing_version_id"],
        "snapshot_id": ref["snapshot_id"],
        "score": report["content_quality"]["score"],
        "band": report["overall"],
        "coverage": report["content_quality"]["coverage"],
        "confidence": report["content_quality"]["confidence"],
        "hard_gates": list(report["hard_gates"]),
        "checks_version": report["checks_version"],
        "engine_version": report["engine_version"],
        "created_at": STUB_EPOCH,
        "finished_at": STUB_EPOCH,
        "report": report,
        "error_code": None,
    }
