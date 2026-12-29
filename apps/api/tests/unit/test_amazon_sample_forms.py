"""The forms Amazon's own reference samples show, next to the forms its schemas describe: a report
id with letters, a hex checksum of a product type schema, a marketplace list without the `payload`
wrapper, and the price condition in small letters. Each is read; what protects a request or a
stored definition stays refused. Over the in-process fake (no network)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from app.adapters.amazon.client import ReportStatus
from app.adapters.amazon.definitions import DefinitionsClient, LinkPolicy, SchemaInvalid
from app.adapters.amazon.market import parse_competitive_pricing
from app.adapters.base import MarketplaceUnavailable
from app.adapters.market import MarketAmount
from app.core.config import Settings
from app.workers.amazon_check import CheckDeps, _Run
from tests.adapters.amazon_support import spapi_client
from tests.support.fake_marketplace import build_fake

REPORT = "GET_MERCHANT_LISTINGS_ALL_DATA"
MARKET = "A21TJRUUN4KGV"
ASIN = "B0ABCDEF12"


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


# ---- the report id ----


@pytest.mark.parametrize(
    "report_id",
    ["50001", "ID323", "GET_FBA_FULFILLMENT_REMOVAL_SHIPMENT_DETAIL_DATA_IN_report_01_DONE"],
)
async def test_a_report_id_with_letters_is_created_and_polled(report_id: str) -> None:
    app = build_fake()
    await _control(app, spapi_report={"states": ["DONE"], "id": report_id})
    client = spapi_client(app)
    assert await client.create_report(REPORT) == report_id
    assert await client.get_report(report_id) == ReportStatus(
        "DONE", f"amzn1.spdoc.1.4.eu.{report_id}"
    )
    await client.aclose()


@pytest.mark.parametrize("bad", ["../x", "..", "a/b", "a b", "a?b", "a%2Fb", "", "A" * 129])
async def test_an_id_that_is_not_one_path_part_is_refused(bad: str) -> None:
    app = build_fake()
    await _control(app, spapi_report={"states": ["DONE"], "id": bad})
    client = spapi_client(app)
    with pytest.raises(MarketplaceUnavailable):
        await client.create_report(REPORT)
    before = len(app.state.fake.calls)
    with pytest.raises(ValueError):
        await client.get_report(bad)
    assert len(app.state.fake.calls) == before
    await client.aclose()


# ---- the checksum of a product type schema ----


async def _public(host: str) -> list[str]:
    return ["52.95.1.1"]


class _Checksum(httpx.AsyncBaseTransport):
    """The fake, with the definition's checksum changed by `edit`."""

    def __init__(self, app: Any, edit: Any) -> None:
        self.inner = httpx.ASGITransport(app)
        self.edit = edit

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        reply = await self.inner.handle_async_request(request)
        await reply.aread()
        body = json.loads(reply.content)
        body["schema"]["checksum"] = self.edit(body["schema"]["checksum"])
        return httpx.Response(reply.status_code, json=body)


def _definitions(app: Any, edit: Any = None) -> DefinitionsClient:
    over = {} if edit is None else {"transport": _Checksum(app, edit)}
    return DefinitionsClient(
        spapi_client(app, **over),
        marketplace_id=MARKET,
        link_policy=LinkPolicy((".amazonaws.com",)),
        transport=httpx.ASGITransport(app),
        resolver=_public,
    )


async def test_a_hex_checksum_that_matches_is_accepted() -> None:
    app = build_fake()
    base64_form = await _definitions(app).get_product_type("KURTA")
    await _control(app, ptd={"hex_checksum": True})
    assert (await _definitions(app).get_product_type("KURTA")).digest == base64_form.digest


@pytest.mark.parametrize("hex_form", [True, False])
async def test_a_wrong_checksum_is_refused_in_both_forms(hex_form: bool) -> None:
    app = build_fake()
    await _control(app, ptd={"hex_checksum": hex_form, "bad_checksum": True})
    with pytest.raises(SchemaInvalid):
        await _definitions(app).get_product_type("KURTA")


MD5_OF_X = "9dd4e461268c8034f5c8564e155c67a6"


@pytest.mark.parametrize("wrong", ["", "0" * 32, MD5_OF_X, "c7af9479"])
async def test_a_checksum_of_something_else_is_refused(wrong: str) -> None:
    with pytest.raises(SchemaInvalid):
        await _definitions(build_fake(), lambda _real: wrong).get_product_type("KURTA")


# ---- the marketplaces of the account ----


async def _participation_step(scenario: str) -> tuple[str, str]:
    app = build_fake()
    await _control(app, spapi_participations=scenario)
    settings = Settings(app_env="local", _env_file=None)
    run = _Run(
        uuid.uuid4(),
        staff_email="staff@example.com",
        ean="5449000000996",
        asin=None,
        settings=settings,
        deps=CheckDeps(transport=httpx.ASGITransport(app)),
        clock=lambda: 0.0,
    )
    run.sp = spapi_client(app)
    run.definitions = _definitions(app)
    return await run.participations()


async def test_a_marketplace_list_without_the_wrapper_is_read() -> None:
    wrapped = await _participation_step("participating")
    assert wrapped[0] == "PASS"
    assert await _participation_step("bare_list") == wrapped


# ---- the condition of a competitive price ----


async def _price(condition: str) -> Any:
    app = build_fake()
    await _control(app, spapi_pricing={ASIN: {"amount": "499.50", "condition": condition}})
    reply = await spapi_client(app).get_competitive_pricing([ASIN])
    return parse_competitive_pricing(reply.json, asins=[ASIN], currency="INR")[ASIN]


@pytest.mark.parametrize("condition", ["New", "new"])
async def test_a_new_item_price_counts_in_either_spelling(condition: str) -> None:
    assert (await _price(condition)).price == MarketAmount("499.50", "INR")


@pytest.mark.parametrize("condition", ["used", "Used", "Refurbished", "new_open_box", "", "None"])
async def test_every_other_condition_is_no_price(condition: str) -> None:
    assert (await _price(condition)).cannot_measure == ("price",)
