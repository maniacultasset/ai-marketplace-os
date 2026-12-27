"""S20 T10 (AC3 backoff, AC11, AC12; C2, C4, C16): the SP-API HTTP client, over the in-process
fake (no network)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from tests.adapters.amazon_support import SELLER, FakeTokens, FixedRng, spapi_client
from tests.support.fake_marketplace import CANARY, build_fake
from tests.support.fault_transport import FaultTransport

BODY = {"productType": "KURTA", "requirements": "LISTING_PRODUCT_ONLY", "attributes": {"item_name": [{"value": "K"}]}}  # fmt: skip


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        await client.post("/__control", json=body)


def _calls(app: Any) -> list[dict[str, Any]]:
    return list(app.state.fake.calls)


async def test_amazon_throttling() -> None:
    app = build_fake()
    await _control(app, spapi_429=2)
    client = spapi_client(app, rng=FixedRng(0.25))
    response = await client.put("SKU-1", BODY)
    assert response.status == 200 and response.json["status"] == "ACCEPTED"
    assert client.sleeps == [1.25, 2.25]
    assert len(_calls(app)) == 3


async def test_amazon_429_budget_exhausted_rate_limited() -> None:
    from app.adapters.base import RateLimited
    from mkos_schemas.codes import ErrorCode

    app = build_fake()
    await _control(app, spapi_429=10)
    client = spapi_client(app)
    with pytest.raises(RateLimited) as caught:
        await client.put("SKU-1", BODY)
    assert caught.value.report.error_code is ErrorCode.RATE_LIMITED
    assert caught.value.completed == ()
    assert len(_calls(app)) == 4 and len(client.sleeps) == 3
    assert app.state.fake.spapi_items == {}


def test_amazon_backoff_cap_60s() -> None:
    from app.adapters.amazon.client import backoff_delay

    assert backoff_delay(0, FixedRng(0.0)) == 1.0
    assert backoff_delay(5, FixedRng(0.5)) == 32.5
    assert backoff_delay(6, FixedRng(0.5)) == 60.0
    assert backoff_delay(20, FixedRng(0.0)) == 60.0


async def test_amazon_limiter_before_every_try() -> None:
    app = build_fake()
    await _control(app, spapi_429=1)
    client = spapi_client(app)
    await client.get("SKU-1")
    assert client._limiter.calls == ["get", "get"]


async def test_amazon_transport_connect_error_unavailable() -> None:
    from app.adapters.base import MarketplaceUnavailable

    app = build_fake()
    transport = FaultTransport(httpx.ASGITransport(app), before_send=httpx.ConnectError("x"))
    with pytest.raises(MarketplaceUnavailable) as caught:
        await spapi_client(app, transport=transport).put("SKU-1", BODY)
    assert caught.value.report.error_code == "MARKETPLACE_UNAVAILABLE"
    assert _calls(app) == []


async def test_amazon_transport_5xx_after_write_ambiguous() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    await _control(app, spapi_after_write={"SKU-1": 500})
    with pytest.raises(MarketplaceAmbiguous) as caught:
        await spapi_client(app).put("SKU-1", BODY)
    assert caught.value.report.error_code == "MARKETPLACE_UNCONFIRMED"
    assert (SELLER, "SKU-1") in app.state.fake.spapi_items


async def test_amazon_transport_timeout_after_write_ambiguous() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    transport = FaultTransport(httpx.ASGITransport(app), after_write=httpx.ReadTimeout("t"))
    with pytest.raises(MarketplaceAmbiguous):
        await spapi_client(app, transport=transport).patch("SKU-1", {"patches": []})


async def test_amazon_transport_get_failure_unavailable() -> None:
    from app.adapters.base import MarketplaceUnavailable

    app = build_fake()
    await _control(app, spapi_body="html")
    with pytest.raises(MarketplaceUnavailable):
        await spapi_client(app).get("SKU-1")


async def test_amazon_transport_redirect_not_followed() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    await _control(app, spapi_body="redirect")
    with pytest.raises(MarketplaceAmbiguous):
        await spapi_client(app).put("SKU-1", BODY)
    assert len(_calls(app)) == 1  # the redirect target was never asked


async def test_amazon_transport_oversize_body() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    await _control(app, spapi_body="oversize")
    with pytest.raises(MarketplaceAmbiguous) as caught:
        await spapi_client(app).put("SKU-1", BODY)
    assert "oversized" in caught.value.report.errors[0].message


async def test_amazon_transport_non_json() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    await _control(app, spapi_body="html")
    with pytest.raises(MarketplaceAmbiguous):
        await spapi_client(app).put("SKU-1", BODY)


@pytest.mark.parametrize(
    ("sku", "segment"),
    [
        ("a/b", "a%2Fb"),
        ("कुर्ता-1", "%E0%A4%95%E0%A5%81%E0%A4%B0%E0%A5%8D%E0%A4%A4%E0%A4%BE-1"),
        ("50%off", "50%25off"),
        ("a.b", "a.b"),
        ("a?b#c", "a%3Fb%23c"),
    ],
    ids=["slash", "unicode", "percent", "a.b", "query-chars"],
)
async def test_amazon_transport_raw_path_matches_template(sku: str, segment: str) -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.put(sku, BODY)
    await client.get(sku)
    put, get = _calls(app)
    assert put["raw_path"] == f"/listings/2021-08-01/items/{SELLER}/{segment}"
    assert get["raw_path"] == put["raw_path"]
    assert (SELLER, sku) in app.state.fake.spapi_items


@pytest.mark.parametrize("sku", [".", ".."])
async def test_amazon_transport_sku_dot_segment_rejected(sku: str) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError, match="refused"):
        await client.put(sku, BODY)
    with pytest.raises(ValueError, match="refused"):
        await client.patch(sku, BODY)
    with pytest.raises(ValueError, match="refused"):
        await client.get(sku)
    assert _calls(app) == []
    assert client._limiter.calls == []


async def test_amazon_auth_refresh_once_in_client() -> None:
    from app.adapters.base import AuthExpired

    app = build_fake()
    tokens = FakeTokens(app)
    client = spapi_client(app, tokens=tokens)
    await _control(app, spapi_auth={"mode": "expired", "times": 1})
    assert (await client.get("SKU-1")).status == 404
    assert tokens.refreshes == 1
    await _control(app, spapi_auth={"mode": "expired", "times": 1})
    with pytest.raises(AuthExpired):
        await client.get("SKU-1")
    assert tokens.refreshes == 1


async def test_amazon_call_logging(log_lines: Any) -> None:
    app = build_fake()
    capture = log_lines()
    await _control(app, spapi_issues={"SKU-1": [{"code": "90220", "message": "m", "severity": "ERROR", "attributeNames": ["item_name"]}]})  # fmt: skip
    await spapi_client(app).put("SKU-1", BODY)
    lines = capture.lines()
    (line,) = [one for one in lines if one.get("message") == "marketplace.call"]
    keys = ("operation", "method", "path", "status", "attempt", "issue_code", "marketplace")
    assert {k: line[k] for k in keys} == {
        "operation": "put",
        "method": "PUT",
        "path": "/listings/2021-08-01/items/{sellerId}/{sku}",
        "status": 200,
        "attempt": 1,
        "issue_code": "90220",
        "marketplace": "amazon",
    }
    assert isinstance(line["duration_ms"], float) and "rate_limit" in line
    text = capture.text()
    assert "SKU-1" not in text and SELLER not in text and "fake.test" not in text
    assert len(lines) == 1  # httpx says nothing below WARNING


def _call_lines(capture: Any) -> list[dict[str, Any]]:
    return [one for one in capture.lines() if one.get("message") == "marketplace.call"]


async def test_amazon_call_line_names_the_request_every_code_and_every_field(
    log_lines: Any,
) -> None:
    """N09: what Amazon's support and our staff ask for is on the line: Amazon's request number,
    each code and each field name once. No message text, value or SKU."""
    app = build_fake()
    capture = log_lines()
    issues = [
        {"code": "8541", "message": "msg-canary", "severity": "ERROR",
         "attributeNames": ["externally_assigned_product_identifier", "item_name"]},
        {"code": "90220", "message": "msg-canary", "severity": "ERROR",
         "attributeNames": ["item_name"]},
        {"code": "90220", "message": "msg-canary", "severity": "WARNING",
         "attributeNames": ["color"]},
    ]  # fmt: skip
    await _control(app, spapi_issues={"SKU-1": issues})
    await spapi_client(app).put("SKU-1", BODY)
    (line,) = _call_lines(capture)
    assert line["amazon_request_id"] == app.state.fake.spapi_request_ids[-1]
    assert line["issue_codes"] == ["8541", "90220"]
    assert line["issue_fields"] == [
        "externally_assigned_product_identifier",
        "item_name",
        "color",
    ]
    assert line["issue_code"] == "8541"
    # our own request id is another thing and keeps its own name
    assert line.get("request_id") != line["amazon_request_id"]
    text = capture.text()
    assert "msg-canary" not in text and "SKU-1" not in text and SELLER not in text


async def test_amazon_call_line_has_the_request_number_of_each_try(log_lines: Any) -> None:
    app = build_fake()
    capture = log_lines()
    await _control(app, spapi_429=1)
    await spapi_client(app).put("SKU-1", BODY)
    lines = _call_lines(capture)
    assert [one["amazon_request_id"] for one in lines] == app.state.fake.spapi_request_ids
    assert [one["issue_codes"] for one in lines] == [["QuotaExceeded"], []]


@pytest.mark.parametrize("shape", ["oversize", "html"])
async def test_amazon_call_line_keeps_the_request_number_of_an_unreadable_reply(
    log_lines: Any, shape: str
) -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    capture = log_lines()
    await _control(app, spapi_body=shape)
    with pytest.raises(MarketplaceAmbiguous):
        await spapi_client(app).put("SKU-1", BODY)
    (line,) = _call_lines(capture)
    assert line["amazon_request_id"] == app.state.fake.spapi_request_ids[-1]


async def test_amazon_call_line_takes_names_and_codes_only(log_lines: Any) -> None:
    """A reply of another shape never breaks a sent write and puts no value on the line."""
    canary = "Asha Rao, 12 Mill Road"
    reply = {
        "status": "INVALID",
        "issues": [
            {"code": 8541, "attributeNames": ["size", canary, {"value": canary}, 7, "KTEST-1"]},
            {"code": canary, "attributeNames": canary},
            {"code": {"value": canary}, "attributeNames": None},
            {"code": None},
            canary,
        ],
        "errors": [{"code": "InvalidInput", "details": canary}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply, headers={"x-amzn-RequestId": canary})

    capture = log_lines()
    client = spapi_client(build_fake(), transport=httpx.MockTransport(handler))
    assert (await client.put("SKU-1", BODY)).json == reply
    (line,) = _call_lines(capture)
    assert line["issue_codes"] == ["8541", "InvalidInput"]
    assert line["issue_fields"] == ["size"]
    assert line["amazon_request_id"] is None
    assert "Asha" not in capture.text() and "KTEST" not in capture.text()


async def test_amazon_tokens_never_leak(log_lines: Any, sentry_events: Any) -> None:
    from app.adapters.base import PermissionDenied
    from app.core.config import Settings
    from app.core.observability import init_sentry

    init_sentry(Settings(_env_file=None, app_env="local", app_role="shell", sentry_dsn="https://k@o0.ingest.sentry.io/1"))  # fmt: skip
    app = build_fake()
    tokens = FakeTokens(app)
    capture = log_lines()
    await _control(app, spapi_auth={"mode": "denied", "times": 5})
    with pytest.raises(PermissionDenied) as caught:
        await spapi_client(app, tokens=tokens).put("SKU-1", BODY)
    import sentry_sdk

    sentry_sdk.capture_exception(caught.value)
    sentry_sdk.get_client().flush(timeout=2)
    assert tokens.token.startswith(CANARY)
    for text in (
        capture.text(),
        sentry_events.serialized(),
        str(caught.value),
        repr(caught.value),
        caught.value.report.model_dump_json(),
    ):
        assert CANARY not in text


async def test_amazon_used_secrets() -> None:
    """SI4 A16: every token the session sent, a forced refresh's included; none before a call."""
    app = build_fake()
    tokens = FakeTokens(app)
    client = spapi_client(app, tokens=tokens)
    assert client.used_secrets() == []
    first = tokens.token
    await client.get("SKU-1")
    await client.get("SKU-1")
    assert client.used_secrets() == [first]
    await _control(app, spapi_auth={"mode": "expired", "times": 1})
    await client.get("SKU-1")
    assert tokens.refreshes == 1
    assert client.used_secrets() == [first, tokens.token]


# ---- v2-1 Week 1 (T3, T9; AC4; D3): the snapshot read asks for offers too ----


def test_snapshot_included_data_is_the_v1_set_plus_offers_and_stock() -> None:
    """T3: the snapshot read adds `offers` to the V1 set; the V1 constant stays as it is. V2 week 2
    T43 (in place of D3): the single-listing read asks for the stock too, the search does not."""
    from app.adapters.amazon import constants as c
    from app.adapters.amazon.client import GET_INCLUDED

    assert GET_INCLUDED == "summaries,attributes,issues"
    assert c.LISTINGS_INCLUDED_SNAPSHOT == "summaries,attributes,issues,offers"
    assert c.LISTINGS_INCLUDED_SNAPSHOT == GET_INCLUDED + ",offers"
    assert c.LISTING_INCLUDED_SNAPSHOT == GET_INCLUDED + ",offers,fulfillmentAvailability"


V1_GET_RAW = (
    "/listings/2021-08-01/items/A1FAKESELLER/SKU-1"
    "?marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cattributes%2Cissues"
)


def _raw(call: dict[str, Any]) -> str:
    return f"{call['raw_path']}?{call['query']}"


async def test_get_default_raw_path_is_byte_identical_to_v1() -> None:
    """T9 test 1 (proof 1): the plain GET's request is today's, byte for byte."""
    app = build_fake()
    client = spapi_client(app)
    await client.get("SKU-1")
    await client.get("SKU-1", offers=False)
    assert [(c["method"], _raw(c)) for c in _calls(app)] == [("GET", V1_GET_RAW)] * 2


async def test_get_with_offers_adds_offers_and_stock_to_included_data() -> None:
    app = build_fake()
    await spapi_client(app).get("SKU-1", offers=True)
    (call,) = _calls(app)
    assert _raw(call) == V1_GET_RAW + "%2Coffers%2CfulfillmentAvailability"


async def test_get_with_and_without_offers_count_on_the_get_op() -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.get("SKU-1")
    await client.get("SKU-1", offers=True)
    assert client._limiter.calls == ["get", "get"]


# ---- v2-1 T4 (AC2, AC5): the per-route body cap and `ReplyTooLarge` ----

MIB = 1024 * 1024


def _sized(size: int) -> httpx.MockTransport:
    body = b'{"pad": "' + b"x" * (size - 11) + b'"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    return httpx.MockTransport(handler)


async def test_route_cap_reads_a_reply_the_default_cap_refuses() -> None:
    from app.adapters.amazon.client import ReplyTooLarge
    from app.adapters.base import MarketplaceUnavailable

    app = build_fake()
    client = spapi_client(app, transport=_sized(2 * MIB))
    wide = client._read_route("catalog_search", "/catalog/2022-04-01/items", {}, max_body=4 * MIB)
    got = await client._call(wide, None)
    assert got.status == 200 and len(got.raw) == 2 * MIB
    plain = client._read_route("catalog_search", "/catalog/2022-04-01/items", {})
    with pytest.raises(ReplyTooLarge) as caught:  # guard-must-fail: the default is 1 MiB
        await client._call(plain, None)
    assert isinstance(caught.value, MarketplaceUnavailable)
    report = caught.value.report
    assert report.error_code == "MARKETPLACE_UNAVAILABLE"
    assert report.errors[0].message == "Amazon answered with an oversized reply."
    await client.aclose()


async def test_get_oversize_is_reply_too_large_and_write_stays_ambiguous() -> None:
    from app.adapters.amazon.client import ReplyTooLarge
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    app.state.fake.spapi_items[(SELLER, "SKU-1")] = {
        "productType": "KURTA",
        "attributes": {},
        "issues": [],
    }
    await _control(app, spapi_body="oversize")
    with pytest.raises(ReplyTooLarge):
        await spapi_client(app).get("SKU-1")
    await _control(app, spapi_body="oversize")
    with pytest.raises(MarketplaceAmbiguous) as caught:
        await spapi_client(app).put("SKU-1", BODY)
    assert not isinstance(caught.value, ReplyTooLarge)


async def test_preview_oversize_is_unavailable_not_ambiguous() -> None:
    from app.adapters.amazon.client import ReplyTooLarge

    app = build_fake()
    await _control(app, spapi_body="oversize")
    with pytest.raises(ReplyTooLarge):
        await spapi_client(app).put_preview("SKU-1", BODY)


# ---- v2-1 T4 (POST half): the single POST-read route builder ----


def test_post_read_route_builds_create_report() -> None:
    from app.adapters.amazon.client import is_allowed_read

    client = spapi_client(build_fake())
    route = client._post_read_route("report_create", {}, {})
    assert (route.operation, route.method, route.path_template) == (
        "report_create",
        "POST",
        "/reports/2021-06-30/reports",
    )
    assert route.raw_path == b"/reports/2021-06-30/reports" and route.write is False
    assert route.url == "http://fake.test/reports/2021-06-30/reports"
    assert is_allowed_read(route)


@pytest.mark.parametrize("operation", ["put", "patch", "put_preview", "report_get", "nope"])
def test_post_read_route_refuses_other_ops(operation: str) -> None:
    client = spapi_client(build_fake())
    with pytest.raises(ValueError, match="not a POST read"):
        client._post_read_route(operation, {}, {})


def test_post_read_route_refuses_extra_parameters() -> None:
    client = spapi_client(build_fake())
    with pytest.raises(ValueError):
        client._post_read_route("report_create", {"reportId": "1"}, {})


@pytest.mark.parametrize("value", ["a/b", "..", ".", "%2F", "", " ", "é", "a\x00", "a b"])
def test_post_read_route_refuses_bad_template_values(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from app.adapters.amazon import constants as c

    templated = ("report_create", "POST", "/reports/2021-06-30/reports/{reportId}/x")
    monkeypatch.setattr(c, "POST_READ_ROUTES", frozenset({templated}))
    client = spapi_client(build_fake())
    with pytest.raises(ValueError):
        client._post_read_route("report_create", {"reportId": value}, {})
    with pytest.raises(ValueError):
        client._post_read_route("report_create", {}, {})  # a missing name
    good = client._post_read_route("report_create", {"reportId": "A1.b-2_c"}, {})
    assert good.raw_path == b"/reports/2021-06-30/reports/A1.b-2_c/x"


async def test_post_read_timeout_is_unavailable_not_ambiguous() -> None:
    from app.adapters.base import MarketplaceAmbiguous, MarketplaceUnavailable

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = spapi_client(build_fake(), transport=httpx.MockTransport(handler))
    with pytest.raises(MarketplaceUnavailable) as caught:
        await client.create_report("GET_MERCHANT_LISTINGS_ALL_DATA")
    assert not isinstance(caught.value, MarketplaceAmbiguous)
