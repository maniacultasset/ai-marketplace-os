"""`HealthScanSummaryOut.score_change`: whole points against the listing's previous scored scan,
null when the two scores do not compare. Over HTTP and the database:
`tests/integration/test_listing_health_scans_api.py`."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories.listing_health import PreviousScore
from app.services.health_scan_requests import score_change


def _row(
    score: str | None, checks: int | None = 3, engine: str | None = "e1", pack: int | None = None
) -> Any:
    return SimpleNamespace(
        score=None if score is None else Decimal(score),
        checks_version=checks,
        engine_version=engine,
        category_pack_version=pack,
    )


def _before(score: str, checks: int | None = 3, engine: str | None = "e1") -> PreviousScore:
    return PreviousScore(Decimal(score), checks, engine)


@pytest.mark.parametrize(
    ("now", "then", "change"),
    [
        ("72.00", "64.00", 8),
        ("64.00", "72.00", -8),
        ("64.00", "64.00", 0),
        ("72.50", "64.49", 9),  # shown as 73 and 64
        ("64.50", "64.49", 1),  # shown as 65 and 64; never rounded to even
    ],
)
def test_the_change_matches_the_two_scores_as_shown(now: str, then: str, change: int) -> None:
    assert score_change(_row(now), _before(then)) == change


@pytest.mark.parametrize(
    ("row", "before"),
    [
        (_row("70"), None),
        (_row(None), _before("60")),
        (_row("70", checks=4), _before("60")),
        (_row("70", engine="e2"), _before("60")),
        (_row("70", checks=None), _before("60", checks=None)),
        (_row("70", engine=None), _before("60", engine=None)),
        (_row("70", pack=1), _before("60")),
    ],
)
def test_scores_that_do_not_compare_give_no_change(row: Any, before: PreviousScore | None) -> None:
    assert score_change(row, before) is None
