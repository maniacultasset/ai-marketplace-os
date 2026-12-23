"""W4 FE-06: `ListingOut.latest_health`, the newest finished health scan of each listing on the
listings list (and detail). The mapping is pure; the page reads it in one query through
`HealthScanRepository.latest_for_listings`, and not at all while `LISTING_HEALTH_ENABLED` is off
(the field is then null, so the response means what it meant before the field)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.api.pagination import TaggedPageParams
from app.api.v1.routers import listings as listings_router
from app.api.v1.schemas.listings import ListingHealthOut, ListingOut
from app.core.config import get_settings
from app.core.rbac import Principal
from app.repositories.listing_health import HealthScanRepository, LatestScan
from app.services import listing_reads
from app.services.listing_reads import ListingsPage, health_by_listing, latest_health
from fastapi import Response
from pydantic import ValidationError
from sqlalchemy import Select
from sqlalchemy.dialects import postgresql

TENANT = uuid.UUID(int=0xA)
PRINCIPAL = Principal(uuid.UUID(int=0xB), TENANT, "operator", "op@acme.test", "jti")
AT = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)
LISTING_A = uuid.UUID(int=0x1A)
LISTING_B = uuid.UUID(int=0x1B)


def _scan(score: Decimal | None = Decimal("74.50"), **kw: Any) -> LatestScan:
    values: dict[str, Any] = {
        "scan_id": uuid.UUID(int=0x5C),
        "status": "succeeded",
        "score": score,
        "band": "needs_work",
        "confidence": "high",
        "finished_at": AT,
        "coverage": Decimal("0.8800"),
    }
    return LatestScan(**{**values, **kw})


def _listing_row(listing_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": listing_id,
        "product_id": uuid.UUID(int=0xBEEF),
        "marketplace": "amazon",
        "status": "published",
        "marketplace_state": "live",
        "status_changed_at": AT,
        "created_at": AT,
        "updated_at": AT,
        **extra,
    }


# ---- the mapping ----


def test_a_scored_scan_maps_to_the_summary_fields() -> None:
    got = latest_health(_scan())
    assert got == {
        "scan_id": uuid.UUID(int=0x5C),
        "score": Decimal("74.50"),
        "band": "needs_work",
        "coverage": Decimal("0.8800"),
        "confidence": "high",
        "finished_at": AT,
    }
    out = ListingHealthOut.model_validate(got).model_dump(mode="json")
    assert out["coverage"] == "0.8800"
    assert out["score"] == "74.50" and out["finished_at"] == "2026-12-21T09:30:00Z"


@pytest.mark.parametrize("status", ["failed", "unavailable", "succeeded"])
def test_a_scan_without_a_score_is_null(status: str) -> None:
    assert latest_health(_scan(None, status=status, band=None, confidence=None)) is None


def test_no_scan_is_null() -> None:
    assert latest_health(None) is None


def test_an_insufficient_data_band_with_a_score_is_kept() -> None:
    got = latest_health(_scan(Decimal("40"), band="insufficient_data", confidence="low"))
    assert got is not None and got["band"] == "insufficient_data"


def test_the_out_model_refuses_an_unknown_band_and_an_out_of_range_score() -> None:
    with pytest.raises(ValidationError):
        ListingHealthOut.model_validate({**latest_health(_scan()), "band": "great"})  # type: ignore[dict-item]
    with pytest.raises(ValidationError):
        ListingHealthOut.model_validate({**latest_health(_scan()), "score": Decimal("100.5")})  # type: ignore[dict-item]


def test_listing_out_defaults_latest_health_to_null() -> None:
    assert ListingOut.model_validate(_listing_row(LISTING_A)).latest_health is None
    body = ListingOut.model_validate(
        _listing_row(LISTING_A, latest_health=latest_health(_scan()))
    ).model_dump(mode="json")
    assert body["latest_health"]["band"] == "needs_work"


# ---- the page load ----


class _Scans:
    def __init__(self, found: dict[uuid.UUID, LatestScan]) -> None:
        self.found = found
        self.calls: list[list[uuid.UUID]] = []

    async def latest_for_listings(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, LatestScan]:
        self.calls.append(list(ids))
        return self.found


class _Uow:
    def __init__(self, scans: Any) -> None:
        self.health_scans = scans


class _Refuses:
    async def latest_for_listings(self, ids: list[uuid.UUID]) -> Any:
        raise AssertionError("health read while the switch is off")


async def test_the_whole_page_is_one_repository_call() -> None:
    scans = _Scans({LISTING_A: _scan()})
    got = await health_by_listing(_Uow(scans), [LISTING_A, LISTING_B], enabled=True)
    assert scans.calls == [[LISTING_A, LISTING_B]]
    first = got[LISTING_A]
    assert first is not None and first["score"] == Decimal("74.50")
    assert got[LISTING_B] is None


async def test_switch_off_reads_nothing() -> None:
    assert await health_by_listing(_Uow(_Refuses()), [LISTING_A], enabled=False) == {}


async def test_an_empty_page_reads_nothing() -> None:
    assert await health_by_listing(_Uow(_Refuses()), [], enabled=True) == {}


# ---- the query ----


class _Result:
    def all(self) -> list[Any]:
        return [
            (
                LISTING_A,
                uuid.UUID(int=1),
                "succeeded",
                Decimal("80"),
                "healthy",
                "high",
                AT,
                Decimal("0.9"),
            ),
            (None, uuid.UUID(int=2), "failed", None, None, None, AT, None),
        ]


class _Db:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}
        self.statements: list[Select[Any]] = []

    async def execute(self, stmt: Select[Any]) -> _Result:
        self.statements.append(stmt)
        return _Result()


async def test_latest_for_listings_is_one_tenant_scoped_distinct_on_read() -> None:
    db = _Db()
    found = await HealthScanRepository(db, TENANT).latest_for_listings(  # type: ignore[arg-type]
        [LISTING_B, LISTING_A, LISTING_A]
    )
    assert len(db.statements) == 1
    stmt = db.statements[0]
    sql = str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert sql.startswith("SELECT DISTINCT ON (owner_listing_id)")
    assert "health_scans.tenant_id = " in sql
    assert sql.count("listing_snapshots.tenant_id = ") == 2  # the key and the snapshot filter
    assert "report" not in sql and "input_digest" not in sql
    assert "ORDER BY owner_listing_id, health_scans.created_at DESC, health_scans.id DESC" in sql
    # a row whose snapshot is no longer the listing's (key NULL) is dropped
    assert list(found) == [LISTING_A]
    assert found[LISTING_A].score == Decimal("80") and found[LISTING_A].band == "healthy"
    assert found[LISTING_A].coverage == Decimal("0.9")


async def test_latest_for_listings_with_no_ids_sends_no_query() -> None:
    db = _Db()
    assert await HealthScanRepository(db, TENANT).latest_for_listings([]) == {}  # type: ignore[arg-type]
    assert db.statements == []


# ---- the route passes the switch ----


@pytest.mark.parametrize(("value", "expected"), [("off", False), ("on", True)])
async def test_the_list_route_passes_the_tenant_switch(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    settings = get_settings().model_copy(update={"listing_health_enabled": value})
    monkeypatch.setattr(listings_router, "get_settings", lambda: settings)
    seen: dict[str, Any] = {}

    async def fake_list(principal: Principal, **kwargs: Any) -> ListingsPage:
        seen.update(kwargs)
        health = latest_health(_scan()) if kwargs["health"] else None
        row = {**_listing_row(LISTING_A), "latest_health": health}
        return ListingsPage(items=[row], has_more=False, next_key=None, tag="recent")

    monkeypatch.setattr(listing_reads, "list_listings", fake_list)
    page = TaggedPageParams(limit=50, cursor=None)
    out = await listings_router.listings_list(page, PRINCIPAL)
    assert seen["health"] is expected
    body = out.model_dump(mode="json")["data"][0]
    assert (body["latest_health"] is not None) is expected


@pytest.mark.parametrize(("value", "expected"), [("off", False), ("on", True)])
async def test_the_detail_route_passes_the_tenant_switch(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    settings = get_settings().model_copy(update={"listing_health_enabled": value})
    monkeypatch.setattr(listings_router, "get_settings", lambda: settings)
    seen: dict[str, Any] = {}

    async def fake_detail(
        principal: Principal, listing_id: uuid.UUID, *, health: bool
    ) -> tuple[dict[str, Any], None]:
        seen["health"] = health
        return {**_listing_row(listing_id), "latest_health": None}, None

    monkeypatch.setattr(listing_reads, "detail", fake_detail)

    await listings_router.listings_get(LISTING_A, PRINCIPAL, Response())
    assert seen["health"] is expected


async def test_the_content_edit_reads_no_health_while_off(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_uow(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("unit of work opened while the switch is off")

    monkeypatch.setattr(listing_reads, "tenant_uow", no_uow)
    assert await listing_reads.health_of(PRINCIPAL, LISTING_A, enabled=False) is None
