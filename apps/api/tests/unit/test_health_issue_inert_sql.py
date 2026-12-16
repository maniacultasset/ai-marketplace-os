"""v2-3 T16 (AC11; B1): a `health` mirror row is advisory, and (v2-4 T10, D8) so is a `monitor`
row. The display state's count (`open_error_counts`), Home's open-error predicate
(`open_errors()`) and its newest-error read (`newest_open_errors`) each leave the inert sources
out, and so does the clean dry run's unblock (`open_severities`). The DB proofs are
`tests/integration/test_health_mirror_publish_safety.py` (health) and
`tests/integration/test_monitor_rows_inert.py` (monitor)."""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from app.repositories import home
from app.repositories.home import HomeIssueReads
from app.repositories.listing_issues import INERT_ISSUE_SOURCES, ListingIssueRepository
from sqlalchemy.dialects import postgresql

TENANT = uuid.uuid4()


def _sql(stmt: Any) -> str:
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    return str(stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


class _Capture:
    """A session that records the statement and answers nothing."""

    def __init__(self) -> None:
        self.info = {"tenant_id": TENANT}
        self.statements: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> Any:
        self.statements.append(stmt)
        return type("R", (), {"all": lambda self: []})()


# a two-member set renders in hash order, so the NOT IN list is compared as a set
_NOT_IN = re.compile(r"listing_issues\.source NOT IN \(([^)]*)\)")


def _excluded(sql: str) -> set[str]:
    found = _NOT_IN.search(sql)
    assert found, sql
    return {part.strip().strip("'") for part in found.group(1).split(",")}


def test_inert_sources() -> None:
    assert frozenset({"health", "monitor"}) == INERT_ISSUE_SOURCES


async def test_display_count_leaves_health_out() -> None:
    session = _Capture()
    await ListingIssueRepository(session, TENANT).open_error_counts([(uuid.uuid4(), None)])  # type: ignore[arg-type]
    assert _excluded(_sql(session.statements[0])) == {"health", "monitor"}


def test_home_open_errors_leaves_health_out() -> None:
    assert _excluded(_sql(home.open_errors())) == {"health", "monitor"}


async def test_home_newest_open_errors_leaves_health_out() -> None:
    session = _Capture()
    await HomeIssueReads(session, TENANT).newest_open_errors([(uuid.uuid4(), None)])  # type: ignore[arg-type]
    assert _excluded(_sql(session.statements[0])) == {"health", "monitor"}


class _Scalars(_Capture):
    """A session that records the statement and answers no scalars."""

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> Any:
        self.statements.append(stmt)
        return type("R", (), {"scalars": lambda self: iter(())})()


async def test_preview_unblock_severities_leave_the_inert_sources_out() -> None:
    """A clean dry run moves a `blocked/validation_errors` listing on by the severities of its
    open rows (`remote_preview.apply_preview`): an open `monitor` LISTING_SUPPRESSED (error) or
    CONTENT_DRIFT (warning), or a `health` mirror row, must neither hold it in `blocked` nor send
    it to `needs_review` instead of `validated`."""
    from app.repositories.resolution import ResolutionRepository

    session = _Scalars()
    found = await ResolutionRepository(session, TENANT).open_severities(uuid.uuid4())  # type: ignore[arg-type]
    assert found == set()
    assert _excluded(_sql(session.statements[0])) == {"health", "monitor"}


def test_resolution_planner_never_takes_a_health_row() -> None:
    """v2-3 (AC11): an open health ERROR gets no lane, so no resolution run, auto-fix or question
    is planned for it (the planner's own copy of the inert set equals the repository's)."""
    from app.services.resolution.plan import INERT_SOURCES, IssueView, PlanContext, label

    assert INERT_SOURCES == INERT_ISSUE_SOURCES
    view = IssueView(
        id=uuid.uuid4(),
        source="health",
        field_path="content.title",
        error_code="UNSUPPORTED_CLAIM",
        error_class="content_error",
        severity="error",
    )
    ctx = PlanContext(ai_allowed=True, auto_fix_enabled=True)
    assert label(view, ctx) is None
    rules = IssueView(
        id=uuid.uuid4(),
        source="rules_engine",
        field_path="content.title",
        error_code="UNSUPPORTED_CLAIM",
        error_class="content_error",
        severity="error",
    )
    assert label(rules, ctx) is not None  # the same row from a V1 source is planned


def test_resolution_planner_never_takes_a_monitor_row() -> None:
    """v2-4 (D8): an open monitor ERROR (`LISTING_SUPPRESSED`) gets no lane either."""
    from app.services.resolution.plan import IssueView, PlanContext, label

    view = IssueView(
        id=uuid.uuid4(),
        source="monitor",
        field_path="listing",
        error_code="LISTING_SUPPRESSED",
        error_class="compliance_error",
        severity="error",
    )
    assert label(view, PlanContext(ai_allowed=True, auto_fix_enabled=True)) is None


def test_resolution_read_never_stops_on_an_inert_row() -> None:
    """The per-listing read (`build`) counts only non-inert open errors as blocking, so an open
    `monitor` or `health` ERROR alone never turns `state_of` into `stopped` (v2-4 AC8, D8)."""
    from types import SimpleNamespace

    from app.services.resolution.read import ReadFacts, blocking_errors, state_of

    def row(source: str, severity: str = "error", status: str = "open") -> Any:
        return SimpleNamespace(id=uuid.uuid4(), source=source, severity=severity, status=status)

    inert = [row("monitor"), row("health")]
    assert blocking_errors(inert) == []
    v1 = row("rules_engine")
    assert blocking_errors([*inert, v1, row("rules_engine", status="resolved")]) == [v1]
    assert blocking_errors([row("amazon_adapter", severity="warning")]) == []

    for blocking, want in ((bool(blocking_errors(inert)), "idle"), (True, "stopped")):
        exhausted = ReadFacts(status="validated", cycles=3, open_blocking=blocking)
        failed = ReadFacts(
            status="failed", status_reason="generation_failed", open_blocking=blocking
        )
        assert (state_of(exhausted), state_of(failed)) == (want, want)


@pytest.mark.parametrize(
    ("source", "severity", "blocking"),
    [
        ("monitor", "error", False),
        ("health", "error", False),
        ("monitor", "warning", False),
        ("rules_engine", "error", True),
        ("amazon_adapter", "error", True),
        ("amazon_adapter", "warning", False),
    ],
)
def test_inbox_groups_never_mark_an_inert_row_blocking(
    source: str, severity: str, blocking: bool
) -> None:
    """The grouped Inbox's issue member is blocking only for a non-inert ERROR, so a group of
    monitor or health alerts never sorts or shows as blocking (AC11, v2-4 D8)."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.services.inbox_groups import _issue_members

    issue = SimpleNamespace(
        id=uuid.uuid4(),
        listing_id=uuid.uuid4(),
        source=source,
        severity=severity,
        error_code="LISTING_SUPPRESSED",
        field_path="listing",
        marketplace="amazon",
        created_at=datetime(2026, 12, 9, tzinfo=UTC),
    )
    row = SimpleNamespace(issue=issue, product_id=None, sku=None, title=None, category=None)
    (member,) = _issue_members([row])
    assert member.blocking is blocking


@pytest.mark.parametrize(
    ("source", "code", "path", "error_class"),
    [
        ("monitor", "LISTING_SUPPRESSED", "listing", "compliance_error"),
        ("health", "BANNED_TERM", "content.title", "content_error"),
    ],
)
def test_an_inert_only_listing_reads_as_not_blocked(
    source: str, code: str, path: str, error_class: str
) -> None:
    """The resolution read's facts for a listing whose only open ERROR is a `health` or a
    `monitor` row: `open_blocking` False, no `waiting_repairs` and no `seller_action`. For health
    rows this is a V1-visible correction (the read before the inert rule counted them), shipped
    with no switch."""
    from types import SimpleNamespace

    from app.services.resolution.read import blocking_errors, labels, seller_action

    row = SimpleNamespace(
        id=uuid.uuid4(),
        listing_id=uuid.uuid4(),
        source=source,
        severity="error",
        status="open",
        error_code=code,
        error_class=error_class,
        field_path=path,
        marketplace_code=None,
        dedupe_key=f"{source}|{path}|{code}|",
        action_taken=None,
        human_task_id=None,
    )
    assert labels([row]) == {}  # the planner gives an inert row no lane
    open_errors = blocking_errors([row])
    assert open_errors == []
    # even a lane forced to the seller's reaches no seller action through the read's filter
    forced = {row.id: ("seller", "seller_input")}
    assert seller_action(open_errors, forced) is None  # type: ignore[arg-type]
    assert [r for r in open_errors if forced.get(r.id, ("",))[0] == "auto_repair"] == []
