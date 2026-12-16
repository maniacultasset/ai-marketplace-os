"""v2-1 T21 (AC12): `CatalogReaderView`, the catalog import's only handle on a marketplace: the
four catalog reads and `aclose`, the error mapping to the reader signals, and a refusal for an
adapter that cannot read a whole catalog. No network: the fakes run in process."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.base import (
    AuthExpired,
    CatalogExportUnreadable,
    MarketplaceUnavailable,
    PermissionDenied,
    RateLimited,
)
from app.adapters.snapshots import ExportStatus, ReadBudget
from app.workers import catalog_readers as cr
from app.workers.catalog_readers import (
    AccountInactive,
    CatalogReaderView,
    ExportUnreadable,
    NotCatalogReadable,
    ReadFailed,
    open_catalog_reader,
    set_catalog_reader_factory,
)
from mkos_schemas.codes import ErrorCode
from tests.adapters.amazon_support import spapi_client
from tests.support.fake_marketplace import build_fake

TENANT, ACCOUNT = uuid.uuid4(), uuid.uuid4()


def _report() -> Any:
    from app.adapters.amazon.client import failure

    return failure(ErrorCode.MARKETPLACE_UNAVAILABLE, "x")


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    yield
    set_catalog_reader_factory(None)


def _amazon(app: Any) -> Any:
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper

    return AmazonAdapter(spapi_client(app), ErrorMapper(()))


def test_view_exposes_exactly_the_four_reads_and_aclose() -> None:
    view = CatalogReaderView(_amazon(build_fake()))
    public = {name for name in dir(view) if not name.startswith("_")}
    assert public == {
        "start_catalog_export",
        "catalog_export_status",
        "read_catalog_export",
        "read_listings",
        "aclose",
    }
    assert CatalogReaderView.__slots__ == ("__adapter",)
    assert not hasattr(CatalogReaderView, "__getattr__")
    assert not hasattr(view, "__dict__")
    for name in ("create_listing", "update_listing", "publish_listing", "get_listing"):
        assert not hasattr(view, name)
    assert repr(view) == "CatalogReaderView()"


class Failing:
    """A `CatalogReader` whose every read raises `error`."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.closed = False

    async def start_catalog_export(self) -> str:
        raise self.error

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        raise self.error

    async def read_catalog_export(self, document_id: str) -> Any:
        raise self.error

    async def read_listings(self, skus: Any, *, budget: ReadBudget) -> Any:
        raise self.error

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("error", "signal"),
    [
        (AuthExpired(_report()), AccountInactive),
        (CatalogExportUnreadable(_report()), ExportUnreadable),
        (MarketplaceUnavailable(_report()), ReadFailed),
        (RateLimited(_report()), ReadFailed),
        (PermissionDenied(_report()), ReadFailed),
    ],
)
async def test_error_mapping(error: Exception, signal: type[Exception]) -> None:
    view = CatalogReaderView(Failing(error))
    calls = [
        view.start_catalog_export(),
        view.catalog_export_status("1"),
        view.read_catalog_export("d"),
        view.read_listings(["A"], budget=ReadBudget(1, 1)),
    ]
    for call in calls:
        with pytest.raises(signal) as caught:
            await call
        assert caught.value.__context__ is None or caught.value.__suppress_context__


async def test_view_passes_reads_through() -> None:
    app = build_fake()
    app.state.fake.spapi_items[("A1FAKESELLER", "SKU-1")] = {
        "productType": "KURTA",
        "attributes": {},
        "issues": [],
    }
    view = CatalogReaderView(_amazon(app))
    batch = await view.read_listings(["SKU-1"], budget=ReadBudget(1, 1))
    assert [s.seller_sku for s in batch.snapshots] == ["SKU-1"]
    export_id = await view.start_catalog_export()
    assert (await view.catalog_export_status(export_id)).state == "done"
    await view.aclose()


async def test_flipkart_adapter_refused_and_closed() -> None:
    from tests.adapters.flipkart_support import flipkart_adapter

    adapter = flipkart_adapter(build_fake())
    closed: list[bool] = []
    original = adapter.aclose

    async def aclose() -> None:
        closed.append(True)
        await original()

    adapter.aclose = aclose

    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return adapter

    set_catalog_reader_factory(factory)
    with pytest.raises(NotCatalogReadable):
        await open_catalog_reader(TENANT, ACCOUNT)
    assert closed == [True]


async def test_open_maps_auth_and_other_failures() -> None:
    async def expired(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        raise AuthExpired(_report())

    async def down(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        raise MarketplaceUnavailable(_report())

    set_catalog_reader_factory(expired)
    with pytest.raises(AccountInactive):
        await open_catalog_reader(TENANT, ACCOUNT)
    set_catalog_reader_factory(down)
    with pytest.raises(ReadFailed):
        await open_catalog_reader(TENANT, ACCOUNT)


async def test_open_gives_a_view_over_an_amazon_adapter() -> None:
    app = build_fake()

    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return _amazon(app)

    set_catalog_reader_factory(factory)
    view = await open_catalog_reader(TENANT, ACCOUNT)
    assert isinstance(view, CatalogReaderView)
    await view.aclose()


def test_factory_reset_restores_open_adapter() -> None:
    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return None

    set_catalog_reader_factory(factory)
    assert cr._factory is factory
    set_catalog_reader_factory(None)
    assert cr._factory is cr._default


# ---- T31: the `catalog-import-reader-only` import contract ----


def _contract(name: str) -> dict[str, list[str]]:
    import configparser
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]
    parser = configparser.ConfigParser()
    parser.read(root / ".importlinter", encoding="utf-8")
    section = parser[f"importlinter:contract:{name}"]
    return {k: section[k].split() for k in ("source_modules", "forbidden_modules")}


def test_catalog_import_contract_forbids_the_mutating_doors() -> None:
    contract = _contract("catalog-import-reader-only")
    assert "app.services.listing_health" in contract["source_modules"]
    assert {
        "app.workers.adapters",
        "app.adapters.base",
        "app.adapters.amazon.adapter",
        "app.adapters.amazon.client",
        "app.adapters.amazon.reports",
    } <= set(contract["forbidden_modules"])
    assert "app.adapters.amazon.reports" in _contract("listing-health-pure")["forbidden_modules"]


def test_the_import_job_joins_the_contract_once_it_exists() -> None:
    from pathlib import Path

    job = Path(__file__).resolve().parents[2] / "app" / "workers" / "catalog_import.py"
    if job.exists():
        sources = _contract("catalog-import-reader-only")["source_modules"]
        assert "app.workers.catalog_import" in sources
