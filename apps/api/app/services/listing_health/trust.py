"""Trust a scan's `HealthReport` before storing it (v2-3 T9; AC3; CD4 reversed, Week 1 realign).

`check_report(report, request, *, defs_hard_gates, keywords=False)` returns the report,
re-validated through JSON, with its keyword part (v2-6) split off first. With `keywords` (the
scan stores a set: `KEYWORDS_ENABLED` on and a keyword target) the part is checked apart and
dropped alone when it fails (`keyword_part`; a part that breaks the contract usually fails inside
the engine already, see there); without, it is dropped unchecked and unlogged (nothing would
store it),
or the reason it is not trusted (a short code for logs; the scan then ends `failed`). It mirrors
`generation_result.check_result`: nothing the engine says is stored before these rules pass.

The rules (`issue_rules`, shared with the creation gate's check, M5-01):
- `schema`: the object is not a report, or its JSON does not validate (an unknown severity, a
  NaN score, a contract rule);
- `ref`: the report names another listing than the one sent;
- `version`: another `checks_version` than the one sent;
- `unknown_check`: a check result names a check that was not sent;
- `issues`: more than 50 issues;
- `issue_check`: an issue with no check id, or naming a check that was not sent (the mirror reads
  `sorted(check_ids)[0]`);
- `hard_gate`: a hard gate that is not a hard-gate check of the definitions;
- `agent`: more than `MAX_AGENT_RUNS` records, or a record of another agent than `health`;
- `echo`: a backend-owned check that was sent a finding comes back with another result, status or
  score (a model never overrules the rules engine, invariant 2). The one exception is the stale
  rule (TL:164-165): C01 or C02 may come back `no_data` when the sent finding was fetched more
  than 24 h before `as_of`;
- `hard_gate_missing`: a sent finding fails a hard-gate check and the report does not list it.
  The same stale rule applies (DOC 2.4 rule 2, stale data never gates): a failing C01 or C02
  fetched more than 24 h before `as_of` that the report gives as `no_data` need not be listed; a
  stale failure the report still echoes as `fail` must be;
- `observed`: `marketplace_observed` evidence carries a `fetched_at` the backend never sent, or
  one later than `as_of`;
- `judge_label`: a judge check carries evidence other than `kuinn_inferred` or `unavailable`.

Every report field is read through `report_fields`.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    JUDGE_SOURCE_TYPES,
    MAX_AGENT_RUNS,
    CheckDef,
    CheckResult,
    DeterministicFinding,
    EvaluateRequest,
    HealthReport,
)
from pydantic import BaseModel, ValidationError

from app.core.run_tags import RunTags
from app.services.listing_health import report_fields as rf
from app.services.listing_health.keyword_part import split_keywords, trusted_keywords

__all__ = [
    "HEALTH_AGENT",
    "MAX_SCAN_ISSUES",
    "STALE_AFTER",
    "check_report",
    "issue_rules",
    "sent_fetched_at",
    "stamp_health_record",
]

HEALTH_AGENT: Final = "health"
MAX_SCAN_ISSUES: Final = 50
STALE_AFTER: Final = timedelta(hours=24)
STALE_CHECKS: Final = frozenset({"C01", "C02"})


def stamp_health_record(
    record: AgentRunRecord,
    *,
    tenant_id: UUID,
    job_id: UUID,
    request_id: str,
    listing_id: UUID | None,
    claim_started_at: datetime,
    now: datetime,
    tags: RunTags,
) -> AgentRunRecord:
    """A scan record's identity from the job, never from the pipeline (`stamp_record`'s rule:
    a `started_at` outside the claim is the claim's), with the job's cost tags (0046: the
    feature, the marketplace and the SKU; a scan stores no `product_id`, a snapshot has no
    product, so the SKU is its own tag)."""
    started = record.started_at
    if not claim_started_at <= started <= now:
        started = claim_started_at
    return tags.apply(record).model_copy(
        update={
            "tenant_id": tenant_id,
            "product_id": None,
            "listing_id": listing_id,
            "listing_version_id": None,
            "job_id": job_id,
            "request_id": request_id,
            "started_at": started,
        }
    )


def sent_fetched_at(request: EvaluateRequest) -> frozenset[datetime]:
    """Every `fetched_at` the backend sent: the ref's, each finding's and its evidence's."""
    out: set[datetime] = set()
    if request.ref.fetched_at is not None:
        out.add(request.ref.fetched_at)
    for finding in request.deterministic_findings:
        if finding.fetched_at is not None:
            out.add(finding.fetched_at)
        out.update(e.fetched_at for e in finding.evidence if e.fetched_at is not None)
    return frozenset(out)


def _stale_no_data(finding: DeterministicFinding, got: CheckResult | None, as_of: datetime) -> bool:
    """TL:164-165: C01 or C02 fetched more than `STALE_AFTER` before `as_of`, and the report
    gives it `no_data` (stale data is unmeasured, never a pass or a fail)."""
    return (
        finding.check_id in STALE_CHECKS
        and finding.fetched_at is not None
        and as_of - finding.fetched_at > STALE_AFTER
        and got is not None
        and rf.result_kind(got) == "no_data"
    )


def _echo_breaks(
    report: HealthReport, findings: Sequence[DeterministicFinding], as_of: datetime
) -> bool:
    results = rf.check_results(report)
    for finding in findings:
        if finding.check_id not in BACKEND_OWNED_CHECKS:
            continue
        got = results.get(finding.check_id)
        if got is None:
            return True
        if _stale_no_data(finding, got, as_of):
            continue
        if (rf.result_kind(got), rf.result_status(got), rf.result_score(got)) != (
            finding.result,
            finding.status,
            finding.score,
        ):
            return True
    return False


def issue_rules(
    report: HealthReport,
    checks: Mapping[str, CheckDef],
    checks_version: int,
    *,
    findings: Sequence[DeterministicFinding],
    as_of: datetime,
    hard_gate_ids: Collection[str],
    sent_fetched: Collection[datetime],
) -> str | None:
    """The first rule `report` breaks against what was sent (module docstring), or None."""
    if rf.checks_version(report) != checks_version:
        return "version"
    results = rf.check_results(report)
    if any(check_id not in checks for check_id in results):
        return "unknown_check"
    issues = rf.issues(report)
    if len(issues) > MAX_SCAN_ISSUES:
        return "issues"
    for issue in issues:
        ids = rf.check_ids(issue)
        if not ids or any(check_id not in checks for check_id in ids):
            return "issue_check"
    keys = [rf.issue_key(issue) for issue in issues]
    if len(keys) != len(set(keys)):
        return "issue_key"
    gates = rf.hard_gates(report)
    if any(gate not in hard_gate_ids for gate in gates):
        return "hard_gate"
    records = rf.agent_runs(report)
    if len(records) > MAX_AGENT_RUNS or any(r.agent_name != HEALTH_AGENT for r in records):
        return "agent"
    if _echo_breaks(report, findings, as_of):
        return "echo"
    missing = (
        f
        for f in findings
        if f.check_id in hard_gate_ids
        and f.status == "fail"
        and f.check_id not in gates
        and not _stale_no_data(f, results.get(f.check_id), as_of)  # DOC 2.4 rule 2
    )
    if next(missing, None) is not None:
        return "hard_gate_missing"
    for check_id, result in results.items():
        judge = checks[check_id].check_type == "judge"
        for source_type, fetched_at in rf.evidence_items(result):
            if judge and source_type not in JUDGE_SOURCE_TYPES:
                return "judge_label"
            if source_type == "marketplace_observed" and (
                fetched_at is None or fetched_at not in sent_fetched or fetched_at > as_of
            ):
                return "observed"
    return None


def _revalidate(report: object, *, keywords: bool) -> HealthReport | None:
    """The report through JSON. Its keyword part (v2-6) is split off first and, with `keywords`,
    checked on its own (`keyword_part`), so a bad part is dropped and never fails the report."""
    if not isinstance(report, BaseModel):
        return None
    try:
        raw = json.loads(report.model_dump_json())
        if not isinstance(raw, dict):
            return None
        core, part = split_keywords(raw)
        checked = HealthReport.model_validate_json(json.dumps(core))
    except (ValidationError, ValueError, TypeError):
        return None
    intel = trusted_keywords(part) if keywords else None
    return checked if intel is None else checked.model_copy(update={"keywords": intel})


def check_report(
    report: object,
    request: EvaluateRequest,
    *,
    defs_hard_gates: Collection[str],
    keywords: bool = False,
) -> HealthReport | str:
    """The trusted report, or why it is not trusted (module docstring)."""
    checked = _revalidate(report, keywords=keywords)
    if checked is None:
        return "schema"
    if rf.listing_ref(checked) != request.ref:
        return "ref"
    reason = issue_rules(
        checked,
        {c.check_id: c for c in request.checks},
        request.checks_version,
        findings=request.deterministic_findings,
        as_of=request.as_of,
        hard_gate_ids=frozenset(defs_hard_gates),
        sent_fetched=sent_fetched_at(request),
    )
    return checked if reason is None else reason
