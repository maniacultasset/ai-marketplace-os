"""v2-3 T16 (AC11; B1): a `health` mirror row is advisory. The display state's count
(`open_error_counts`), Home's open-error predicate (`open_errors()`) and its newest-error read
(`newest_open_errors`) each leave the inert sources out; the DB proof is T29's."""

from __future__ import annotations

import uuid
from typing import Any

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


def test_inert_sources() -> None:
    assert frozenset({"health"}) == INERT_ISSUE_SOURCES


async def test_display_count_leaves_health_out() -> None:
    session = _Capture()
    await ListingIssueRepository(session, TENANT).open_error_counts([(uuid.uuid4(), None)])  # type: ignore[arg-type]
    assert "listing_issues.source NOT IN ('health')" in _sql(session.statements[0])


def test_home_open_errors_leaves_health_out() -> None:
    assert "listing_issues.source NOT IN ('health')" in _sql(home.open_errors())


async def test_home_newest_open_errors_leaves_health_out() -> None:
    session = _Capture()
    await HomeIssueReads(session, TENANT).newest_open_errors([(uuid.uuid4(), None)])  # type: ignore[arg-type]
    assert "listing_issues.source NOT IN ('health')" in _sql(session.statements[0])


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
