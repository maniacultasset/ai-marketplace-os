"""The publish kill switch at the SP-API client (`AMAZON_PUBLISH_ENABLED=false`): every write call
(PUT, PATCH and the VALIDATION_PREVIEW dry run) is refused before the limiter, the token or the
network, so the fake marketplace sees zero requests; every read still goes out. v2-1 T5: the
only POST that passes is the exact createReport triple of `POST_READ_ROUTES`, its body pinned to
the merchant listings report whether the switch is on or off."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.base import MarketplaceDisabled, PublishingPaused
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from tests.adapters.amazon_support import amazon_adapter, spapi_client
from tests.support.fake_marketplace import build_fake

from .test_amazon_adapter import _five

EAN = "8901234567890"
BODY = {"productType": "KURTA", "requirements": "LISTING", "attributes": {}}
PATCH = {"productType": "KURTA", "patches": []}


@pytest.fixture
def paused(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_PUBLISH_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _writes(app: Any) -> list[dict[str, Any]]:
    """Every call that is not a GET and not the allow-listed POST read (createReport)."""
    return [
        c
        for c in app.state.fake.calls
        if c["method"] != "GET"
        and (c["method"], c["path"]) != ("POST", "/reports/2021-06-30/reports")
    ]


def test_switch_is_on_in_code(clean_env: Any) -> None:
    from app.core.config import Settings

    plain = Settings(_env_file=None, app_env="local", jwt_secret="x" * 32)
    assert plain.amazon_publish_enabled is True


@pytest.mark.parametrize(
    ("call", "args"),
    [("put", ("SKU-1", BODY)), ("patch", ("SKU-1", PATCH)), ("put_preview", ("SKU-1", BODY))],
)
async def test_every_write_is_refused_before_anything(
    paused: None, call: str, args: tuple[Any, ...]
) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(PublishingPaused) as raised:
        await getattr(client, call)(*args)
    assert isinstance(raised.value, MarketplaceDisabled)
    report = raised.value.report
    assert report.error_code is ErrorCode.NOT_IMPLEMENTED and report.retryable is False
    assert "paused" in report.errors[0].message
    assert app.state.fake.calls == []  # nothing reached the marketplace
    assert client._limiter.calls == []  # nor the limiter
    assert client.used_secrets() == []  # nor the token
    await client.aclose()


async def test_reads_still_go_out(paused: None) -> None:
    app = build_fake()
    client = spapi_client(app)
    got = await client.get("SKU-1")
    assert got.status == 404
    found = await client.search_catalog([EAN], "EAN")
    assert found.status == 200
    restricted = await client.get_restrictions("B0ABCDEF12")
    assert restricted.status == 200
    assert [c["method"] for c in app.state.fake.calls] == ["GET", "GET", "GET"]
    await client.aclose()


async def test_adapter_create_update_and_preview_send_nothing(paused: None) -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    with pytest.raises(PublishingPaused):
        await adapter.create_listing(sent)
    with pytest.raises(PublishingPaused):
        await adapter.publish_listing(sent)
    with pytest.raises(PublishingPaused):
        await adapter.update_listing(sent, fields=["content.title"])
    with pytest.raises(PublishingPaused):
        await adapter.preview_remote(sent)
    assert _writes(app) == []
    assert app.state.fake.submissions == 0
    await adapter.aclose()


async def test_switch_on_writes_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_PUBLISH_ENABLED", "true")
    get_settings.cache_clear()
    app = build_fake()
    client = spapi_client(app)
    got = await client.put("SKU-1", BODY)
    assert got.status == 200
    assert [c["method"] for c in app.state.fake.calls] == ["PUT"]
    await client.aclose()
    get_settings.cache_clear()


# ---- v2-1 T5 (AC2; VD 33(c)): the POST allow-list holds createReport only ----

REPORT_BODY = {"reportType": "GET_MERCHANT_LISTINGS_ALL_DATA", "marketplaceIds": ["A21TJRUUN4KGV"]}
ALLOWED = ("report_create", "POST", "/reports/2021-06-30/reports")

# every op in OPERATIONS -> (the client method that sends it, read or write). A new op with no
# row fails `test_every_operation_is_classified`, so its author must classify it here.
OP_TABLE = {
    "put": ("put", "write"),
    "patch": ("patch", "write"),
    "get": ("get", "read"),
    "put_preview": ("put_preview", "write"),
    "catalog_search": ("search_catalog", "read"),
    "restrictions_get": ("get_restrictions", "read"),
    "listings_search": ("search_listings", "read"),
    "report_create": ("create_report", "read"),
    "report_get": ("get_report", "read"),
    "report_document_get": ("get_report_document", "read"),
    "catalog_keyword_search": ("search_catalog_keywords", "read"),
}


def _templates() -> list[str]:
    from app.adapters.amazon import client as cl
    from app.adapters.amazon import constants as c

    return [
        cl.PATH_TEMPLATE,
        cl.PTD_PATH_TEMPLATE,
        c.CATALOG_PATH,
        c.RESTRICTIONS_PATH,
        c.PARTICIPATIONS_PATH,
        c.REPORTS_PATH,
        cl.REPORT_PATH_TEMPLATE,
        cl.DOCUMENT_PATH_TEMPLATE,
        c.LISTINGS_SEARCH_PATH,
    ]


def _concrete(template: str) -> str:
    import re

    return re.sub(r"\{[A-Za-z]+\}", "X1", template)


def _route(op: str, method: str, template: str, *, write: bool, raw: str | None = None) -> Any:
    from app.adapters.amazon.client import ITEM_DENIED, _Route

    path = raw if raw is not None else _concrete(template)
    return _Route(
        op, method, template, f"http://fake.test{path}", path.encode(), write, ITEM_DENIED
    )


def test_allow_list_is_exactly_create_report() -> None:
    from app.adapters.amazon import constants as c

    assert frozenset({ALLOWED}) == c.POST_READ_ROUTES
    assert {op for op, _, _ in c.POST_READ_ROUTES} <= set(c.OPERATIONS)
    assert frozenset({"GET_MERCHANT_LISTINGS_ALL_DATA"}) == c.ALLOWED_REPORT_TYPES


def test_every_operation_is_classified() -> None:
    from app.adapters.amazon import constants as c
    from app.adapters.amazon.client import SpApiClient

    assert set(OP_TABLE) == set(c.OPERATIONS)
    for op, (method, _) in OP_TABLE.items():
        assert callable(getattr(SpApiClient, method, None)), op
    posts = {op for op, _, _ in c.POST_READ_ROUTES}
    assert posts <= {op for op, (_, kind) in OP_TABLE.items() if kind == "read"}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("write", [True, False])
async def test_every_non_get_route_refused_but_the_one_triple(
    paused: None, method: str, write: bool
) -> None:
    """Derived from OPERATIONS x every known path template: a hand-built non-GET route is refused
    before the limiter, the token or the network unless it is the exact allow-listed triple."""
    from app.adapters.amazon import constants as c

    app = build_fake()
    client = spapi_client(app)
    passed = []
    for op in c.OPERATIONS:
        for template in _templates():
            route = _route(op, method, template, write=write)
            body = REPORT_BODY if op == "report_create" else {}
            try:
                client._refuse_paused_write(route, body)
            except PublishingPaused:
                continue
            passed.append((op, method, template))
    expected = [ALLOWED] if (method, write) == ("POST", False) else []
    assert passed == expected
    for op in c.OPERATIONS:  # and through `_call`: nothing reaches anything
        if (op, method) == ("report_create", "POST") and not write:
            continue
        with pytest.raises(PublishingPaused):
            await client._call(_route(op, method, c.REPORTS_PATH, write=write), REPORT_BODY)
    assert app.state.fake.calls == [] and client._limiter.calls == []
    assert client.used_secrets() == []
    await client.aclose()


async def test_create_report_goes_out_while_paused(paused: None) -> None:
    app = build_fake()
    client = spapi_client(app)
    report_id = await client.create_report("GET_MERCHANT_LISTINGS_ALL_DATA")
    assert report_id.isdigit()
    posts = [c for c in app.state.fake.calls if c["method"] == "POST"]
    assert len(posts) == 1 and posts[0]["path"] == "/reports/2021-06-30/reports"
    assert client._limiter.calls == ["report_create"]
    await client.aclose()


@pytest.mark.parametrize(
    ("method", "template", "raw"),
    [
        ("PUT", "/reports/2021-06-30/reports", None),
        ("POST", "/reports/2021-06-30/reports/x", None),
        ("POST", "/reports/2021-06-30/reports", "/reports/2021-06-30/reports/../../x"),
        ("POST", "/reports/2021-06-30/reports", "/listings/2021-08-01/items/S/K"),
        ("POST", "/reports/2021-06-30/reports", "/reports/2021-06-30/reports?mode=x"),
    ],
)
async def test_report_create_off_the_triple_refused(
    paused: None, method: str, template: str, raw: str | None
) -> None:
    """Guard-must-fail: drop the raw-path re-derivation and the 3rd and 4th cases pass."""
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(PublishingPaused):
        await client._call(
            _route("report_create", method, template, write=False, raw=raw), REPORT_BODY
        )
    assert app.state.fake.calls == [] and client._limiter.calls == []


@pytest.mark.parametrize("switch", ["false", "true"])
@pytest.mark.parametrize(
    "body",
    [
        {**REPORT_BODY, "reportType": "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"},
        {**REPORT_BODY, "reportType": "get_merchant_listings_all_data"},
        {**REPORT_BODY, "reportOptions": {"custom": "true"}},
        {**REPORT_BODY, "marketplaceIds": ["A21TJRUUN4KGV", "A1F83G8C2ARO7P"]},
        {**REPORT_BODY, "marketplaceIds": ["A1F83G8C2ARO7P"]},
        {"reportType": "GET_MERCHANT_LISTINGS_ALL_DATA"},
        None,
    ],
)
async def test_report_body_pinned_switch_on_or_off(
    monkeypatch: pytest.MonkeyPatch, switch: str, body: Any
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_PUBLISH_ENABLED", switch)
    get_settings.cache_clear()
    app = build_fake()
    client = spapi_client(app)
    route = client._post_read_route("report_create", {}, {})
    with pytest.raises(ValueError, match="refused report request"):
        await client._call(route, body)
    with pytest.raises(ValueError, match="refused report type"):
        await client.create_report("GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL")
    assert app.state.fake.calls == [] and client._limiter.calls == []
    get_settings.cache_clear()


async def test_body_pin_is_a_no_op_for_other_ops(paused: None) -> None:
    """The pin touches only report_create: a read with any body shape is untouched by it."""
    app = build_fake()
    client = spapi_client(app)
    client._refuse_paused_write(
        client._read_route("report_get", "/reports/2021-06-30/reports/1", {}), {"x": 1}
    )
    with pytest.raises(PublishingPaused):  # and a write is refused by the switch, not the pin
        client._refuse_paused_write(_route("put", "PUT", "/x", write=True), None)


async def test_new_reads_still_go_out(paused: None) -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.search_listings(["SKU-1"])
    report_id = await client.create_report("GET_MERCHANT_LISTINGS_ALL_DATA")
    await client.get_report(report_id)
    await client.search_catalog_keywords(["kurta"])
    assert [c["method"] for c in app.state.fake.calls] == ["GET", "POST", "GET", "GET"]
    await client.aclose()


async def test_refusal_log_carries_no_body_sku_or_url(paused: None) -> None:
    from structlog.testing import capture_logs

    client = spapi_client(build_fake())
    with capture_logs() as logs, pytest.raises(PublishingPaused):
        await client.put("SECRET-SKU-77", {**BODY, "attributes": {"item_name": "CANARY-BODY"}})
    (line,) = logs
    assert line["event"] == "marketplace.write_refused"
    assert set(line) == {
        "event",
        "log_level",
        "marketplace",
        "operation",
        "method",
        "path",
        "reason",
    }
    text = repr(line)
    assert "SECRET-SKU-77" not in text and "CANARY-BODY" not in text and "fake.test" not in text


_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


@settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    op=st.one_of(st.sampled_from(sorted(OP_TABLE)), st.text(min_size=1, max_size=12)),
    method=st.sampled_from(_METHODS),
    template=st.one_of(
        st.sampled_from([*_templates(), "/reports/2021-06-30/reports"]),
        st.text(alphabet="/abc{}.%?", min_size=1, max_size=20).map(lambda t: "/" + t),
    ),
    raw=st.one_of(
        st.none(),
        st.text(alphabet="/abc.%?=X1", min_size=0, max_size=30).map(lambda t: "/" + t),
    ),
    write=st.booleans(),
)
def test_property_only_get_or_the_exact_triple_passes(
    paused: None, op: str, method: str, template: str, raw: str | None, write: bool
) -> None:
    from app.adapters.amazon.client import is_allowed_read

    route = _route(op, method, template, write=write, raw=raw)
    path = raw if raw is not None else _concrete(template)
    exact = (op, method, template) == ALLOWED and not write and path == ALLOWED[2]
    assert is_allowed_read(route) is (method == "GET" or exact)
