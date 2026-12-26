"""Any clothing category, slice 1: a listing held back by nothing but a marketplace format Kuinn
does not hold reads as a draft everywhere, and never as a person's work. The pure rule here; that
the SQL of Home, the Inbox and the list filter agrees with it is
`tests/integration/test_other_clothing_states.py`."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories import home
from app.repositories.listing_issues import issue_in_inbox
from app.repositories.templates import CategoryTemplateRepository
from app.services.listing_display import display_fields, display_state
from sqlalchemy.dialects import postgresql

WAITING = "waiting_for_format"


def _row(status: str, reason: str | None = None) -> Any:
    return SimpleNamespace(status=status, status_reason=reason)


@pytest.mark.parametrize(
    ("status", "reason", "needs_you", "publish_state", "shown"),
    [
        ("needs_review", None, 0, WAITING, "draft"),
        ("validated", None, 0, WAITING, "draft"),
        # blocked by a check for the missing format alone, before it read as waiting
        ("blocked", "validation_errors", 0, WAITING, "draft"),
        ("blocked", "corrections_exhausted", 0, WAITING, "draft"),
        # a real problem beside it is still the seller's
        ("needs_review", None, 1, WAITING, "needs_you"),
        ("blocked", "validation_errors", 1, WAITING, "needs_you"),
        # a person or a question blocked it: the format is not what holds it
        ("blocked", "rejected", 0, WAITING, "blocked"),
        ("blocked", "human_task_open", 0, WAITING, "blocked"),
        ("generating", None, 0, WAITING, "working"),
        # a category with a format reads exactly as before
        ("needs_review", None, 0, "open", "needs_review"),
        ("validated", None, 0, "open", "ready_to_approve"),
        ("blocked", "validation_errors", 0, "open", "blocked"),
        ("validated", None, 0, None, "ready_to_approve"),
    ],
)
def test_display_state(
    status: str, reason: str | None, needs_you: int, publish_state: Any, shown: str
) -> None:
    row = _row(status, reason)
    assert display_state(row, needs_you, publish_state) == shown
    assert display_fields(row, needs_you, publish_state) == {
        "display_state": shown,
        "needs_you_count": needs_you,
        "publish_state": publish_state,
    }


def _sql(clause: Any) -> str:
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    return str(clause.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def test_every_read_of_a_persons_work_leaves_the_missing_format_out() -> None:
    for clause in (home.open_errors(), issue_in_inbox()):
        assert "error_code = 'CATEGORY_NOT_MAPPED'" in _sql(clause)
        assert "NOT (listing_issues.error_code" in _sql(clause)


def test_a_waiting_listings_own_check_rows_count_on_every_version() -> None:
    """An open row keeps the version it was first opened on, so after an edit the missing format
    and a problem beside it still count; the row of a listing with a format does not. That the
    screens agree on a database: `test_an_edited_or_rewritten_waiting_draft_reads_as_before`."""
    from app.repositories.listing_issues import counted_version, still_open

    waits = _sql(still_open())
    assert "listing_issues.source IN ('rules_engine', 'vision_model', 'schema')" in waits
    assert "error_code = 'CATEGORY_NOT_MAPPED'" in waits
    assert ".tenant_id = listing_issues.tenant_id" in waits
    assert ".listing_id = listing_issues.listing_id" in waits
    for clause in (home.open_errors(), home.waiting_only()):
        assert "_1.source = 'schema'" in _sql(clause)
    assert _sql(counted_version()).startswith("CASE WHEN")


def test_a_placeholder_type_is_no_type_of_any_marketplace() -> None:
    class Session:
        asked = 0

        async def execute(self, stmt: Any) -> Any:
            self.asked += 1
            return SimpleNamespace(scalar_one_or_none=lambda: "SHIRT")

    session: Any = Session()
    repo = CategoryTemplateRepository(session)
    assert asyncio.run(repo.product_type("amazon", "other_clothing")) is None
    assert session.asked == 0
    assert asyncio.run(repo.product_type("amazon", "tshirts")) == "SHIRT"


@pytest.mark.parametrize(
    ("status", "reason", "waiting", "paused", "checked"),
    [
        # blocked by a check, the missing format among its reasons: opening it asks again
        ("blocked", "validation_errors", True, False, True),
        ("blocked", "corrections_exhausted", True, False, True),
        ("needs_review", None, True, False, True),
        # another block, a person's rejection or an open question: as before, never on a read
        ("blocked", "validation_errors", False, False, False),
        ("blocked", "rejected", True, False, False),
        ("blocked", "human_task_open", True, False, False),
        ("blocked", "validation_errors", True, True, False),
    ],
)
def test_opening_a_draft_blocked_for_the_missing_format_checks_it_again(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    reason: str | None,
    waiting: bool,
    paused: bool,
    checked: bool,
) -> None:
    """Else a draft blocked before it read as waiting would say so for ever, also after the format
    arrived, and no list would show it as work."""
    from app.services import listing_display, listing_validate

    row = SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        status_reason=reason,
        current_version_id=uuid.uuid4(),
        status_changed_at=None,
        paused_at="then" if paused else None,
        archived_at=None,
    )
    ran: list[Any] = []

    class Listings:
        async def get_for_update(self, listing_id: Any, **_: Any) -> Any:
            return row

        async def get(self, listing_id: Any) -> Any:
            return row

    class Issues:
        async def waiting_for_format(self, pairs: Any) -> set[Any]:
            return {pair[0] for pair in pairs} if waiting else set()

    async def stale(uow: Any, listing: Any) -> bool:
        return True

    async def validate(uow: Any, principal: Any, listing_id: Any, version_id: Any) -> None:
        ran.append(listing_id)

    monkeypatch.setattr(listing_display, "is_stale", stale)
    monkeypatch.setattr(listing_validate, "validate_listing", validate)
    uow: Any = SimpleNamespace(listings=Listings(), listing_issues=Issues())
    principal: Any = SimpleNamespace(user_id=uuid.uuid4())
    asyncio.run(listing_display.recheck_stale(uow, principal, row))
    assert bool(ran) is checked
    # a list's page never spends a check on a blocked row
    ran.clear()
    listing_display._checked.clear()
    asyncio.run(listing_display.recheck_page(uow, principal, [row], cap=None))
    assert bool(ran) is (checked and status == "needs_review")
    listing_display._checked.clear()
