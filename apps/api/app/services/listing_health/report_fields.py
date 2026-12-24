"""Every read of a `HealthReport` (and its issues and fixes) the scan service makes, in one module.

The report shape is provisional until the AI pair signs off (3.0.0, v2-0 M1-01). Trust, the Inbox
mirror and the store read its fields only through these helpers, so a rename by the tech lead is
a change to this one file.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, get_args

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.health import (
    CheckResult,
    ComplianceState,
    FixRequest,
    HealthBand,
    HealthIssue,
    HealthListingRef,
    HealthReport,
)
from pydantic import ValidationError

__all__ = [
    "STORED_EXCLUDE",
    "agent_runs",
    "check_ids",
    "check_results",
    "checks_version",
    "compliance_columns",
    "effort",
    "evidence_items",
    "fix_field",
    "fix_request_issue_keys",
    "fix_request_target",
    "hard_gates",
    "issue_columns",
    "issue_key",
    "issue_priority",
    "issues",
    "listing_ref",
    "readable_stored",
    "recommendation",
    "result_columns",
    "result_kind",
    "result_score",
    "result_status",
    "root_cause",
    "severity",
    "stored_evidence",
    "stored_fix_field",
    "stored_report",
    "summary_columns",
]

# the report as stored and shown: the cost records stay with `agent_runs` (B4)
# v2-6: the keyword part never lands in `health_scans.report`, whatever the switches; its trusted
# copy goes to `listing_keyword_sets` (the scan store's keyword hook)
STORED_EXCLUDE: Final = frozenset({"agent_runs", "keywords"})
# the CHECKs `ck_health_scans_content_band` (0046) and `ck_health_scans_compliance_state` (0049)
CONTENT_BANDS: Final = frozenset(get_args(HealthBand))
COMPLIANCE_STATES: Final = frozenset(get_args(ComplianceState))


def listing_ref(report: HealthReport) -> HealthListingRef:
    return report.listing_ref


def checks_version(report: HealthReport) -> int:
    return report.checks_version


def hard_gates(report: HealthReport) -> list[str]:
    return list(report.hard_gates)


def agent_runs(report: HealthReport) -> list[AgentRunRecord]:
    return list(report.agent_runs)


def check_results(report: HealthReport) -> dict[str, CheckResult]:
    """Every check result of the report, by check id."""
    return {check.id: check for dim in report.dimensions for check in dim.checks}


def result_kind(result: CheckResult) -> str:
    return result.result


def result_status(result: CheckResult) -> str | None:
    return result.status


def result_score(result: CheckResult) -> int | None:
    return result.score


def evidence_items(result: CheckResult) -> list[tuple[str, datetime | None]]:
    """(source type, fetched_at) of each evidence item."""
    return [(item.source_type, item.fetched_at) for item in result.evidence]


def issues(report: HealthReport) -> list[HealthIssue]:
    return list(report.issues)


def issue_key(issue: HealthIssue) -> str:
    return issue.issue_key


def root_cause(issue: HealthIssue) -> str | None:
    return issue.root_cause


def check_ids(issue: HealthIssue) -> list[str]:
    return list(issue.check_ids)


def severity(issue: HealthIssue) -> str:
    return issue.severity


def effort(issue: HealthIssue) -> int:
    """Who can solve the issue (DOC 2.6): 1 Kuinn now, 2 the seller's answer, 3 new assets."""
    return issue.effort


def issue_priority(issue: HealthIssue) -> Decimal:
    return issue.priority


def recommendation(issue: HealthIssue) -> str:
    return issue.recommendation


def fix_field(issue: HealthIssue) -> str | None:
    """The field the issue's proposed fix targets, or None."""
    return None if issue.fix is None else issue.fix.target


def stored_fix_field(fix: object) -> str | None:
    """The fix target of a stored `health_issues.fix` (the `ProposedFix` JSON), or None."""
    if not isinstance(fix, Mapping):
        return None
    target = fix.get("target")
    return target if isinstance(target, str) else None


def fix_request_target(fix: FixRequest) -> str:
    return fix.target


def fix_request_issue_keys(fix: FixRequest) -> list[str]:
    return list(fix.issue_keys)


def stored_report(report: HealthReport) -> dict[str, Any]:
    """The report as `health_scans.report` stores it: JSON, without `agent_runs` or `keywords`."""
    return report.model_dump(mode="json", exclude=set(STORED_EXCLUDE))


def stored_evidence(raw: object, check_id: str) -> list[tuple[str, datetime | None]]:
    """(text, fetched_at) of one check's evidence in a stored `health_scans.report`; empty when
    there is no report, it does not read as today's, or the check is not in it."""
    if raw is None:
        return []
    try:
        result = check_results(HealthReport.model_validate(raw)).get(check_id)
    except ValidationError:
        return []
    return [] if result is None else [(item.text, item.fetched_at) for item in result.evidence]


def readable_stored(raw: object) -> bool:
    """Whether a stored `health_scans.report` reads as today's report. A report stored before the
    v1.1 split (flat `score`/`band`, no `content_quality`) does not: the API shows its summary
    without the report and a fix from it fails closed, so the seller scans again. Prod has none
    (every prod scan before v1.1 ended `unavailable`)."""
    try:
        HealthReport.model_validate(raw)
    except ValidationError:
        return False
    return True


def summary_columns(report: HealthReport) -> Mapping[str, Any]:
    """The `health_scans` summary columns a stored report fills (`add_finished` keywords).

    `score`, `coverage` and `confidence` hold Content Quality, and `band` holds `overall` (the
    worse of the content band and the compliance state, so a compliance gate still reads
    `critical`; 0046 adds no `overall` column). 0046 adds Content Quality's own band and the
    compliance section (`compliance_columns`). `category_pack_version` is the request's, not
    the report's: the store adds it."""
    quality = report.content_quality
    return {
        **compliance_columns(report),
        "engine_version": report.engine_version,
        "checks_version": report.checks_version,
        "model_versions": dict(report.model_versions),
        "score": quality.score,
        "band": report.overall,
        "coverage": quality.coverage,
        "confidence": quality.confidence,
        "hard_gates": list(report.hard_gates),
        "not_measured": list(report.not_measured),
        "data_as_of": report.data_as_of,
        "report": stored_report(report),
    }


def compliance_columns(report: object) -> dict[str, Any]:
    """The 0046 v1.1 summary columns: `content_band`, `compliance_score`, `compliance_state` and
    `compliance_coverage`. A report without a part (an object of another shape) gives None for
    it, and the compliance three are all None unless the section carries its state and
    coverage, as `ck_health_scans_compliance` pairs them (its score may be None alone)."""
    quality = getattr(report, "content_quality", None)
    band = getattr(quality, "band", None)
    section = getattr(report, "compliance_status", None)
    state = getattr(section, "state", None)
    coverage = getattr(section, "coverage", None)
    paired = state in COMPLIANCE_STATES and _fraction(coverage) is not None
    score = getattr(section, "score", None)
    return {
        "content_band": band if band in CONTENT_BANDS else None,
        "compliance_score": _score(score) if paired else None,
        "compliance_state": state if paired else None,
        "compliance_coverage": _fraction(coverage) if paired else None,
    }


def _fraction(value: object) -> Decimal | None:
    number = _decimal(value)
    return number if number is not None and 0 <= number <= 1 else None


def _score(value: object) -> Decimal | None:
    number = _decimal(value)
    return number if number is not None and 0 <= number <= 100 else None


def _decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, Decimal | int | float):
        return None
    number = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    return number if number.is_finite() else None


def result_columns(check_id: str, result: CheckResult) -> dict[str, Any]:
    """A `health_check_results` row's columns (without its scan) for one check result."""
    return {
        "check_id": check_id,
        "dimension": check_id[0],
        "result": result.result,
        "score": result.score,
        "status": result.status,
        "evidence": [e.model_dump(mode="json") for e in result.evidence],
        "source": result.source,
    }


def issue_columns(issue: HealthIssue) -> dict[str, Any]:
    """A `health_issues` row's columns (without its scan and Inbox link) for one issue."""
    return {
        "issue_key": issue.issue_key,
        "check_ids": list(issue.check_ids),
        "severity": issue.severity,
        "impact": issue.impact,
        "confidence": issue.confidence,
        "effort": issue.effort,
        "priority": issue.priority,
        "root_cause": issue.root_cause,
        "label": issue.label,
        "recommendation": issue.recommendation,
        "fix": None if issue.fix is None else issue.fix.model_dump(mode="json"),
    }
