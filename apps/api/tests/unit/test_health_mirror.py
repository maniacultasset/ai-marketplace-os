"""v2-3 T14 (AC9, AC10; B2, B3, CD7, CD8, CD9): the Inbox mirror plan. Critical -> error, High ->
warning, Medium/Low none; only manual and bulk scans of a Kuinn listing that is the mirror target;
never C01; a (field, code) already open under another source is skipped, matched on the V1
item's own field for a backend-owned check; rows are advisory (never auto-fixable); a dismissed
High stays dismissed unless it turns Critical. The message is a fixed action sentence, never the
check's name (it reads as a pass) and never the model's words; C02 is a marketplace problem the
seller acts on, skipped while the marketplace's own row is open."""

from __future__ import annotations

import copy
import json
import types
import uuid
from pathlib import Path
from typing import Any, get_args

import pytest
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.mirror import (
    CAUSE_ACTION,
    CHECK_ACTION,
    DEFAULT_ACTION,
    DIMENSION_FIELD,
    MIRROR_CODE,
    MirrorPlan,
    plan_mirror,
)
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem
from mkos_schemas.health import HealthReport, RootCause
from mkos_schemas.paths import is_valid_field_path

FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/HealthReport.json"
BASE: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
LISTING = types.SimpleNamespace(id=uuid.uuid4(), marketplace="amazon")
VERSION = uuid.uuid4()
SEED = Path(__file__).resolve().parents[2] / "app/db/seed_data/evaluation_checks.json"


def issue(
    key: str,
    checks: list[str],
    severity: str = "critical",
    fix_target: str | None = None,
    root_cause: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "issue_key": key,
        "check_ids": checks,
        "severity": severity,
        "impact": "0.5",
        "confidence": "0.8",
        "effort": 1,
        "priority": "0.4",
        "label": "content_quality",
        "recommendation": "Model words that stay on the health page",
    }
    if fix_target is not None:
        body["fix"] = {"target": fix_target}
    if root_cause is not None:
        body["root_cause"] = root_cause
    return body


def report(*issues: dict[str, Any]) -> HealthReport:
    data = copy.deepcopy(BASE)
    data["issues"] = list(issues)
    if any(c[0] == "C" for one in issues for c in one["check_ids"]):
        data["compliance_status"]["state"] = "issues"  # v1.1: a C issue is not "clear"
    return HealthReport.model_validate(data)


def item(field: str, code: ErrorCode, severity: Severity = Severity.ERROR) -> ErrorItem:
    return ErrorItem(
        field=field,
        error_code=code,
        severity=severity,
        message="m",
        source=ErrorSource.RULES_ENGINE,
        retryable=False,
    )


def plan(rep: HealthReport, found: FindingSet | None = None, **over: Any) -> MirrorPlan:
    values: dict[str, Any] = {
        "reason": "manual",
        "kuinn": True,
        "mirror_target": True,
        "open_other": set(),
        "dismissed": set(),
        "listing": LISTING,
        "version_id": VERSION,
    }
    values.update(over)
    return plan_mirror(rep, found or FindingSet(findings=()), **values)


def test_critical_error_high_warning_medium_low_none() -> None:
    got = plan(
        report(
            issue("t02:a", ["T02"], "critical"),
            issue("t03:b", ["T03"], "high"),
            issue("t07:c", ["T07"], "medium"),
            issue("k01:d", ["K01"], "low"),
        )
    )
    assert got.applies
    severities = sorted((r.error_code, r.severity) for r in got.rows.values())
    assert severities == [("HEALTH_CONTENT_WEAK", "error"), ("HEALTH_CONTENT_WEAK", "warning")]
    assert set(got.link) == {"t02:a", "t03:b"}


@pytest.mark.parametrize(
    "over",
    [
        {"kuinn": False},
        {"reason": "creation_gate"},
        {"reason": "monitor"},
        {"reason": "fix_verify"},
        {"mirror_target": False},
    ],
)
def test_never_mirrored(over: dict[str, Any]) -> None:
    got = plan(report(issue("t02:a", ["T02"])), **over)
    assert got == MirrorPlan(applies=False)


def test_bulk_mirrors() -> None:
    assert plan(report(issue("t02:a", ["T02"])), reason="bulk").rows


def test_c01_not_mirrored() -> None:
    got = plan(report(issue("c01:a", ["C01"])))
    assert got.applies and not got.rows


def test_row_is_advisory_and_keyed_on_the_check() -> None:
    found = FindingSet(
        findings=(), items={"A01": item("attributes.color", ErrorCode.MISSING_ATTRIBUTE)}
    )
    (row,) = plan(report(issue("a01:a", ["A01"])), found).rows.values()
    assert row.source == "health" and row.severity == "error"
    assert (row.field_path, row.error_code) == ("attributes.color", "MISSING_ATTRIBUTE")
    assert row.dedupe_key == "health|attributes.color|MISSING_ATTRIBUTE|check:A01"
    # guard-must-fail (B3): never auto-fixable, never `classify`d
    assert row.retry_class == "ai_correct" and row.auto_fixable is False and row.fix_action is None
    assert row.rule_id is None and row.marketplace_code is None
    assert row.message == CHECK_ACTION["A01"]  # never the model's recommendation (L11)
    assert row.listing_version_id == VERSION


def test_every_seeded_check_has_an_action_and_none_is_its_name() -> None:
    names = {
        check["check_id"]: check["name"]
        for one in json.loads(SEED.read_text(encoding="utf-8"))["sets"]
        for check in one["checks"]
    }
    assert set(CHECK_ACTION) == set(names) - {"C01"}  # C01 is never mirrored
    assert not set(CHECK_ACTION.values()) & set(names.values())
    for text in (*CHECK_ACTION.values(), *CAUSE_ACTION.values(), DEFAULT_ACTION):
        assert text.endswith(".") and len(text) <= 120, text


@pytest.mark.parametrize(
    ("checks", "severity", "cause", "parts"),
    [
        # the High is T02's (the title), though K03 sorts first
        (["K03", "T02"], "high", "keyword_mapping_incomplete", ("title", "bullets", "description")),
        # the title's unsupported claim is named, not only S07's description
        (["S07", "T06"], "critical", "wrong_fact", ("title", "description", "product facts")),
        (["A01", "C02"], "critical", "required_attribute_missing", ("details", "marketplace")),
        (["A02", "S02", "T03"], "high", "facts_incomplete", ("title", "description", "details")),
    ],
)
def test_a_merged_issue_names_every_part_it_covers(
    checks: list[str], severity: str, cause: str, parts: tuple[str, ...]
) -> None:
    (row,) = plan(report(issue(cause, checks, severity, root_cause=cause))).rows.values()
    assert row.message == CAUSE_ACTION[cause]
    assert all(part in row.message for part in parts), row.message
    assert row.dedupe_key.endswith(f"|check:{checks[0]}")  # the key stays the first check's


def test_a_single_check_keeps_its_own_line_whatever_the_root_cause() -> None:
    """The engine's anchor rules name a cause for one check alone (A01, A05, A06)."""
    rep = report(
        issue("required_attribute_missing", ["A01"], root_cause="required_attribute_missing")
    )
    (row,) = plan(rep).rows.values()
    assert row.message == CHECK_ACTION["A01"]


def test_every_root_cause_that_merges_checks_has_a_line() -> None:
    assert set(CAUSE_ACTION) == set(get_args(RootCause)) - {"wrong_product_type"}  # A06 alone
    (row,) = plan(report(issue("x:y", ["T02", "T03"]))).rows.values()  # merged, no cause named
    assert row.message == DEFAULT_ACTION


def test_a_check_without_a_line_gets_the_plain_default() -> None:
    (row,) = plan(report(issue("t99:a", ["T99"]))).rows.values()
    assert row.message == DEFAULT_ACTION


def test_c02_is_a_marketplace_problem_the_seller_acts_on() -> None:
    (row,) = plan(report(issue("c02:hard_gate", ["C02"]))).rows.values()
    assert (row.error_code, row.retry_class) == ("MARKETPLACE_UNKNOWN_ERROR", "user_action")
    assert row.message == CHECK_ACTION["C02"]
    assert row.dedupe_key == "health|listing|MARKETPLACE_UNKNOWN_ERROR|check:C02"
    assert row.auto_fixable is False and row.fix_action is None and row.marketplace_code is None


@pytest.mark.parametrize(
    ("severity", "marketplace_open", "mirrored"),
    [
        ("critical", {"error"}, False),
        ("critical", {"warning"}, True),  # a warning never hides a Critical
        ("critical", set(), True),
        ("high", {"error"}, False),
        ("high", {"warning"}, False),
        ("high", set(), True),
    ],
)
def test_c02_is_skipped_while_the_marketplaces_own_row_is_open(
    severity: str, marketplace_open: set[str], mirrored: bool
) -> None:
    rep = report(issue("c02:a", ["C02"], severity), issue("t02:a", ["T02"], "high"))
    # an unmapped marketplace warning has C02's own field and code: still only a warning
    other = {("listing", "MARKETPLACE_UNKNOWN_ERROR")} if marketplace_open else set()
    keys = set(plan(rep, marketplace_open=marketplace_open, open_other=other).rows)
    assert ("health|listing|MARKETPLACE_UNKNOWN_ERROR|check:C02" in keys) is mirrored
    assert "health|content.title|HEALTH_CONTENT_WEAK|check:T02" in keys  # only C02 is skipped


def test_open_under_another_source_is_skipped() -> None:
    found = FindingSet(findings=(), items={"C03": item("content.title", ErrorCode.FIELD_TOO_LONG)})
    rep = report(issue("c03:hard_gate", ["C03"]))
    assert plan(rep, found, open_other={("content.title", "FIELD_TOO_LONG")}).rows == {}
    assert plan(rep, found).rows


def test_be_check_matches_the_v1_item_field_not_the_fix_target() -> None:
    """CD9 (guard-must-fail): the engine's fix target `attributes` differs from the open V1 row's
    `attributes.color`; the skip still matches, so the Inbox holds no double."""
    found = FindingSet(
        findings=(), items={"A01": item("attributes.color", ErrorCode.MISSING_ATTRIBUTE)}
    )
    rep = report(issue("a01:a", ["A01"], fix_target="attributes"))
    got = plan(rep, found, open_other={("attributes.color", "MISSING_ATTRIBUTE")})
    assert got.rows == {}


def test_engine_only_check_keeps_the_fix_target_first() -> None:
    found = FindingSet(findings=(), items={})
    rep = report(issue("t06:a", ["T06"], fix_target="content.bullets"))
    (row,) = plan(rep, found).rows.values()
    assert row.field_path == "content.bullets" and row.error_code == "UNSUPPORTED_CLAIM"


def test_field_fallback_is_the_dimension() -> None:
    (row,) = plan(report(issue("k01:a", ["K01"], "high"))).rows.values()
    assert row.field_path == DIMENSION_FIELD["K"]


def test_every_fallback_field_and_code_is_legal() -> None:
    for path in DIMENSION_FIELD.values():
        assert is_valid_field_path(path), path
    assert set(MIRROR_CODE.values()) <= set(ErrorCode)


def test_warn_only_check_uses_its_warning_item() -> None:
    warn = item("attributes.size", ErrorCode.VALUE_NOT_ALLOWED, Severity.WARNING)
    found = FindingSet(findings=(), items={"A03": warn})
    (row,) = plan(report(issue("a03:a", ["A03"], "high")), found).rows.values()
    assert (row.field_path, row.error_code) == ("attributes.size", "VALUE_NOT_ALLOWED")


def test_dismissed_high_stays_dismissed_unless_critical() -> None:
    key = "health|content.title|HEALTH_CONTENT_WEAK|check:T02"
    assert plan(report(issue("t02:a", ["T02"], "high")), dismissed={key}).rows == {}
    assert key in plan(report(issue("t02:a", ["T02"], "critical")), dismissed={key}).rows


def test_same_report_same_keys() -> None:
    rep = report(issue("t02:a", ["T02"]), issue("t03:b", ["T03"], "high"))
    assert plan(rep).rows == plan(rep).rows


def test_two_issues_one_key_link_to_one_row() -> None:
    rep = report(issue("t02:a", ["T02"], "high"), issue("t02:b", ["T02"], "critical"))
    got = plan(rep)
    (row,) = got.rows.values()
    assert row.severity == "error"
    assert got.link == {"t02:a": row.dedupe_key, "t02:b": row.dedupe_key}


def test_only_critical_and_high_count_among_many() -> None:
    issues = [issue(f"t0{n % 7 + 1}:{n}", [f"T0{n % 7 + 1}"], "medium") for n in range(40)]
    issues.append(issue("t02:x", ["T02"], "high"))
    got = plan(report(*issues))
    assert len(got.rows) == 1 and got.link == {"t02:x": next(iter(got.rows))}


async def test_a_passed_check_an_issue_still_names_keeps_its_row() -> None:
    """A fix verified live closes a warning only when its checks pass and no issue of the verify
    report still names one of them."""
    from app.services.listing_health import mirror

    listing = uuid.uuid4()
    rows = [
        types.SimpleNamespace(id=uuid.uuid4(), dedupe_key=f"health|content.title|X|check:{c}")
        for c in ("T01", "T02")
    ]
    closed: list[uuid.UUID] = []

    async def open_for_source(ids: Any, source: str) -> list[Any]:
        assert ids == [listing] and source == "health"
        return rows

    async def checks_of_rows(ids: Any) -> dict[uuid.UUID, set[str]]:
        return {}

    async def close_open(row_id: uuid.UUID, resolution: str) -> bool:
        assert resolution == "revalidated_clean"
        closed.append(row_id)
        return True

    uow: Any = types.SimpleNamespace(
        listing_issues=types.SimpleNamespace(
            open_for_source=open_for_source, close_open=close_open
        ),
        health_issues=types.SimpleNamespace(checks_of_rows=checks_of_rows),
    )
    passed = [
        types.SimpleNamespace(id="T01", status="pass"),
        types.SimpleNamespace(id="T02", status="pass"),
    ]
    report: Any = types.SimpleNamespace(
        dimensions=[types.SimpleNamespace(checks=passed)],
        issues=[
            types.SimpleNamespace(check_ids=["T02"])
        ],  # still reported, although its check passes
    )
    assert await mirror.close_passed_rows(uow, listing, report) == 1
    assert closed == [rows[0].id]
