"""Any clothing category, slice 1: a listing held back by nothing but a marketplace format Kuinn
does not hold reads as a draft everywhere, and never as a person's work. The pure rule here; that
the SQL of Home, the Inbox and the list filter agrees with it is
`tests/integration/test_other_clothing_states.py`."""

from __future__ import annotations

import asyncio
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
