"""v2-3 T7, T8 (AC2; D9, D13, D14): the deterministic findings of a draft and of a snapshot.

A clean report passes every check; an ERROR fails its check, WARNINGs only warn; the code map
puts each item on one A-check or C03 (rules) and on C05 plus its A-check (schema); a draft's C01,
C02 and C04 are `not_applicable`; a snapshot's C01/C02 come from the marketplace's statuses and
issues; content that cannot be checked is `no_data`, never a pass. Output is deterministic."""

from __future__ import annotations

import ast
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.services.listing_health import findings as findings_module
from app.services.listing_health.findings import (
    BE_FINDING_CHECKS,
    Missing,
    SnapshotSignals,
    approval_in,
    check_for,
    draft_findings,
    missing_in,
    snapshot_findings,
)
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import DeterministicFinding, EvaluateRequest

REQUEST_FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "packages"
    / "schemas"
    / "fixtures"
    / "EvaluateRequest.json"
)
SEED = json.loads(REQUEST_FIXTURE.read_text(encoding="utf-8"))
DEFS = frozenset(c["check_id"] for c in SEED["checks"])
FETCHED = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def item(
    code: ErrorCode = ErrorCode.MISSING_ATTRIBUTE,
    field: str = "attributes.color",
    severity: Severity = Severity.ERROR,
    source: ErrorSource = ErrorSource.RULES_ENGINE,
    message: str = "Colour is missing",
    rule_id: uuid.UUID | None = None,
) -> ErrorItem:
    return ErrorItem(
        field=field,
        error_code=code,
        severity=severity,
        message=message,
        source=source,
        retryable=False,
        rule_id=rule_id,
    )


def report(*items: ErrorItem) -> ErrorReport:
    blocking = any(i.severity is Severity.ERROR for i in items)
    return ErrorReport(status="failed" if blocking else "passed", errors=list(items))


def by_id(found: Any) -> dict[str, DeterministicFinding]:
    return {f.check_id: f for f in found.findings}


def signals(**over: Any) -> SnapshotSignals:
    values: dict[str, Any] = {
        "statuses": ("BUYABLE", "DISCOVERABLE"),
        "suppressed": False,
        "issue_severities": (),
        "fetched_at": FETCHED,
    }
    values.update(over)
    return SnapshotSignals(**values)


def in_request(found: Any) -> EvaluateRequest:
    data = {**SEED, "deterministic_findings": [f.model_dump(mode="json") for f in found.findings]}
    return EvaluateRequest.model_validate(data)


# ---- T7: drafts ----


def test_clean_report_passes_every_scored_check() -> None:
    got = by_id(draft_findings(report(), report(), defs=DEFS))
    for check_id in ("A01", "A03", "A08", "C03", "C05"):
        assert got[check_id].status == "pass" and got[check_id].score == 100


def test_one_missing_attribute_fails_a01_not_c03() -> None:
    found = draft_findings(report(item()), report(), defs=DEFS)
    got = by_id(found)
    assert got["A01"].status == "fail" and got["A01"].score == 0
    assert got["A01"].error_code is ErrorCode.MISSING_ATTRIBUTE
    assert got["C03"].status == "pass"
    assert found.items["A01"].field == "attributes.color"


def test_warning_only_warns_and_keeps_its_item() -> None:
    warn = item(ErrorCode.VALUE_NOT_ALLOWED, severity=Severity.WARNING, rule_id=uuid.uuid4())
    found = draft_findings(report(warn), report(), defs=DEFS)
    assert by_id(found)["A03"].status == "warn" and by_id(found)["A03"].score == 50
    assert found.items["A03"].error_code is ErrorCode.VALUE_NOT_ALLOWED


def test_pattern_mismatch_maps_by_field() -> None:
    assert check_for(item(ErrorCode.PATTERN_MISMATCH, field="content.title"), "rules") == ("C03",)
    assert check_for(item(ErrorCode.PATTERN_MISMATCH, field="attributes.color"), "rules") == (
        "A03",
    )
    assert check_for(item(ErrorCode.PATTERN_MISMATCH, field="facts.fabric"), "rules") == ("A03",)
    assert check_for(item(ErrorCode.SCHEMA_INVALID, field="attributes.color"), "schema") == ("C05",)
    assert check_for(item(ErrorCode.MISSING_ATTRIBUTE), "schema") == ("C05", "A01")


def test_no_schema_is_no_data() -> None:
    got = by_id(draft_findings(report(), None, defs=DEFS))
    assert got["C05"].result == "no_data" and got["C05"].score is None


def test_no_rules_report_is_no_data_never_pass() -> None:
    found = draft_findings(None, report(item(ErrorCode.MISSING_ATTRIBUTE)), defs=DEFS)
    got = by_id(found)
    for check_id in ("A03", "A08", "C03"):
        assert got[check_id].result == "no_data" and got[check_id].status is None, check_id
    # the schema check still runs: its A01 item is not scored without the rules
    assert got["A01"].result == "no_data" and got["C05"].status == "fail"
    assert sorted(got) == sorted(f.check_id for f in found.findings)
    in_request(found)


# ---- P0-1: the marketplace check runs with no PTD stored (V1 blocks on its mapping items) ----

BARCODE = item(
    ErrorCode.IDENTIFIER_MISSING,
    field="facts.identifier",
    source=ErrorSource.SCHEMA,
    message="Amazon needs a barcode (EAN, UPC or GTIN) for K-1",
)


def test_no_ptd_missing_barcode_fails_a08_and_c05() -> None:
    found = draft_findings(report(), report(BARCODE), defs=DEFS, schema_stored=False)
    got = by_id(found)
    for check_id in ("A08", "C05"):
        assert (got[check_id].status, got[check_id].score) == ("fail", 0), check_id
        assert got[check_id].error_code is ErrorCode.IDENTIFIER_MISSING
        assert got[check_id].evidence[0].field_path == "facts.identifier"
    assert got["C03"].status == "pass"  # not a rule break: C03 is a hard gate (A1 decides)
    assert found.items["A08"] is BARCODE
    in_request(found)


def test_no_ptd_clean_check_is_c05_no_data_never_a_schema_pass() -> None:
    got = by_id(draft_findings(report(), report(), defs=DEFS, schema_stored=False))
    assert got["C05"].result == "no_data" and got["C05"].score is None
    assert got["A08"].status == "pass"  # the mapping check did look for a barcode


def test_no_ptd_warnings_change_nothing() -> None:
    """With no PTD only blocking items count: a draft V1 does not block (a missing package is a
    warning) gets the very findings it got before the check ran with no PTD."""
    warn = item(
        ErrorCode.MISSING_ATTRIBUTE,
        field="facts.package_weight",
        severity=Severity.WARNING,
        source=ErrorSource.SCHEMA,
    )
    rules = report(item(ErrorCode.VALUE_NOT_ALLOWED))
    got = draft_findings(rules, report(warn), defs=DEFS, schema_stored=False)
    assert got == draft_findings(rules, report(), defs=DEFS, schema_stored=False)
    assert by_id(got)["C05"].result == "no_data" and by_id(got)["A01"].status == "pass"
    assert by_id(got)["C05"].evidence[0].text == "No product type schema is stored"
    # with a PTD stored the same warning still warns, as before
    stored = by_id(draft_findings(rules, report(warn), defs=DEFS))
    assert stored["C05"].status == "warn" and stored["A01"].status == "warn"


def test_no_ptd_blocker_and_warning_keeps_only_the_blocker() -> None:
    warn = item(
        ErrorCode.MISSING_ATTRIBUTE,
        field="facts.package_weight",
        severity=Severity.WARNING,
        source=ErrorSource.SCHEMA,
    )
    found = draft_findings(report(), report(warn, BARCODE), defs=DEFS, schema_stored=False)
    got = by_id(found)
    assert got["A08"].status == "fail" and got["C05"].status == "fail"
    assert got["A01"].status == "pass"
    assert [e.field_path for e in got["C05"].evidence] == ["facts.identifier"]


GATE = item(
    ErrorCode.CATEGORY_NOT_MAPPED,
    field="listing",
    source=ErrorSource.SCHEMA,
    message="Kuinn can draft this category now; sending it to Amazon opens soon.",
)


def test_no_ptd_category_gate_alone_is_c05_no_data() -> None:
    """Review finding 1: with no PTD, `CATEGORY_NOT_MAPPED` (the bottomwear definition guard, or
    no mapping at all) is Kuinn's own rollout gate, not a fault the seller can fix: it never
    fails C05, and the C05 text says the category is not checked yet."""
    got = by_id(draft_findings(report(), report(GATE), defs=DEFS, schema_stored=False))
    assert got["C05"].result == "no_data" and got["C05"].score is None
    assert got["C05"].evidence[0].text == (
        "Kuinn does not check this category against the marketplace yet"
    )
    assert got["A08"].status == "pass"


def test_no_ptd_category_gate_keeps_the_other_blockers() -> None:
    found = draft_findings(report(), report(GATE, BARCODE), defs=DEFS, schema_stored=False)
    got = by_id(found)
    assert got["A08"].status == "fail" and got["C05"].status == "fail"
    assert got["C05"].error_code is ErrorCode.IDENTIFIER_MISSING
    assert all("opens soon" not in e.text for e in got["C05"].evidence)


def test_with_a_ptd_stored_category_not_mapped_still_fails_c05() -> None:
    """Unchanged: with a PTD stored the check is the schema check and its blocker counts."""
    got = by_id(draft_findings(report(), report(GATE), defs=DEFS))
    assert got["C05"].status == "fail"


@pytest.mark.parametrize(
    ("schema", "stored", "text"),
    [
        (None, True, "The marketplace check could not run"),
        (None, False, "The marketplace check could not run"),
        ((), False, "No product type schema is stored"),
    ],
)
def test_c05_no_data_text_names_its_cause(schema: Any, stored: bool, text: str) -> None:
    """Review finding 5: the C05 `no_data` text says why, not always "no schema"."""
    schema_report = None if schema is None else report(*schema)
    got = by_id(draft_findings(report(), schema_report, defs=DEFS, schema_stored=stored))
    assert got["C05"].result == "no_data"
    assert [e.text for e in got["C05"].evidence] == [text]


@pytest.mark.parametrize(
    "code",
    [ErrorCode.IDENTIFIER_MISSING, ErrorCode.IDENTIFIER_INVALID, ErrorCode.IDENTIFIER_DUPLICATE],
)
def test_every_identifier_code_fails_a08(code: ErrorCode) -> None:
    one = item(code, field="facts.identifier", source=ErrorSource.SCHEMA)
    for stored in (True, False):
        got = by_id(draft_findings(report(), report(one), defs=DEFS, schema_stored=stored))
        assert got["A08"].status == "fail" and got["C05"].status == "fail", (code, stored)


async def test_barcode_blocked_draft_is_not_healthy_on_the_stub_engine() -> None:
    """The stub echoes backend findings and scores compliance as the pinned engine does
    (79fc22e7 `scoring.compliance_state`): a C05 fail makes the state `issues`, so `overall` is
    never `healthy` and the report is never Compliance clear."""
    from mkos_pipeline.health import evaluate_listing
    from mkos_schemas.jobs import ModelCredentials

    found = draft_findings(report(), report(BARCODE), defs=DEFS, schema_stored=False)
    got = await evaluate_listing(
        in_request(found),
        ModelCredentials(provider="openai", api_key="sk-test-not-real", model="m"),
    )
    results = {r.id: r for d in got.dimensions for r in d.checks}
    assert (results["A08"].result, results["A08"].status) == ("score", "fail")
    assert (results["C05"].result, results["C05"].status) == ("score", "fail")
    assert got.compliance_status.state != "clear"
    assert got.overall != "healthy"


def test_draft_status_checks_not_applicable() -> None:
    got = by_id(draft_findings(report(), report(), defs=DEFS))
    for check_id in ("C01", "C02", "C04"):
        assert got[check_id].result == "not_applicable"


def test_check_absent_from_defs_is_not_sent() -> None:
    got = by_id(draft_findings(report(item()), report(), defs=DEFS - {"A01", "C04"}))
    assert "A01" not in got and "C04" not in got and "C03" in got


@pytest.mark.parametrize("code", list(ErrorCode))
def test_every_code_maps_for_both_origins(code: ErrorCode) -> None:
    one = item(code, rule_id=uuid.uuid4())
    for origin in ("rules", "schema"):
        checks = check_for(one, origin)
        assert checks and set(checks) <= BE_FINDING_CHECKS


def test_findings_validate_inside_an_evaluate_request() -> None:
    found = draft_findings(
        report(item(), item(ErrorCode.FIELD_TOO_LONG, "content.title")), None, defs=DEFS
    )
    request = in_request(found)
    assert {f.check_id for f in request.deterministic_findings} == BE_FINDING_CHECKS & DEFS


def test_same_input_same_output_and_order_free() -> None:
    items = [
        item(ErrorCode.MISSING_ATTRIBUTE, f"attributes.a{n}", message=f"m{n}") for n in range(8)
    ] + [item(ErrorCode.FIELD_TOO_LONG, "content.title", Severity.WARNING, message="long")]
    first = draft_findings(report(*items), None, defs=DEFS)
    shuffled = list(items)
    random.Random(7).shuffle(shuffled)  # noqa: S311 - a fixed test order, not a secret
    again = draft_findings(report(*shuffled), None, defs=DEFS)
    assert first == again
    assert [f.model_dump() for f in first.findings] == [f.model_dump() for f in again.findings]


def test_recommendation_ignored() -> None:
    recommendation = item(severity=Severity.WARNING)  # template's own, no rule: a recommendation
    got = by_id(draft_findings(report(recommendation), None, defs=DEFS))
    assert got["A01"].status == "pass"


def test_evidence_capped_and_unicode_kept() -> None:
    items = [item(field=f"attributes.k{n:02d}", message=f"रंग नहीं है {n}") for n in range(25)]
    got = by_id(draft_findings(report(*items), None, defs=DEFS))
    assert len(got["A01"].evidence) == 20
    assert got["A01"].evidence[0].text.startswith("रंग")


_codes = st.sampled_from(list(ErrorCode))
_fields = st.sampled_from(
    ["content.title", "content.bullets", "attributes.color", "facts.fabric", "listing"]
)
_items = st.builds(
    item,
    code=_codes,
    field=_fields,
    severity=st.sampled_from(list(Severity)),
    source=st.sampled_from([ErrorSource.RULES_ENGINE, ErrorSource.SCHEMA]),
    message=st.text(min_size=1, max_size=600).filter(lambda s: s.strip() != ""),
    rule_id=st.one_of(st.none(), st.uuids()),
)


@settings(max_examples=60, suppress_health_check=[HealthCheck.too_slow])
@given(
    rules=st.lists(_items, max_size=12), schema=st.one_of(st.none(), st.lists(_items, max_size=6))
)
def test_random_reports_never_raise(rules: list[ErrorItem], schema: list[ErrorItem] | None) -> None:
    found = draft_findings(report(*rules), None if schema is None else report(*schema), defs=DEFS)
    in_request(found)


# ---- T8: snapshots ----


def snap(**over: Any) -> dict[str, DeterministicFinding]:
    values: dict[str, Any] = {
        "rules_view": report(),
        "schema_items": [],
        "imported": False,
        "defs": DEFS,
    }
    sig = over.pop("signals", signals())
    values.update(over)
    return by_id(snapshot_findings(sig, **values))


READ = FETCHED + timedelta(hours=30)  # the scan's own live read, long after the stored row


@pytest.mark.parametrize("over", [{}, {"suppressed": True}, {"statuses": ("DISCOVERABLE",)}])
def test_c01_of_a_gone_listing_fails_at_the_time_of_the_read(over: dict[str, Any]) -> None:
    got = snap(signals=signals(missing=Missing(READ), **over))
    c01 = got["C01"]
    assert (c01.status, c01.score, c01.fetched_at) == ("fail", 0, READ)
    (note,) = c01.evidence
    assert (note.text, note.fetched_at) == ("The marketplace no longer has this listing", READ)
    assert got["C02"].fetched_at == FETCHED  # the row's own issues keep the row's time


@pytest.mark.parametrize(
    ("statuses", "status"), [(("BUYABLE",), "pass"), (("DISCOVERABLE",), "fail")]
)
def test_c01_names_one_missing_size_and_keeps_its_verdict(
    statuses: tuple[str, ...], status: str
) -> None:
    plain = snap(signals=signals(statuses=statuses))["C01"]
    c01 = snap(signals=signals(statuses=statuses, missing=Missing(READ, "KURTA-M")))["C01"]
    assert (c01.status, c01.score, c01.fetched_at) == (status, plain.score, FETCHED)
    assert c01.evidence[0] == plain.evidence[0]
    assert (c01.evidence[1].text, c01.evidence[1].fetched_at) == (
        "The marketplace no longer has this size: KURTA-M",
        READ,
    )


@pytest.mark.parametrize("missing", [None, Missing(READ), Missing(READ, "KURTA-M")])
def test_what_was_missing_is_read_back_from_the_stored_evidence(missing: Missing | None) -> None:
    c01 = snap(signals=signals(missing=missing))["C01"]
    assert missing_in((e.text, e.fetched_at) for e in c01.evidence) == missing


def test_c01_suppressed_or_not_buyable_fails() -> None:
    assert snap(signals=signals(suppressed=True))["C01"].status == "fail"
    assert snap(signals=signals(statuses=("DISCOVERABLE",)))["C01"].status == "fail"
    assert snap(signals=signals(statuses=("BUYABLE",)))["C01"].status == "pass"
    assert snap()["C01"].status == "pass"
    assert snap()["C01"].fetched_at == FETCHED


def test_c02_from_marketplace_issues() -> None:
    assert snap(signals=signals(issue_severities=("ERROR", "WARNING")))["C02"].status == "fail"
    assert snap(signals=signals(issue_severities=("WARNING",)))["C02"].status == "warn"
    assert snap()["C02"].status == "pass"


def test_no_ptd_is_c05_no_data_and_c04_no_data() -> None:
    got = snap(schema_items=None)
    assert got["C05"].result == "no_data"
    assert got["C04"].result == "no_data"


def test_c04_says_approval_is_not_checked_even_when_buyable() -> None:
    got = snap(signals=signals(statuses=("BUYABLE",)))["C04"]
    assert got.result == "no_data" and got.score is None
    assert [e.text for e in got.evidence] == [
        "Kuinn does not check category and brand approval yet"
    ]


@pytest.mark.parametrize(
    ("approval", "status", "score", "text"),
    [
        (
            "open",
            "pass",
            100,
            "The marketplace reports no category or brand restriction on this listing",
        ),
        (
            "approval_required",
            "fail",
            0,
            "The marketplace says approval is required to list this product",
        ),
        (
            "not_eligible",
            "fail",
            0,
            "The marketplace says this account is not eligible to list this product",
        ),
    ],
)
def test_c04_from_the_approval_the_scan_read(
    approval: Any, status: str, score: int, text: str
) -> None:
    got = snap(signals=signals(approval=approval))
    c04 = got["C04"]
    assert (c04.status, c04.score, c04.fetched_at) == (status, score, FETCHED)
    (note,) = c04.evidence
    assert (note.text, note.source_type, note.fetched_at) == (text, "marketplace_observed", FETCHED)
    assert got["C01"].status == "pass"  # the approval is C04's alone


@pytest.mark.parametrize("approval", [None, "open", "approval_required", "not_eligible", "unknown"])
def test_the_approval_is_read_back_from_the_stored_evidence(approval: Any) -> None:
    c04 = snap(signals=signals(approval=approval))["C04"]
    assert approval_in((e.text, e.fetched_at) for e in c04.evidence) == approval


def test_c04_is_not_measured_when_the_marketplace_gave_no_clear_answer() -> None:
    c04 = snap(signals=signals(approval="unknown"))["C04"]
    assert (c04.result, c04.score) == ("no_data", None)
    assert [e.text for e in c04.evidence] == [
        "The marketplace did not say if this listing has category and brand approval"
    ]


def test_c04_keeps_the_matrix_reason_whatever_was_read() -> None:
    got = snap(signals=signals(approval="open"), unsupported={"C04": "Not measured: no access"})
    assert got["C04"].result == "no_data"
    assert [e.text for e in got["C04"].evidence] == ["Not measured: no access"]


def test_imported_drops_unsupported_claims() -> None:
    claim = item(ErrorCode.UNSUPPORTED_CLAIM, "content.title", rule_id=uuid.uuid4())
    assert snap(rules_view=report(claim), imported=True)["C03"].status == "pass"
    assert snap(rules_view=report(claim), imported=False)["C03"].status == "fail"


def test_no_rules_view_is_no_data_never_pass() -> None:
    got = snap(rules_view=None)
    for check_id in ("A01", "A03", "A08", "C03"):
        assert got[check_id].result == "no_data"


def test_snapshot_evidence_is_observed_at_fetch_time() -> None:
    got = snap(rules_view=report(item()))
    for finding in got.values():
        for evidence in finding.evidence:
            assert evidence.source_type in {"marketplace_observed", "unavailable"}
            if evidence.source_type == "marketplace_observed":
                assert evidence.fetched_at == FETCHED


@settings(max_examples=60, suppress_health_check=[HealthCheck.too_slow])
@given(
    statuses=st.lists(st.text(max_size=20), max_size=4),
    suppressed=st.booleans(),
    severities=st.lists(st.text(max_size=10), max_size=5),
    rules=st.one_of(st.none(), st.lists(_items, max_size=6)),
    schema=st.one_of(st.none(), st.lists(_items, max_size=4)),
    imported=st.booleans(),
)
def test_random_snapshots_never_raise(
    statuses: list[str],
    suppressed: bool,
    severities: list[str],
    rules: list[ErrorItem] | None,
    schema: list[ErrorItem] | None,
    imported: bool,
) -> None:
    sig = signals(
        statuses=tuple(statuses), suppressed=suppressed, issue_severities=tuple(severities)
    )
    found = snapshot_findings(
        sig,
        rules_view=None if rules is None else report(*rules),
        schema_items=schema,
        imported=imported,
        defs=DEFS,
    )
    data = {
        **SEED,
        "ref": {
            **SEED["ref"],
            "source": "live_snapshot",
            "listing_version_id": None,
            "snapshot_id": str(uuid.uuid4()),
            "fetched_at": FETCHED.isoformat(),
        },
        "listing": {**SEED["listing"], "source": "live_snapshot"},
        "deterministic_findings": [f.model_dump(mode="json") for f in found.findings],
    }
    EvaluateRequest.model_validate(data)


def test_module_imports_no_marketplace_module() -> None:
    tree = ast.parse(Path(findings_module.__file__).read_text(encoding="utf-8"))
    names = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any("amazon" in n or "flipkart" in n or n.startswith("app.workers") for n in names)
