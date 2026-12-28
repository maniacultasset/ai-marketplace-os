"""W3C-21: the publish guard below `live_tested` is built but unreachable in prod (Q9 default).

Pinned here: the switch is a module constant, False, and no setting, environment value or V2
switch can turn it on; with it off the publish path reads no support data at all (a resolver
that raises is never called), so the output is byte-identical. With it monkeypatched on (local
only): Amazon T-shirts and kurta sets (`api_validated` today) are refused per item with
CATEGORY_NOT_MAPPED before anything is enqueued, a `live_tested` cell publishes, and lamps (not
in the launch matrix) and a category the matrix does not name are never refused."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.core.flags import V2_SWITCHES
from app.core.request_context import request_context
from app.services import category_availability as ca
from app.services import publish as svc
from mkos_schemas.codes import ErrorCode
from tests.unit.test_publish_service import _listing, _Nested, _pinned, _principal, _uow

NOW = datetime(2026, 12, 14, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _keywords_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "full_keywords", AsyncMock(return_value=None))


def test_enforcement_is_off_and_pinned_off() -> None:
    """Q9/Q10: flip this only with the owner's Live-test records for Amazon T-shirts and kurta."""
    assert ca.ENFORCE_SUPPORT_LEVEL is False


def test_no_setting_or_switch_can_turn_it_on() -> None:
    """Q9 default: no new publish-guard switch: no V2 switch and no setting names a support or
    publish guard."""
    assert not [s for s in V2_SWITCHES if "SUPPORT" in s or "PUBLISH_GUARD" in s]
    names = set(Settings.model_fields)
    assert not {n for n in names if "support_level" in n or "publish_guard" in n}


def _boom(*_: object, **__: object) -> NoReturn:
    raise AssertionError("the support data was read with the guard off")


@pytest.mark.parametrize("category", ["tshirts", "ethnic_wear_kurta_sets", "jeans", "lamps_x"])
def test_off_reads_nothing(category: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ca, "publish_refused", _boom)
    monkeypatch.setattr(ca, "support_for", _boom)
    svc._require_support(_listing(category=category))


async def _batch(listing: Any) -> tuple[Any, Any]:
    # the approved version pinned the listing's own category
    uow = _uow(templates__pinned=AsyncMock(return_value=_pinned(listing.category)))
    uow.batches = SimpleNamespace(
        insert=AsyncMock(return_value=SimpleNamespace(id=uuid.UUID(int=3)))
    )
    uow.listings.lock_many = AsyncMock(return_value={listing.id: listing})
    uow.session = SimpleNamespace(begin_nested=_Nested)
    with request_context("req-guard"):
        _, outcomes = await svc.publish_batch(
            uow, _principal(), [svc.PublishItemIn(listing.id)], http_key="k"
        )
    return uow, outcomes[0]


@pytest.mark.parametrize("category", ["tshirts", "ethnic_wear_kurta_sets"])
async def test_off_the_v1_categories_publish(
    category: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ca, "support_for", _boom)
    uow, outcome = await _batch(_listing(category=category))
    assert (outcome.http_status, outcome.listing_status) == (202, "publishing")
    uow.job_runs.enqueue.assert_awaited_once()


@pytest.mark.parametrize("category", ["tshirts", "ethnic_wear_kurta_sets"])
async def test_on_below_live_tested_is_refused_before_enqueue(
    category: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ca, "ENFORCE_SUPPORT_LEVEL", True)
    uow, outcome = await _batch(_listing(category=category))
    assert outcome.http_status == 409
    assert outcome.job_id is None
    assert outcome.error is not None
    assert outcome.error.error_code is ErrorCode.CATEGORY_NOT_MAPPED
    assert outcome.error.errors[0].message == ca.NOT_LIVE_TESTED_MESSAGE
    uow.job_runs.enqueue.assert_not_awaited()  # no job row
    uow.listings.move.assert_not_awaited()


@pytest.mark.parametrize("category", ["home_decor_lamps", "not_in_the_matrix_x"])
async def test_on_a_category_outside_the_matrix_is_never_refused(
    category: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lamps is not in the launch matrix: an existing lamps listing still publishes."""
    monkeypatch.setattr(ca, "ENFORCE_SUPPORT_LEVEL", True)
    assert ca.support_for(category, "amazon", as_of=NOW) is None
    _, outcome = await _batch(_listing(category=category))
    assert (outcome.http_status, outcome.listing_status) == (202, "publishing")


async def test_on_a_live_tested_cell_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import support_levels as sl

    table = sl.support_levels()
    lifted = [
        (
            c.model_copy(
                update={"support": MappingProxyType({**c.support, "amazon": "live_tested"})}
            )
            if c.id == "tshirts"
            else c
        )
        for c in table.categories
    ]
    monkeypatch.setattr(
        ca, "support_levels", lambda: table.model_copy(update={"categories": tuple(lifted)})
    )
    monkeypatch.setattr(ca, "ENFORCE_SUPPORT_LEVEL", True)
    assert not ca.publish_refused("tshirts", "amazon", as_of=NOW)
    _, outcome = await _batch(_listing(category="tshirts"))
    assert outcome.http_status == 202


async def test_on_a_bulk_refusal_is_per_item(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ca, "ENFORCE_SUPPORT_LEVEL", True)
    shirt = _listing(category="tshirts")
    lamp = _listing(id=uuid.UUID(int=12), category="home_decor_lamps")
    pins = {shirt.id: "tshirts", lamp.id: "home_decor_lamps"}
    uow = _uow()
    uow.listing_versions.get = AsyncMock(
        side_effect=lambda lid, _v: SimpleNamespace(category_template_id=lid)
    )
    uow.templates.pinned = AsyncMock(side_effect=lambda lid: _pinned(pins[lid]))
    uow.batches = SimpleNamespace(
        insert=AsyncMock(return_value=SimpleNamespace(id=uuid.UUID(int=3)))
    )
    uow.listings.lock_many = AsyncMock(return_value={shirt.id: shirt, lamp.id: lamp})
    uow.session = SimpleNamespace(begin_nested=_Nested)
    with request_context("req-bulk"):
        _, outcomes = await svc.publish_batch(
            uow,
            _principal(),
            [svc.PublishItemIn(shirt.id), svc.PublishItemIn(lamp.id)],
            http_key="k",
        )
    assert [o.http_status for o in outcomes] == [409, 202]
    assert uow.job_runs.enqueue.await_count == 1


def test_on_the_matrix_cells_today() -> None:
    """The shipped cells: nothing is `live_tested`, so every named category is refused when on;
    the guard never looks at a marketplace the cell does not name as live tested."""
    for category in ("tshirts", "ethnic_wear_kurta_sets", "jeans", "shirts", "unnamed_1"):
        assert ca.publish_refused(category, "amazon", as_of=NOW), category
    assert not ca.publish_refused("home_decor_lamps", "amazon", as_of=NOW)
    assert not ca.publish_refused(None, "amazon", as_of=NOW)
