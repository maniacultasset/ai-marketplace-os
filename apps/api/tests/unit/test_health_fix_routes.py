"""v2-5 T7 (AC1): every registry check routes to a V1 fix route; the V1 table is untouched."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, get_args

import pytest
from app.api.v1.schemas.listing_health import HealthFixSkipReason
from app.services.auto_fix.policy import MISSING_FACT, POLICY, Route, Routing
from app.services.listing_health import fix_routes
from app.services.listing_health.fix_routes import (
    CHECK_TARGETS,
    FIX_ROUTES,
    FIX_SKIP_REASONS,
    route_issue,
)
from app.services.resolution.merge import mergeable
from mkos_schemas.health import HealthIssue
from mkos_schemas.paths import is_valid_field_path

# the 34 checks of the TL 2.3 registry (the M1-04 seed is not in this tree yet; DEVIATIONS D-5)
REGISTRY = frozenset(
    [f"T{n:02d}" for n in range(1, 9)]
    + [f"S{n:02d}" for n in range(1, 8)]
    + [f"K{n:02d}" for n in range(1, 7)]
    + [f"A{n:02d}" for n in range(1, 9)]
    + [f"C{n:02d}" for n in range(1, 6)]
)


def issue(*checks: str, key: str = "k:1", **over: Any) -> HealthIssue:
    body: dict[str, Any] = {
        "issue_key": key,
        "check_ids": list(checks),
        "severity": "medium",
        "impact": Decimal("0.5"),
        "confidence": Decimal("0.8"),
        "effort": 1,
        "priority": Decimal("0.4"),
        "label": "content_quality",
        "recommendation": "Fix it",
    }
    return HealthIssue.model_validate({**body, **over})


def test_the_key_set_is_the_registry() -> None:
    assert len(REGISTRY) == 34
    assert set(FIX_ROUTES) == REGISTRY


@pytest.mark.parametrize(
    ("checks", "route", "kind"),
    [
        ([f"T{n:02d}" for n in range(1, 9)], Route.AI_FIELD, None),
        ([f"S{n:02d}" for n in range(1, 8)], Route.AI_FIELD, None),
        ([f"K{n:02d}" for n in range(1, 7)], Route.AI_FIELD, None),
        (["A01", "A02", "A04"], Route.ASK, MISSING_FACT),
        (["A05", "A06", "A07", "A08"], Route.ASK, None),
    ],
)
def test_group_routes(checks: list[str], route: Route, kind: str | None) -> None:
    for check in checks:
        row = FIX_ROUTES[check]
        assert row is not None and (row.route, row.task_kind) == (route, kind)


@pytest.mark.parametrize("check", ["A03", "C01", "C02", "C03", "C04", "C05"])
def test_not_fixable_here(check: str) -> None:
    assert FIX_ROUTES[check] is None


def test_multi_check_issue_takes_the_strictest() -> None:
    assert route_issue(issue("T01", "A05")).route is Route.ASK  # type: ignore[union-attr]
    assert route_issue(issue("T01", "A05", "C01")) is None
    assert route_issue(issue("T01", "K02")).route is Route.AI_FIELD  # type: ignore[union-attr]


@pytest.mark.parametrize("effort", [2, 3])
def test_an_issue_the_seller_must_settle_is_asked(effort: int) -> None:
    """Prod, 24 Dec: T06 with S07 is one wrong-fact issue; each check alone is a rewrite."""
    wrong = {"root_cause": "wrong_fact"}
    assert route_issue(issue("S07", "T06", effort=effort, **wrong)) == Routing(Route.ASK)
    assert route_issue(issue("S07", "T06", effort=1, **wrong)) == Routing(Route.AI_FIELD)


@pytest.mark.parametrize(
    ("cause", "checks"),
    [
        ("facts_incomplete", ("S02", "T03")),
        ("keyword_mapping_incomplete", ("K01", "T02")),
        (None, ("T06",)),
    ],
)
def test_effort_alone_never_stops_a_rewrite(cause: str | None, checks: tuple[str, ...]) -> None:
    """Engine 0.13.0 gives a group one fixed effort, whatever its checks need."""
    assert route_issue(issue(*checks, effort=2, root_cause=cause)) == Routing(Route.AI_FIELD)


def test_effort_never_loosens_a_stricter_route() -> None:
    assert route_issue(issue("C01", effort=2)) is None
    assert route_issue(issue("A01", effort=2)) == Routing(Route.ASK, task_kind=MISSING_FACT)
    assert route_issue(issue("A05", effort=1)) == Routing(Route.ASK)


def test_unknown_check_id_is_not_fixable() -> None:
    assert route_issue(issue("T99")) is None


def test_check_targets_are_mergeable_paths() -> None:
    assert set(CHECK_TARGETS) == {c for c, r in FIX_ROUTES.items() if r and r.route == "ai_field"}
    for paths in CHECK_TARGETS.values():
        for path in paths:
            assert is_valid_field_path(path) and mergeable(path)
    assert CHECK_TARGETS["K06"] == ("keywords.search_terms", "keywords.hidden_terms")


def test_skip_reasons_match_the_api() -> None:
    assert get_args(HealthFixSkipReason) == FIX_SKIP_REASONS


def test_policy_is_untouched() -> None:
    assert not hasattr(fix_routes, "POLICY")
    assert len(POLICY) == len(set(POLICY))
