"""v2-1 T17 (AC8; D11, D12; PLAN B9): `AmazonAdapter` as a `CatalogReader`, over the in-process
fake (no network): the export walk, the report read, and `read_listings` with its comma-SKU GETs,
oversize halving and the job's call budget."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from app.adapters.base import CatalogExportUnreadable, CatalogReader
from app.adapters.snapshots import CatalogExport, ExportStatus, ReadBudget
from tests.adapters.amazon_support import SELLER, spapi_client
from tests.support.fake_marketplace import FakeConfig, build_fake

DOC_BASE = "https://reports.fake.amazonaws.com"


async def public(host: str) -> list[str]:
    return ["52.95.1.1"]


def _app() -> Any:
    return build_fake(FakeConfig(report_doc_base=DOC_BASE))


def _adapter(app: Any, **client_over: Any) -> Any:
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper

    return AmazonAdapter(
        spapi_client(app, **client_over),
        ErrorMapper(()),
        report_transport=httpx.ASGITransport(app),
        report_resolver=public,
    )


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


def _store(app: Any, *skus: str, issues: list[dict[str, Any]] | None = None) -> None:
    for sku in skus:
        app.state.fake.spapi_items[(SELLER, sku)] = {
            "productType": "KURTA",
            "attributes": {"item_name": [{"value": f"Kurta {sku}"}]},
            "issues": issues or [],
        }


def _searches(app: Any) -> list[dict[str, Any]]:
    return [
        c
        for c in app.state.fake.calls
        if c["path"] == f"/listings/2021-08-01/items/{SELLER}" and c["method"] == "GET"
    ]


def _gets(app: Any) -> list[dict[str, Any]]:
    prefix = f"/listings/2021-08-01/items/{SELLER}/"
    return [c for c in app.state.fake.calls if c["path"].startswith(prefix)]


def _budget(gets: int = 200, searches: int = 200) -> ReadBudget:
    return ReadBudget(single_gets_left=gets, extra_search_calls_left=searches)


# ---- the export ----


async def test_export_walk_pending_to_done_and_rows() -> None:
    app = _app()
    rows = [{"sku": "SKU-1", "asin": "B0AAAAAAA1", "price": "499.00"}, {"sku": "SKU-2"}]
    await _control(
        app,
        spapi_report={"states": ["IN_QUEUE", "IN_PROGRESS", "DONE"]},
        spapi_catalog_listings={"rows": rows, "gzip": True},
    )
    adapter = _adapter(app)
    export_id = await adapter.start_catalog_export()
    states = [await adapter.catalog_export_status(export_id) for _ in range(3)]
    assert [s.state for s in states] == ["pending", "pending", "done"]
    assert states[2].document_id is not None
    export = await adapter.read_catalog_export(states[2].document_id)
    assert isinstance(export, CatalogExport) and export.malformed == 0
    assert [(r.seller_sku, r.asin) for r in export.rows] == [
        ("SKU-1", "B0AAAAAAA1"),
        ("SKU-2", None),
    ]
    await adapter.aclose()


@pytest.mark.parametrize(("final", "state"), [("FATAL", "failed"), ("CANCELLED", "cancelled")])
async def test_an_ended_report_is_failed_or_cancelled(final: str, state: Any) -> None:
    app = _app()
    await _control(app, spapi_report={"states": [final]})
    adapter = _adapter(app)
    status = await adapter.catalog_export_status(await adapter.start_catalog_export())
    assert status == ExportStatus(state=state)


async def test_report_in_another_locale_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    app = _app()
    german = b"\xef\xbb\xbfArtikelname\tH\xc3\xa4ndler-SKU\r\nKurta\tSKU-1\r\n"

    class Doc(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield german

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Doc())

    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.amazon.client import ReportDocument
    from app.adapters.error_map import ErrorMapper

    adapter = AmazonAdapter(
        spapi_client(app),
        ErrorMapper(()),
        report_transport=httpx.MockTransport(handler),
        report_resolver=public,
    )

    async def document(document_id: str) -> ReportDocument:
        return ReportDocument(url=SecretStr(f"{DOC_BASE}/__report_docs/x"), compression=None)

    monkeypatch.setattr(adapter._client, "get_report_document", document)
    with pytest.raises(CatalogExportUnreadable):
        await adapter.read_catalog_export("amzn1.spdoc.1")


# ---- read_listings ----


async def test_comma_sku_goes_to_one_get_the_rest_to_one_search() -> None:
    app = _app()
    plain = [f"SKU-{n}" for n in range(19)]
    _store(app, *plain, "A,B")
    adapter = _adapter(app)
    batch = await adapter.read_listings([*plain, "A,B"], budget=_budget())
    assert [s.seller_sku for s in batch.snapshots] == [*plain, "A,B"]
    assert batch.missing == [] and batch.skipped == {}
    assert len(_searches(app)) == 1 and len(_gets(app)) == 1
    assert all(s.offers is not None for s in batch.snapshots)


async def test_oversize_page_of_20_halves_to_10_and_10() -> None:
    app = _app()
    skus = [f"SKU-{n}" for n in range(20)]
    _store(app, *skus)
    await _control(app, spapi_search_oversize=skus)
    adapter = _adapter(app)
    budget = _budget()
    batch = await adapter.read_listings(skus, budget=budget)
    assert [s.seller_sku for s in batch.snapshots] == skus
    sizes = [len(parse_qs(c["query"])["identifiers"][0].split(",")) for c in _searches(app)]
    assert sizes == [20, 10, 10]
    assert budget.extra_search_calls_left == 198


async def test_oversize_single_sku_is_missing_without_endless_halving() -> None:
    app = _app()
    skus = ["HUGE", "OK-1", "OK-2"]
    _store(app, *skus)
    await _control(app, spapi_search_oversize={"HUGE": 5 * 1024 * 1024})
    adapter = _adapter(app)
    batch = await adapter.read_listings(skus, budget=_budget())
    assert batch.missing == ["HUGE"]
    assert sorted(s.seller_sku for s in batch.snapshots) == ["OK-1", "OK-2"]
    assert len(_searches(app)) <= 2 * len(skus) - 1


async def test_unknown_sku_is_missing() -> None:
    app = _app()
    _store(app, "SKU-1")
    adapter = _adapter(app)
    batch = await adapter.read_listings(["SKU-1", "NOPE", "NO,PE"], budget=_budget())
    assert [s.seller_sku for s in batch.snapshots] == ["SKU-1"]
    assert sorted(batch.missing) == ["NO,PE", "NOPE"]


def test_flipkart_adapter_is_not_a_catalog_reader() -> None:
    from tests.adapters.flipkart_support import flipkart_adapter

    assert not isinstance(flipkart_adapter(build_fake()), CatalogReader)
    assert isinstance(_adapter(build_fake()), CatalogReader)


async def test_single_get_cap() -> None:
    app = _app()
    commas = [f"A,{n}" for n in range(5)]
    _store(app, *commas)
    adapter = _adapter(app)
    budget = _budget(gets=2)
    batch = await adapter.read_listings(commas, budget=budget)
    assert len(_gets(app)) == 2 and _searches(app) == []
    assert batch.skipped == {"single_get_cap": 3}
    assert [s.seller_sku for s in batch.snapshots] == commas[:2]
    assert budget.single_gets_left == 0


async def test_extra_search_budget_bounds_the_halving() -> None:
    """Guard-must-fail: ignore the budget and the call count passes 2."""
    app = _app()
    skus = [f"SKU-{n}" for n in range(20)]
    _store(app, *skus)
    await _control(app, spapi_search_oversize=dict.fromkeys(skus, 5 * 1024 * 1024))
    adapter = _adapter(app)
    budget = _budget(searches=1)
    batch = await adapter.read_listings(skus, budget=budget)
    assert len(_searches(app)) <= 2
    assert batch.skipped == {"oversize": 20}
    assert batch.snapshots == [] and batch.missing == []
    assert budget.extra_search_calls_left == 0


async def test_session_token_scrubbed_on_search_and_get_paths() -> None:
    app = _app()
    adapter = _adapter(app)
    token = adapter._client._tokens.token
    issue = {"code": "1", "message": f"bad token {token} here", "severity": "ERROR"}
    _store(app, "SKU-1", "A,B", issues=[issue])
    batch = await adapter.read_listings(["SKU-1", "A,B"], budget=_budget())
    assert len(batch.snapshots) == 2
    for snapshot in batch.snapshots:
        (scrubbed,) = snapshot.issues
        assert token not in scrubbed["message"]
        assert "bad token" in scrubbed["message"]


async def test_duplicate_skus_read_once() -> None:
    app = _app()
    _store(app, "SKU-1")
    adapter = _adapter(app)
    batch = await adapter.read_listings(["SKU-1", "SKU-1"], budget=_budget())
    assert [s.seller_sku for s in batch.snapshots] == ["SKU-1"]
    assert "identifiers=SKU-1&" in _searches(app)[0]["query"]


async def test_partial_page_is_skipped_not_missing() -> None:
    app = _app()
    skus = [f"SKU-{n}" for n in range(9)]
    _store(app, *skus)
    await _control(app, spapi_search_paginate=3)  # 3 pages; the client reads 2
    adapter = _adapter(app)
    batch = await adapter.read_listings(skus, budget=_budget())
    assert len(batch.snapshots) == 6
    assert batch.missing == [] and batch.skipped == {"partial_page": 3}


@pytest.mark.parametrize(
    "bad", ["S" * 41, "BAD\x00SKU", "BAD\u200bSKU", ".", "..", "", "   ", "A,\x07"]
)
async def test_invalid_sku_is_skipped_never_fails_the_batch(bad: str) -> None:
    """Guard-must-fail: forward the bad SKU and the search raises ValueError for all 20."""
    app = _app()
    good = [f"SKU-{n}" for n in range(19)]
    _store(app, *good)
    adapter = _adapter(app)
    batch = await adapter.read_listings([*good, bad], budget=_budget())
    assert [s.seller_sku for s in batch.snapshots] == good
    assert batch.missing == [] and batch.skipped == {"invalid_sku": 1}
    assert len(_searches(app)) == 1 and _gets(app) == []
    (search,) = _searches(app)
    assert parse_qs(search["query"])["identifiers"][0].split(",") == good


async def test_more_than_20_plain_skus_are_searched_20_per_call() -> None:
    app = _app()
    skus = [f"SKU-{n}" for n in range(45)]
    _store(app, *skus)
    adapter = _adapter(app)
    budget = _budget()
    batch = await adapter.read_listings(skus, budget=budget)
    assert [s.seller_sku for s in batch.snapshots] == skus
    assert batch.missing == [] and batch.skipped == {}
    sizes = [len(parse_qs(c["query"])["identifiers"][0].split(",")) for c in _searches(app)]
    assert sizes == [20, 20, 5]
    assert budget.extra_search_calls_left == 200


async def test_local_exception_reaches_the_fake_on_the_endpoint_origin() -> None:
    """The worker passes APP_ENV and the endpoint; with `local` and the fake's own origin the
    download needs no `.amazonaws.com` link and resolves nothing."""
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper

    app = build_fake()  # the link is on the request's own origin, http://fake.test
    await _control(app, spapi_catalog_listings={"rows": [{"sku": "SKU-1"}]})

    async def never(host: str) -> list[str]:
        raise AssertionError("resolved a host")

    def adapter(env: str) -> AmazonAdapter:
        return AmazonAdapter(
            spapi_client(app),
            ErrorMapper(()),
            report_transport=httpx.ASGITransport(app),
            report_resolver=never,
            report_app_env=env,
            report_endpoint="http://fake.test",
        )

    local = adapter("local")
    status = await local.catalog_export_status(await local.start_catalog_export())
    assert status.document_id is not None
    export = await local.read_catalog_export(status.document_id)
    assert [r.seller_sku for r in export.rows] == ["SKU-1"]
    from app.adapters.base import MarketplaceUnavailable

    with pytest.raises(MarketplaceUnavailable):  # the default env allows no exception
        await adapter("production").read_catalog_export(status.document_id)
