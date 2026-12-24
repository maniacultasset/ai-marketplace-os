"""v2-0 T6 (AC5; M1-02): property attacks on the stub `evaluate_listing`, from the tester.

Over random title markers, draft or snapshot refs, check weights (1-100) and backend findings
(any result, fetched 0-48 h before `as_of`), the stub always answers a valid `HealthReport` that
meets the backend trust rules: every sent backend-owned finding is echoed (C01/C02 `no_data` when
stale), every failing backend hard gate is in `hard_gates`, judge evidence is never observed,
every observed `fetched_at` is not after `as_of`, stale data never gives `high` confidence, and
the band is `critical` exactly when a gate fails. The same input gives the same report.
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mkos_pipeline import health as stub
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    JUDGE_SOURCE_TYPES,
    EvaluateRequest,
    HealthReport,
    status_for_score,
)
from mkos_schemas.jobs import ModelCredentials

FIXTURES = Path(__file__).resolve().parents[2] / "schemas" / "fixtures"
BASE: dict[str, Any] = json.loads((FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8"))
CREDS = ModelCredentials.model_validate(
    json.loads((FIXTURES / "ModelCredentials.json").read_text(encoding="utf-8"))
)
AS_OF = datetime(2026, 12, 1, 10, tzinfo=UTC)
OWNED = sorted(c["check_id"] for c in BASE["checks"] if c["check_id"] in BACKEND_OWNED_CHECKS)
STALE = timedelta(hours=24)

markers = st.lists(st.sampled_from(["[no-data]", "[n/a]", "[hard-gate]"]), unique=True)
hours = st.one_of(st.none(), st.integers(0, 48))
findings = st.dictionaries(
    st.sampled_from(OWNED),
    st.one_of(
        st.tuples(st.just("score"), st.integers(0, 100), hours),
        st.tuples(st.sampled_from(["no_data", "not_applicable"]), st.none(), hours),
    ),
)
weights = st.lists(st.integers(1, 100), min_size=len(BASE["checks"]), max_size=len(BASE["checks"]))


def _request(
    mk: list[str], snapshot: bool, sent: dict[str, Any], weight: list[int], no_title: bool
) -> EvaluateRequest:
    raw = copy.deepcopy(BASE)
    title = None if no_title else raw["listing"]["title"]
    if mk:
        title = f"{title or 'Kurta'} {' '.join(mk)}"
    raw["listing"]["title"] = title
    if snapshot:
        raw["listing"]["source"] = "live_snapshot"
        raw["ref"].update(
            source="live_snapshot",
            snapshot_id="5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b",
            listing_version_id=None,
            fetched_at="2026-12-01T08:00:00Z",
        )
    for check, w in zip(raw["checks"], weight, strict=True):
        check["weight"] = str(w)
    raw["deterministic_findings"] = []
    for check_id, (result, score, hrs) in sent.items():
        fetched = None if hrs is None else (AS_OF - timedelta(hours=hrs)).isoformat()
        raw["deterministic_findings"].append(
            {
                "check_id": check_id,
                "result": result,
                "score": score,
                "status": None if score is None else status_for_score(score),
                "evidence": [
                    {
                        "text": f"{check_id} as the backend computed it",
                        "source_type": "marketplace_observed" if fetched else "kuinn_draft",
                        "fetched_at": fetched,
                        "field_path": None,
                        "finding_key": None,
                        "penalised": True,
                    }
                ],
                "error_code": None,
                "fetched_at": fetched,
            }
        )
    return EvaluateRequest.model_validate(raw)


def _run(request: EvaluateRequest) -> HealthReport:
    return asyncio.run(stub.evaluate_listing(request, CREDS))


@settings(max_examples=300, deadline=None, suppress_health_check=list(HealthCheck))
@given(markers, st.booleans(), findings, weights, st.booleans())
def test_stub_reports_meet_the_trust_rules(
    mk: list[str], snapshot: bool, sent: dict[str, Any], weight: list[int], no_title: bool
) -> None:
    request = _request(mk, snapshot, sent, weight, no_title)
    report = _run(request)
    assert _run(request) == report  # deterministic
    checks = {c.id: c for dim in report.dimensions for c in dim.checks}
    defs = {c.check_id: c for c in request.checks}
    # each finding by its own time: C01 of a listing just found gone is measured though C02 is old
    stale = {
        f.check_id
        for f in request.deterministic_findings
        if f.check_id in ("C01", "C02")
        and f.fetched_at is not None
        and request.as_of - f.fetched_at > STALE
    }
    for finding in request.deterministic_findings:
        got = checks[finding.check_id]
        if finding.check_id in stale:
            assert got.result == "no_data"
            assert finding.check_id not in report.hard_gates
            continue
        assert (got.result, got.score, got.status) == (
            finding.result,
            finding.score,
            finding.status,
        )
        if defs[finding.check_id].hard_gate and finding.status == "fail":
            assert finding.check_id in report.hard_gates
    for check_id, check_def in defs.items():
        for item in checks[check_id].evidence:
            if check_def.check_type == "judge":
                assert item.source_type in JUDGE_SOURCE_TYPES
            if item.source_type == "marketplace_observed":
                assert item.fetched_at is not None and item.fetched_at <= request.as_of
    if stale:
        assert report.content_quality.confidence != "high"
    assert (report.overall == "critical") == bool(report.hard_gates)
    # compliance never moves the Content Quality score (DOC:483): no C check in its notes
    assert all(n.check[0] != "C" for n in report.content_quality.coverage_notes)
    assert report.listing_ref == request.ref
    assert report.checks_version == request.checks_version
    assert report.agent_runs == []
