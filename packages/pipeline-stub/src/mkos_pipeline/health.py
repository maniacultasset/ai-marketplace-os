"""The stub `evaluate_listing` (v2-0 T6, M1-02): deterministic, no clock, no I/O beyond its fixture.

It scores the request's checks from the golden report (`fixtures/health_report.json`, a copy of
the contract's `HealthReport.json`), so the golden request gives the golden report plus the stub's
keyword part. On top of it:

- **Echo.** Every backend-owned check (`BACKEND_OWNED_CHECKS`) with a sent deterministic finding
  takes that finding's result, score, status and evidence, so a stub scan never contradicts the
  backend (v2-3 trust rules). A failing hard-gate check goes into `hard_gates` with one Critical
  issue.
- **Stale data from the data.** A sent C01 or C02 finding fetched more than 24 h before
  `request.as_of` makes C01 and C02 `no_data` and caps confidence at `medium` (TL:164-165).
- **Honest labels.** Judge evidence is `kuinn_inferred` (or `unavailable`); code evidence is
  `kuinn_draft` on a draft and `marketplace_observed` at the ref's `fetched_at` on a snapshot.
- **Scores** follow the TL 2.4 formulas over the request's weights, to one decimal: Content
  Quality over T S A K only, Compliance & Status over C only (v1.1, DOC:146-147), and `overall`
  the worse of the two.
- **Keywords** (v2-6): a small keyword part built from the request (`health_keywords.py`); none for
  a listing with no content to judge.
- **Category pack**: a sent `category_pack_version` is named in `model_versions` as the engine does
  (`category_pack`: `<category>/v<version>`). The stub reads no pack, so no score changes.

Title markers drive the backend's edge cases:

- `[no-data]`: every judge check is `no_data` (as for a listing with no content at all);
- `[n/a]`: K06 is `not_applicable`;
- `[hard-gate]`: T06 (a title claim, a code check, not backend-owned) fails, so the content band
  and `overall` are `critical`;
- `[weak-title]` (v2-3): one High `content_quality` issue on the title's first judge check sent
  (T02, else T01), the judge's "the title reads weakly" with no V1 code behind it;
- `[raise]`: raises.

A title ending with the stub `propose_fix` suffix (`FIXED_TITLE_SUFFIX`, " - stub fix") is a title
the stub fix rewrote: the golden issues on the checks that fix targets (`FIXED_TITLE_CHECKS`, the
T03 "missing fit" issue) are left out, so a stub verify scan of a fix the marketplace shows can end
`verified_live` (v2-5). The checks, scores and band are unchanged; every other title gets the
golden issues as before.

`ENGINE_VERSION` is the fixture's `engine_version`, as the real engine exports its own.

`agent_runs` stays empty until the `health` agent and `evaluate` trigger exist (v2-0 PR-C).
`LAST_REQUEST` keeps the last request so tests can assert what the backend sent.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from importlib.resources import files
from typing import Final

from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    COMPLIANCE_DIMENSION,
    CONTENT_DIMENSIONS,
    MAX_NOTE_TEXT,
    CheckDef,
    CheckResult,
    ComplianceState,
    ComplianceStatus,
    ContentQuality,
    CoverageNote,
    DeterministicFinding,
    DimensionResult,
    EvaluateRequest,
    EvidenceItem,
    HealthBand,
    HealthConfidence,
    HealthIssue,
    HealthReport,
    band_for_score,
    overall_band,
    status_for_score,
)
from mkos_schemas.jobs import ModelCredentials

from .health_keywords import keyword_part

# the real engine's `mkos_pipeline.health.ENGINE_VERSION`: the `engine_version` every report
# carries (the golden fixture's), which the backend's scan reuse matches on
ENGINE_VERSION: Final = "health-1.0"
PROMPT_VERSION: Final = "health/stub"
MODEL_VERSIONS: Final = {"judge": "stub", "prompt": PROMPT_VERSION}
PACK_VERSION_KEY: Final = "category_pack"  # the engine's `health.report.PACK_VERSION_KEY`
STALE_AFTER: Final = timedelta(hours=24)
STALE_CHECKS: Final = ("C01", "C02")
HARD_GATE_MARKER_CHECK: Final = "T06"
WEAK_TITLE_CHECKS: Final = ("T02", "T01")
FIXED_TITLE_SUFFIX: Final = " - stub fix"  # `mkos_pipeline.fix.SUFFIX`
FIXED_TITLE_CHECKS: Final = frozenset({"T03"})
NOT_APPLICABLE_MARKER_CHECK: Final = "K06"
UNTEMPLATED_JUDGE_SCORE: Final = 75
UNTEMPLATED_CODE_SCORE: Final = 80
ONE_PLACE: Final = Decimal("0.1")

LAST_REQUEST: EvaluateRequest | None = None


def _template() -> HealthReport:
    raw = files("mkos_pipeline").joinpath("fixtures/health_report.json").read_text(encoding="utf-8")
    return HealthReport.model_validate(json.loads(raw))


def _versions(request: EvaluateRequest) -> dict[str, str]:
    version, category = request.listing.category_pack_version, request.ref.category
    if version is None or not category:
        return dict(MODEL_VERSIONS)
    return {**MODEL_VERSIONS, PACK_VERSION_KEY: f"{category}/v{version}"}


def _round(value: Decimal) -> Decimal:
    return value.quantize(ONE_PLACE, rounding=ROUND_HALF_UP)


def _has_content(request: EvaluateRequest) -> bool:
    listing = request.listing
    return any(
        (
            listing.title,
            listing.bullets,
            listing.description,
            listing.backend_terms,
            listing.attributes,
        )
    )


def _stale_checks(
    request: EvaluateRequest, findings: dict[str, DeterministicFinding]
) -> frozenset[str]:
    """The stale rule is each finding's own (as the engine's `is_stale`): C01 of a listing just
    found gone is measured, though C02 still speaks of the old stored row."""
    stale = set()
    for check_id in STALE_CHECKS:
        finding = findings.get(check_id)
        fetched = None if finding is None else finding.fetched_at
        if fetched is not None and request.as_of - fetched > STALE_AFTER:
            stale.add(check_id)
    return frozenset(stale)


def _labelled(
    check: CheckDef, request: EvaluateRequest, items: list[EvidenceItem]
) -> list[EvidenceItem]:
    """Honest labels: a judge never calls its own text observed (`kuinn_inferred`), and a
    snapshot's code evidence was observed on the marketplace at the ref's read time."""
    out: list[EvidenceItem] = []
    for item in items:
        data = item.model_dump()
        if check.check_type == "judge":
            if item.source_type != "unavailable":
                data.update(source_type="kuinn_inferred", fetched_at=None)
        elif request.ref.source != "kuinn_draft" and item.source_type == "kuinn_draft":
            data.update(source_type="marketplace_observed", fetched_at=request.ref.fetched_at)
        out.append(EvidenceItem.model_validate(data))
    return out


def _unmeasured(check: CheckDef, text: str) -> CheckResult:
    item = EvidenceItem(text=text, source_type="unavailable")
    return CheckResult(
        id=check.check_id, result="no_data", evidence=[item], source=check.check_type
    )


def _scored(check: CheckDef, request: EvaluateRequest, score: int, text: str) -> CheckResult:
    evidence = _labelled(check, request, [EvidenceItem(text=text, source_type="kuinn_draft")])
    return CheckResult(
        id=check.check_id,
        result="score",
        score=score,
        status=status_for_score(score),
        evidence=evidence,
        source=check.check_type,
    )


def _result(
    check: CheckDef,
    request: EvaluateRequest,
    template: dict[str, CheckResult],
    findings: dict[str, DeterministicFinding],
    *,
    stale: frozenset[str],
    no_judge: bool,
) -> CheckResult:
    check_id = check.check_id
    title = request.listing.title or ""
    if check_id in stale:
        return _unmeasured(check, "Status data is older than 24 hours")
    finding = findings.get(check_id)
    if finding is not None and check_id in BACKEND_OWNED_CHECKS:
        return CheckResult(
            id=check_id,
            result=finding.result,
            score=finding.score,
            status=finding.status,
            evidence=finding.evidence,
            source="code",
        )
    if no_judge and check.check_type == "judge":
        return _unmeasured(check, "No content to judge")
    if check_id == NOT_APPLICABLE_MARKER_CHECK and "[n/a]" in title:
        item = EvidenceItem(text="Not applicable to this listing", source_type="unavailable")
        return CheckResult(
            id=check_id, result="not_applicable", evidence=[item], source=check.check_type
        )
    if check_id == HARD_GATE_MARKER_CHECK and "[hard-gate]" in title:
        return _scored(check, request, 0, "A title claim is not backed by a fact")
    known = template.get(check_id)
    if known is not None:
        # validated again (never `model_copy`): the request's check type sets the labels
        return CheckResult.model_validate(
            {
                **known.model_dump(),
                "evidence": [e.model_dump() for e in _labelled(check, request, known.evidence)],
                "source": check.check_type,
            }
        )
    if check.check_type == "judge":
        return _scored(check, request, UNTEMPLATED_JUDGE_SCORE, "The stub's fixed judgement")
    return _scored(check, request, UNTEMPLATED_CODE_SCORE, "The stub's fixed code result")


def _dimension(
    request: EvaluateRequest, dimension: str, results: dict[str, CheckResult]
) -> tuple[DimensionResult, Decimal | None, bool]:
    """The dimension result, its unrounded score (None with no scored check), and whether it has
    an applicable check (TL 2.4: D over scored checks; coverage over scored + no_data)."""
    defs = [c for c in request.checks if c.dimension == dimension]
    scored = [
        (c.weight, results[c.check_id]) for c in defs if results[c.check_id].result == "score"
    ]
    missing = sum((c.weight for c in defs if results[c.check_id].result == "no_data"), Decimal(0))
    scored_weight = sum((w for w, _ in scored), Decimal(0))
    score: Decimal | None = None
    if scored and scored_weight > 0:
        score = sum((w * Decimal(r.score or 0) for w, r in scored), Decimal(0)) / scored_weight
    applicable = scored_weight + missing
    coverage = scored_weight / applicable if applicable > 0 else Decimal(0)
    weight = next(d.weight for d in request.dimensions if d.dimension == dimension)
    result = DimensionResult(
        dimension=dimension,
        score=None if score is None else _round(score),
        weight=weight,
        coverage=_round(coverage),
        checks=[results[c.check_id] for c in defs],
    )
    return result, score, applicable > 0


def _confidence(
    request: EvaluateRequest, results: dict[str, CheckResult], coverage: Decimal, *, stale: bool
) -> tuple[HealthConfidence, list[str]]:
    """TL 2.4 over the content checks: high at coverage >= 0.85 with judge checks <= 40% of the
    scored weight; low under 0.6 coverage or above 70% judge weight; stale status data caps it at
    medium (TL:164-165). With the plain-words reasons (DOC:161)."""
    weights = {c.check_id: c.weight for c in request.checks}
    scored = [
        cid for cid, r in results.items() if r.result == "score" and cid[0] in CONTENT_DIMENSIONS
    ]
    total = sum((weights[cid] for cid in scored), Decimal(0))
    judge = sum((weights[cid] for cid in scored if results[cid].source == "judge"), Decimal(0))
    share = judge / total if total > 0 else Decimal(1)
    reasons = [f"Based on {int(coverage * 100)}% of the checks"] if coverage < 1 else []
    if share > Decimal("0.4"):
        reasons.append("More than 40% of this score comes from model-judged checks")
    if stale:
        reasons.append("Status data is older than 24 hours")
    if coverage < Decimal("0.6") or share > Decimal("0.7"):
        return "low", reasons
    if coverage >= Decimal("0.85") and share <= Decimal("0.4") and not stale:
        return "high", reasons
    return "medium", reasons


def _coverage_notes(results: dict[str, CheckResult]) -> list[CoverageNote]:
    """Every content check that did not count, with its first evidence text (DOC:160)."""
    return [
        CoverageNote(
            check=cid,
            reason=r.result,  # the filter below keeps no_data and not_applicable
            # evidence text runs to MAX_EVIDENCE_TEXT; a note holds at most MAX_NOTE_TEXT
            text=(r.evidence[0].text.strip()[:MAX_NOTE_TEXT] if r.evidence else "")
            or "Not measured",
        )
        for cid, r in results.items()
        if cid[0] in CONTENT_DIMENSIONS and r.result in ("no_data", "not_applicable")
    ]


def _compliance_state(
    results: dict[str, CheckResult], hard_gates: list[str], issues: list[HealthIssue]
) -> ComplianceState:
    """DOC:147: blocked on a C gate; issues on any C warning or error or an issue naming a C
    check; else clear."""
    if any(g[0] == COMPLIANCE_DIMENSION for g in hard_gates):
        return "blocked"
    c_results = [r for cid, r in results.items() if cid[0] == COMPLIANCE_DIMENSION]
    named = any(cid[0] == COMPLIANCE_DIMENSION for i in issues for cid in i.check_ids)
    if named or any(r.status in ("warn", "fail") for r in c_results):
        return "issues"
    return "clear"


def _gate_issue(check: CheckDef, result: CheckResult) -> HealthIssue:
    """A gate is a verified code or observed fail (a judge-only check never gates, DOC:153), so
    its issue is a confirmed violation at full confidence."""
    reason = result.evidence[0].text if result.evidence else f"check {check.check_id} fails"
    return HealthIssue(
        issue_key=f"{check.check_id.lower()}:hard_gate",
        check_ids=[check.check_id],
        severity="critical",
        impact=Decimal("1.0"),
        confidence=Decimal("1.0"),
        effort=1,
        priority=Decimal("1.0"),
        label="confirmed_violation",
        recommendation=f"Fix what fails {check.check_id}: {reason}"[:1000],
    )


def _weak_title_issue(request: EvaluateRequest) -> list[HealthIssue]:
    """`[weak-title]`: one High judge issue on the first title judge check the request sends."""
    if "[weak-title]" not in (request.listing.title or ""):
        return []
    sent = {c.check_id for c in request.checks}
    check_id = next((c for c in WEAK_TITLE_CHECKS if c in sent), None)
    if check_id is None:
        return []
    return [
        HealthIssue(
            issue_key=f"{check_id.lower()}:weak_title",
            check_ids=[check_id],
            severity="high",
            impact=Decimal("0.6"),
            confidence=Decimal("0.7"),
            effort=1,
            priority=Decimal("0.42"),
            label="content_quality",
            recommendation="Say what the product is and who it is for in the title.",
        )
    ]


async def evaluate_listing(request: EvaluateRequest, credentials: ModelCredentials) -> HealthReport:
    global LAST_REQUEST
    LAST_REQUEST = request
    del credentials  # the stub calls no model
    title = request.listing.title or ""
    if "[raise]" in title:
        raise RuntimeError("stub evaluate_listing failure")
    template = _template()
    template_checks = {c.id: c for dim in template.dimensions for c in dim.checks}
    findings = {f.check_id: f for f in request.deterministic_findings}
    stale = _stale_checks(request, findings)
    no_judge = "[no-data]" in title or not _has_content(request)
    results = {
        c.check_id: _result(c, request, template_checks, findings, stale=stale, no_judge=no_judge)
        for c in request.checks
    }

    dimensions: list[DimensionResult] = []
    weighted = Decimal(0)
    score_weight = Decimal(0)
    covered = Decimal(0)
    cover_weight = Decimal(0)
    c_score: Decimal | None = None
    c_coverage = Decimal(0)
    for dim_def in request.dimensions:
        result, raw_score, applicable = _dimension(request, dim_def.dimension, results)
        dimensions.append(result)
        if dim_def.dimension == COMPLIANCE_DIMENSION:
            # its own section: never in the Content Quality score (DOC:146-147)
            c_score, c_coverage = result.score, result.coverage
            continue
        if raw_score is not None:
            weighted += dim_def.weight * raw_score
            score_weight += dim_def.weight
        if applicable:
            covered += dim_def.weight * result.coverage
            cover_weight += dim_def.weight
    score = _round(weighted / score_weight) if score_weight > 0 else None
    coverage = _round(covered / cover_weight) if cover_weight > 0 else Decimal(0)

    # CheckDef refuses a judge-only hard gate, so every gate here is a code result
    gates = [c for c in request.checks if c.hard_gate and results[c.check_id].status == "fail"]
    hard_gates = [c.check_id for c in gates]
    fixed = title.rstrip().endswith(FIXED_TITLE_SUFFIX.strip())
    kept = [
        issue
        for issue in template.issues
        if not (fixed and FIXED_TITLE_CHECKS & set(issue.check_ids))
        and all(
            cid in results and results[cid].result == "score" and results[cid].status != "pass"
            for cid in issue.check_ids
        )
    ]
    issues = (
        [_gate_issue(c, results[c.check_id]) for c in gates] + _weak_title_issue(request) + kept
    )
    content_gate = any(g[0] in CONTENT_DIMENSIONS for g in hard_gates)
    band: HealthBand = "critical" if content_gate else band_for_score(score)
    state = _compliance_state(results, hard_gates, issues)
    confidence, reasons = _confidence(request, results, coverage, stale=bool(stale))
    return HealthReport(
        listing_ref=request.ref,
        engine_version=template.engine_version,
        checks_version=request.checks_version,
        model_versions=_versions(request),
        content_quality=ContentQuality(
            score=score,
            band=band,
            coverage=coverage,
            confidence=confidence,
            coverage_notes=_coverage_notes(results),
            confidence_reasons=reasons,
        ),
        compliance_status=ComplianceStatus(
            score=c_score,
            state=state,
            coverage=c_coverage,
            checks=[c.check_id for c in request.checks if c.dimension == COMPLIANCE_DIMENSION],
        ),
        overall=overall_band(band, state),
        hard_gates=hard_gates,
        dimensions=dimensions,
        issues=issues,
        not_measured=template.not_measured,
        data_as_of=template.data_as_of,
        agent_runs=[],
        keywords=None if no_judge else keyword_part(request),
    )
