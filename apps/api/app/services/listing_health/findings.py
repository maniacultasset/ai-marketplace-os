"""Deterministic findings: the backend's own check results sent with every scan (v2-3 T7, T8;
AC2; D9, D13, D14; V2:105-106).

The engine echoes these checks (`BACKEND_OWNED_CHECKS`: A01, A03, A08, C01-C05), so this module
is the one place their results are computed. Pure: it imports only `mkos_schemas`, the stdlib,
the rules engine's pure helpers and the neutral `app.adapters.snapshots` (`.importlinter`
`listing-health-pure`).

- **Map** (`check_for`): a rules item lands on one check: A01 for `MISSING_ATTRIBUTE` and
  `REQUIRED_FIELD_MISSING`, A03 for `VALUE_NOT_ALLOWED` (and `PATTERN_MISMATCH` on an
  `attributes.` or `facts.` field), A08 for the three identifier codes, C03 for anything else. A
  schema (PTD) item lands on C05 and also on its A01/A03/A08 check by the same table.
- **Score**: a check with any ERROR item fails (0), with WARNING items only warns (50), with none
  passes (100) (V2:162, :172). Recommendations (`is_recommendation`) never count. The finding's
  `error_code` is its first ERROR item's code (else its first WARNING's); evidence is at most 20
  item messages of 500 characters, sorted, so the same input gives the same output.
- **Draft** (`draft_findings`): C01, C02 and C04 are `not_applicable` (V2:280); A01/A03/A08/C03
  are `no_data` when the rules could not run. `schema_report` is the marketplace check as V1 runs
  it before approval (`adapter_check.check_source`), which runs with or without a stored PTD.
  With no PTD stored (`schema_stored` False) only its blocking (ERROR) items count: what V1
  blocks a draft on (a missing barcode is IDENTIFIER_MISSING, so A08 and C05 fail) is never
  hidden, a clean check is not a schema pass (C05 `no_data`), and a draft V1 does not block
  gets the same findings as with no check at all. `CATEGORY_NOT_MAPPED` does not count then: it
  is Kuinn's category gate (no mapping yet, or a bottomwear type that waits for its PTD), not a
  fault in the draft, so such a draft reads C05 `no_data` ("Kuinn does not check this category
  against the marketplace yet") unless another blocking item fails it. The C05 `no_data` text
  says why: the check could not run, the category is not checked yet, or no PTD is stored.
- **Snapshot** (`snapshot_findings`): C01 from the statuses (suppressed, or not `BUYABLE`, fails),
  or from the scan's own live read when that found the listing gone (`Missing`; the rule is in
  `app.workers.scan_refresh`): C01 then fails, observed at that read and not at the row's time.
  One size gone changes no verdict: C01 only names it;
  C02 from the marketplace issues (Week 1 item 6, DOC:120, :239: from the row's normalised errors
  when it has them, a blocking one fails and any other warns, with their plain texts as evidence;
  the raw severities stay a floor, so a list cut to fit its column never scores better than the
  raw issues; a row without them, written before 0046, scores from the raw severities alone),
  C05 from the PTD schema items, A01/A03/A08/C03 from the rules
  view of the stored content (`no_data` when the content cannot be checked, never a pass), C04
  from the approval the scan's own live read found (`Approval`: `open` passes, `approval_required`
  and `not_eligible` fail), `no_data` when it was not asked or gave no clear answer: a
  `BUYABLE` status is not taken as proof of approval (C01 already scores it). The approval is no
  part of the row, but like C01 and C02 it is dated at the row the scan evaluates (a re-read that
  changed nothing keeps the row, under 24 hours old), so an unchanged listing keeps its input
  digest and its scan is copied, not paid again. An imported listing has no product facts,
  so its `UNSUPPORTED_CLAIM` items are dropped. A check the marketplace's capability matrix cannot measure (Week 1 item 6, DOC:335:
  C01 without `read_listing`, C02 without `read_issues`, C04 without `catalog_search`, C05
  without `schema_source`) is `no_data` with the matrix's reason. Every snapshot finding is
  evidence observed on the marketplace at the row's `fetched_at`.

`FindingSet.items` keeps the source item of each check (its first ERROR, else its first WARNING),
so the Inbox mirror has a field and a code for a warn-only check too.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    MAX_EVIDENCE_ITEMS,
    MAX_EVIDENCE_TEXT,
    DeterministicFinding,
    EvidenceItem,
    SourceType,
)

from app.adapters.snapshots import Approval
from app.services.rules_engine.template import is_recommendation

__all__ = [
    "BE_FINDING_CHECKS",
    "DRAFT_NOT_APPLICABLE",
    "FINDING_MAP",
    "FindingSet",
    "Missing",
    "NormalisedIssue",
    "SnapshotSignals",
    "approval_in",
    "check_for",
    "draft_findings",
    "missing_in",
    "normalised_issues",
    "snapshot_findings",
]

Origin = Literal["rules", "schema"]

BE_FINDING_CHECKS: Final = BACKEND_OWNED_CHECKS
DRAFT_NOT_APPLICABLE: Final = frozenset({"C01", "C02", "C04"})
RULES_CHECK: Final = "C03"
SCHEMA_CHECK: Final = "C05"
STATUS_CHECK: Final = "C01"
ISSUES_CHECK: Final = "C02"
APPROVAL_CHECK: Final = "C04"
CONTENT_CHECKS: Final = frozenset({"A01", "A03", "A08", RULES_CHECK})
FACT_ROOTS: Final = ("attributes.", "facts.")
BUYABLE: Final = "BUYABLE"
FAIL_SCORE: Final = 0
WARN_SCORE: Final = 50
PASS_SCORE: Final = 100
NO_SCHEMA_STORED: Final = "No product type schema is stored"
MARKET_NOT_RUN: Final = "The marketplace check could not run"
CATEGORY_NOT_CHECKED: Final = "Kuinn does not check this category against the marketplace yet"
LISTING_GONE: Final = "The marketplace no longer has this listing"
SIZE_GONE: Final = "The marketplace no longer has this size: "  # then its SKU
# C04 when the marketplace was not asked. This text is in every such scan's input digest: a new
# wording would refuse a fix on each scan already stored, until it is scanned again
APPROVAL_NOT_CHECKED: Final = "Kuinn does not check category and brand approval yet"
# C04 by what the scan's live read found; the text alone names it, so `approval_in` reads it back
APPROVAL_TEXT: Final[Mapping[Approval, str]] = MappingProxyType(
    {
        "open": "The marketplace reports no category or brand restriction on this listing",
        "approval_required": "The marketplace says approval is required to list this product",
        "not_eligible": "The marketplace says this account is not eligible to list this product",
        "unknown": "The marketplace did not say if this listing has category and brand approval",
    }
)

# D14 exactly: the A-checks the backend owns, by error code
FINDING_MAP: Final[Mapping[ErrorCode, str]] = MappingProxyType(
    {
        ErrorCode.MISSING_ATTRIBUTE: "A01",
        ErrorCode.REQUIRED_FIELD_MISSING: "A01",
        ErrorCode.VALUE_NOT_ALLOWED: "A03",
        ErrorCode.IDENTIFIER_INVALID: "A08",
        ErrorCode.IDENTIFIER_MISSING: "A08",
        ErrorCode.IDENTIFIER_DUPLICATE: "A08",
    }
)


@dataclass(frozen=True, slots=True)
class FindingSet:
    """The findings to send, and the source item of each failing or warning check."""

    findings: tuple[DeterministicFinding, ...]
    items: Mapping[str, ErrorItem] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NormalisedIssue:
    """One stored normalised error as C02 reads it: whether it blocks, and its plain text."""

    blocking: bool
    text: str | None = None


@dataclass(frozen=True, slots=True)
class Missing:
    """What a scan's live read, at `at`, no longer found on the marketplace: the whole listing
    (`seller_sku` None), or the one size it read while the rest of the listing is still there."""

    at: datetime
    seller_sku: str | None = None


@dataclass(frozen=True, slots=True)
class SnapshotSignals:
    """What the marketplace said about a stored snapshot (the row's own columns). `normalised`
    is the row's `normalised_errors` read by `normalised_issues` (None: not recorded). `missing`
    is the scan's own live read, newer than the row, and `approval` what that read found of the
    category and brand approval (None: not asked)."""

    statuses: tuple[str, ...]
    suppressed: bool
    issue_severities: tuple[str, ...]
    fetched_at: datetime
    normalised: tuple[NormalisedIssue, ...] | None = None
    missing: Missing | None = None
    approval: Approval | None = None


def approval_in(evidence: Iterable[tuple[str, datetime | None]]) -> Approval | None:
    """The `Approval` a scan's stored C04 evidence was built from, or None (as `missing_in`)."""
    texts = {text for text, _at in evidence}
    return next((a for a, text in APPROVAL_TEXT.items() if text in texts), None)


def missing_in(evidence: Iterable[tuple[str, datetime | None]]) -> Missing | None:
    """The `Missing` a scan's stored C01 evidence (text, fetched_at) was built from, or None: the
    row does not hold it, so this is how the scan's request is built again."""
    for text, at in evidence:
        if at is not None and text == LISTING_GONE:
            return Missing(at)
        if at is not None and text.startswith(SIZE_GONE):
            return Missing(at, text.removeprefix(SIZE_GONE))
    return None


def normalised_issues(value: object) -> tuple[NormalisedIssue, ...] | None:
    """The stored `normalised_errors` jsonb as C02 reads it; total on any value. Not a list is
    None (not recorded). Fail closed: an entry blocks unless it says `blocking: false`."""
    if not isinstance(value, list):
        return None
    out: list[NormalisedIssue] = []
    for entry in value:
        one = entry if isinstance(entry, Mapping) else {}
        text = one.get("text")
        out.append(
            NormalisedIssue(
                blocking=one.get("blocking") is not False,
                text=text.strip()[:MAX_EVIDENCE_TEXT] if isinstance(text, str) else None,
            )
        )
    return tuple(out)


def _a_check(item: ErrorItem) -> str | None:
    code = item.error_code
    if code is ErrorCode.PATTERN_MISMATCH and item.field.startswith(FACT_ROOTS):
        return "A03"
    return FINDING_MAP.get(code)


def check_for(item: ErrorItem, origin: Origin) -> tuple[str, ...]:
    """The checks one item counts toward (module docstring, "Map")."""
    a_check = _a_check(item)
    if origin == "schema":
        return (SCHEMA_CHECK,) if a_check is None else (SCHEMA_CHECK, a_check)
    return (a_check,) if a_check is not None else (RULES_CHECK,)


def _sort_key(item: ErrorItem) -> tuple[int, str, str, str]:
    return (
        0 if item.severity is Severity.ERROR else 1,
        item.field,
        item.error_code.value,
        item.message,
    )


def _evidence(
    items: Sequence[ErrorItem], source_type: SourceType, fetched_at: datetime | None
) -> list[EvidenceItem]:
    return [
        EvidenceItem(
            text=item.message[:MAX_EVIDENCE_TEXT],
            source_type=source_type,
            fetched_at=fetched_at,
            field_path=item.field,
        )
        for item in items[:MAX_EVIDENCE_ITEMS]
    ]


def _note(text: str, source_type: SourceType, fetched_at: datetime | None) -> list[EvidenceItem]:
    return [EvidenceItem(text=text, source_type=source_type, fetched_at=fetched_at)]


def _unmeasured(
    check_id: str, kind: Literal["not_applicable", "no_data"], text: str
) -> DeterministicFinding:
    return DeterministicFinding(
        check_id=check_id,
        result=kind,
        evidence=[EvidenceItem(text=text, source_type="unavailable")],
    )


def _scored(
    check_id: str,
    items: Sequence[ErrorItem],
    *,
    source_type: SourceType,
    fetched_at: datetime | None,
    clean_text: str,
) -> tuple[DeterministicFinding, ErrorItem | None]:
    ordered = sorted(items, key=_sort_key)
    errors = [i for i in ordered if i.severity is Severity.ERROR]
    if errors:
        score, status, first = FAIL_SCORE, "fail", errors[0]
    elif ordered:
        score, status, first = WARN_SCORE, "warn", ordered[0]
    else:
        finding = DeterministicFinding(
            check_id=check_id,
            result="score",
            score=PASS_SCORE,
            status="pass",
            evidence=_note(clean_text, source_type, fetched_at),
            fetched_at=fetched_at,
        )
        return finding, None
    finding = DeterministicFinding(
        check_id=check_id,
        result="score",
        score=score,
        status=status,
        evidence=_evidence(ordered, source_type, fetched_at),
        error_code=first.error_code,
        fetched_at=fetched_at,
    )
    return finding, first


def _by_check(
    rules: Iterable[ErrorItem], schema: Iterable[ErrorItem]
) -> dict[str, list[ErrorItem]]:
    out: dict[str, list[ErrorItem]] = {}
    for origin, items in (("rules", rules), ("schema", schema)):
        for item in items:
            if is_recommendation(item):
                continue
            for check_id in check_for(item, origin):  # type: ignore[arg-type]
                out.setdefault(check_id, []).append(item)
    return out


def _content_findings(
    wanted: Collection[str],
    grouped: Mapping[str, list[ErrorItem]],
    *,
    source_type: SourceType,
    fetched_at: datetime | None,
) -> tuple[list[DeterministicFinding], dict[str, ErrorItem]]:
    findings: list[DeterministicFinding] = []
    items: dict[str, ErrorItem] = {}
    for check_id in sorted(wanted):
        text = (
            "The product type schema found no problem"
            if check_id == SCHEMA_CHECK
            else "The rules engine found no problem"
        )
        finding, first = _scored(
            check_id,
            grouped.get(check_id, ()),
            source_type=source_type,
            fetched_at=fetched_at,
            clean_text=text,
        )
        findings.append(finding)
        if first is not None:
            items[check_id] = first
    return findings, items


def draft_findings(
    report: ErrorReport | None,
    schema_report: ErrorReport | None,
    *,
    defs: Collection[str],
    schema_stored: bool = True,
) -> FindingSet:
    """The findings of a Kuinn draft: `report` is the rules engine's (None when the rules could
    not run: A01/A03/A08/C03 `no_data`, never a pass), `schema_report` the marketplace check's
    (None when it could not run: C05 `no_data`). `schema_stored` False: the check ran with no
    PTD, so only its ERROR items count, less `CATEGORY_NOT_MAPPED` (Kuinn's own category gate:
    no mapping, or a bottomwear type waiting for its PTD; the seller cannot fix it), and C05
    scores only when one is left. The C05 `no_data` text says why. Only checks in `defs` are
    sent."""
    wanted = BE_FINDING_CHECKS & frozenset(defs)
    market: list[ErrorItem] = [] if schema_report is None else list(schema_report.errors)
    gated = False
    if not schema_stored:
        gated = any(i.error_code is ErrorCode.CATEGORY_NOT_MAPPED for i in market)
        market = [
            i
            for i in market
            if i.severity is Severity.ERROR and i.error_code is not ErrorCode.CATEGORY_NOT_MAPPED
        ]
    grouped = _by_check(() if report is None else report.errors, market)
    scored = {c for c in wanted if c not in DRAFT_NOT_APPLICABLE}
    if report is None:
        scored -= CONTENT_CHECKS
    unproven = schema_report is None or (not schema_stored and not grouped.get(SCHEMA_CHECK))
    if unproven:
        scored.discard(SCHEMA_CHECK)
    findings, items = _content_findings(scored, grouped, source_type="kuinn_draft", fetched_at=None)
    for check_id in sorted(wanted & DRAFT_NOT_APPLICABLE):
        findings.append(_unmeasured(check_id, "not_applicable", "Not measured on a draft"))
    if report is None:
        for check_id in sorted(wanted & CONTENT_CHECKS):
            findings.append(_unmeasured(check_id, "no_data", "The rules could not run"))
    if unproven and SCHEMA_CHECK in wanted:
        note = NO_SCHEMA_STORED
        if schema_report is None:
            note = MARKET_NOT_RUN
        elif gated:
            note = CATEGORY_NOT_CHECKED
        findings.append(_unmeasured(SCHEMA_CHECK, "no_data", note))
    findings.sort(key=lambda f: f.check_id)
    return FindingSet(findings=tuple(findings), items=MappingProxyType(items))


def _status_finding(signals: SnapshotSignals) -> DeterministicFinding:
    observed, missing = signals.fetched_at, signals.missing
    if missing is not None and missing.seller_sku is None:
        observed = missing.at
        text, score, status = LISTING_GONE, FAIL_SCORE, "fail"
    elif signals.suppressed or BUYABLE not in signals.statuses:
        text = (
            "The marketplace suppresses this listing"
            if signals.suppressed
            else "The marketplace does not show this listing as buyable"
        )
        score, status = FAIL_SCORE, "fail"
    else:
        text, score, status = "The listing is buyable on the marketplace", PASS_SCORE, "pass"
    evidence = _note(text, "marketplace_observed", observed)
    if missing is not None and missing.seller_sku is not None:
        evidence += _note(SIZE_GONE + missing.seller_sku, "marketplace_observed", missing.at)
    return DeterministicFinding(
        check_id=STATUS_CHECK,
        result="score",
        score=score,
        status=status,
        evidence=evidence,
        fetched_at=observed,
    )


def _issue_evidence(text: str, signals: SnapshotSignals, observed: datetime) -> list[EvidenceItem]:
    """The summary note, then the normalised errors' plain texts (blocking first, deduplicated,
    at most `MAX_EVIDENCE_ITEMS` in all); a text the contract refuses is left out."""
    evidence = _note(text, "marketplace_observed", observed)
    ordered = sorted(signals.normalised or (), key=lambda i: not i.blocking)
    seen: set[str] = set()
    for issue in ordered:
        if len(evidence) >= MAX_EVIDENCE_ITEMS:
            break
        if not issue.text or issue.text in seen:
            continue
        seen.add(issue.text)
        try:
            evidence.append(
                EvidenceItem(
                    text=issue.text, source_type="marketplace_observed", fetched_at=observed
                )
            )
        except ValueError:  # a pydantic ValidationError is a ValueError: never fail a scan on it
            continue
    return evidence


def _issues_finding(signals: SnapshotSignals) -> DeterministicFinding:
    observed = signals.fetched_at
    levels = {s.upper() for s in signals.issue_severities}
    for issue in signals.normalised or ():  # the worse of the raw and the normalised verdict
        levels.add("ERROR" if issue.blocking else "WARNING")
    if "ERROR" in levels:
        text, score, status = "The marketplace reports an error on this listing", FAIL_SCORE, "fail"
    elif "WARNING" in levels:
        text, score, status = (
            "The marketplace reports a warning on this listing",
            WARN_SCORE,
            "warn",
        )
    else:
        text, score, status = "The marketplace reports no issue", PASS_SCORE, "pass"
    return DeterministicFinding(
        check_id=ISSUES_CHECK,
        result="score",
        score=score,
        status=status,
        evidence=_issue_evidence(text, signals, observed),
        fetched_at=observed,
    )


def _approval_finding(signals: SnapshotSignals) -> DeterministicFinding:
    if signals.approval is None or signals.approval == "unknown":
        why = APPROVAL_TEXT[signals.approval] if signals.approval else APPROVAL_NOT_CHECKED
        return _unmeasured(APPROVAL_CHECK, "no_data", why)
    ok = signals.approval == "open"
    observed = signals.fetched_at
    return DeterministicFinding(
        check_id=APPROVAL_CHECK,
        result="score",
        score=PASS_SCORE if ok else FAIL_SCORE,
        status="pass" if ok else "fail",
        evidence=_note(APPROVAL_TEXT[signals.approval], "marketplace_observed", observed),
        fetched_at=observed,
    )


def snapshot_findings(
    signals: SnapshotSignals,
    *,
    rules_view: ErrorReport | None,
    schema_items: Sequence[ErrorItem] | None,
    imported: bool,
    defs: Collection[str],
    unsupported: Mapping[str, str] = MappingProxyType({}),
) -> FindingSet:
    """The findings of a stored snapshot (module docstring, "Snapshot"). `unsupported` (Week 1
    item 6): check id -> reason for each check the marketplace's capability matrix cannot
    measure; each is `no_data` with that reason instead of a score."""
    gated = BE_FINDING_CHECKS & frozenset(defs) & frozenset(unsupported)
    wanted = (BE_FINDING_CHECKS & frozenset(defs)) - gated
    rules_items: list[ErrorItem] = [] if rules_view is None else list(rules_view.errors)
    if imported:  # no product facts behind an imported listing: a claim cannot be checked
        rules_items = [i for i in rules_items if i.error_code is not ErrorCode.UNSUPPORTED_CLAIM]
    grouped = _by_check(rules_items, schema_items or ())
    scored: set[str] = set()
    if rules_view is not None:
        scored |= wanted & CONTENT_CHECKS
    if schema_items is not None and SCHEMA_CHECK in wanted:
        scored.add(SCHEMA_CHECK)
    findings, items = _content_findings(
        scored, grouped, source_type="marketplace_observed", fetched_at=signals.fetched_at
    )
    if STATUS_CHECK in wanted:
        findings.append(_status_finding(signals))
    if ISSUES_CHECK in wanted:
        findings.append(_issues_finding(signals))
    for check_id in sorted((wanted & CONTENT_CHECKS) - scored):
        findings.append(_unmeasured(check_id, "no_data", "The stored content could not be checked"))
    if SCHEMA_CHECK in wanted and SCHEMA_CHECK not in scored:
        findings.append(_unmeasured(SCHEMA_CHECK, "no_data", "No product type schema is stored"))
    if APPROVAL_CHECK in wanted:
        findings.append(_approval_finding(signals))
    for check_id in sorted(gated):
        findings.append(_unmeasured(check_id, "no_data", unsupported[check_id]))
    findings.sort(key=lambda f: f.check_id)
    return FindingSet(findings=tuple(findings), items=MappingProxyType(items))
