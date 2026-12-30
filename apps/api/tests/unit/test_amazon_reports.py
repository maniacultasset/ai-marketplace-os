"""v2-1 T6 and T7 (AC3; D12, D14; PLAN B8): the Reports API calls of the SP-API client and the
report document download, over the in-process fake (no network). Ids are refused before the
limiter or the token; the pre-signed URL never reaches a repr, a log record or an exception."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest
from app.adapters.amazon.client import ReportDocument, ReportStatus
from app.adapters.base import MarketplaceUnavailable
from structlog.testing import capture_logs
from tests.adapters.amazon_support import spapi_client
from tests.support.fake_marketplace import REPORT_SIGNATURE, build_fake, issue_token

MERCHANT = {"reportType": "GET_MERCHANT_LISTINGS_ALL_DATA", "marketplaceIds": ["A21TJRUUN4KGV"]}


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


async def _report(app: Any) -> str:
    """A report created straight on the fake (the client's create is the kill-switch PR's)."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        reply = await client.post(
            "/reports/2021-06-30/reports",
            json=MERCHANT,
            headers={"x-amz-access-token": issue_token(app)},
        )
    report_id: str = reply.json()["reportId"]
    return report_id


# ---- T6 (GET half): getReport and getReportDocument ----


async def test_report_states_walk() -> None:
    app = build_fake()
    await _control(app, spapi_report={"states": ["IN_QUEUE", "IN_PROGRESS", "DONE"]})
    report_id = await _report(app)
    client = spapi_client(app)
    seen = [await client.get_report(report_id) for _ in range(3)]
    assert [s.processing_status for s in seen] == ["IN_QUEUE", "IN_PROGRESS", "DONE"]
    assert seen[0].document_id is None
    assert seen[2] == ReportStatus("DONE", f"amzn1.spdoc.1.4.eu.{report_id}")
    await client.aclose()


@pytest.mark.parametrize("final", ["FATAL", "CANCELLED"])
async def test_failed_states_are_returned(final: str) -> None:
    app = build_fake()
    await _control(app, spapi_report={"states": [final]})
    report_id = await _report(app)
    client = spapi_client(app)
    assert (await client.get_report(report_id)).processing_status == final
    await client.aclose()


@pytest.mark.parametrize("bad", ["../1", "1 2", "1" * 129, "", "\uff11\uff12", "12/3", None])
async def test_bad_report_id_refused_before_anything(bad: Any) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.get_report(bad)
    assert client._limiter.calls == [] and client.used_secrets() == []
    assert app.state.fake.calls == []


@pytest.mark.parametrize("bad", ["../x", "a/b", "a b", "x" * 129, "", "doc%2F"])
async def test_bad_document_id_refused_before_anything(bad: str) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.get_report_document(bad)
    assert client._limiter.calls == [] and app.state.fake.calls == []


def _answering(body: dict[str, Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


async def test_unknown_compression_refused() -> None:
    app = build_fake()
    url = "https://x.s3.amazonaws.com/doc?X-Amz-Signature=abc"
    reply = {"reportDocumentId": "d1", "url": url, "compressionAlgorithm": "ZIP"}
    client = spapi_client(app, transport=_answering(reply))
    with pytest.raises(MarketplaceUnavailable):
        await client.get_report_document("d1")


async def test_unknown_state_and_bad_document_id_in_reply_refused() -> None:
    app = build_fake()
    client = spapi_client(app, transport=_answering({"processingStatus": "WAITING"}))
    with pytest.raises(MarketplaceUnavailable):
        await client.get_report("1")
    bad_doc = {"processingStatus": "DONE", "reportDocumentId": "../etc"}
    client = spapi_client(app, transport=_answering(bad_doc))
    with pytest.raises(MarketplaceUnavailable):
        await client.get_report("1")


async def test_unknown_report_is_unavailable() -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(MarketplaceUnavailable):
        await client.get_report("999")


async def test_document_url_never_in_repr_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    app = build_fake()
    await _control(app, spapi_catalog_listings={"rows": [{"sku": "SKU-1"}], "gzip": True})
    report_id = await _report(app)
    client = spapi_client(app)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logs:
        status = await client.get_report(report_id)
        assert status.document_id is not None
        document = await client.get_report_document(status.document_id)
    assert [line["operation"] for line in logs] == ["report_get", "report_document_get"]
    assert {line["path"] for line in logs} == {
        "/reports/2021-06-30/reports/{reportId}",
        "/reports/2021-06-30/documents/{reportDocumentId}",
    }
    assert REPORT_SIGNATURE not in repr(logs)
    assert isinstance(document, ReportDocument) and document.compression == "GZIP"
    url = document.url.get_secret_value()
    assert REPORT_SIGNATURE in url
    assert REPORT_SIGNATURE not in repr(document) and "__report_docs" not in repr(document)
    for record in caplog.records:
        text = record.getMessage() + repr(getattr(record, "__dict__", {}))
        assert REPORT_SIGNATURE not in text and "__report_docs" not in text
    await client.aclose()


async def test_report_ops_count_once_per_call() -> None:
    app = build_fake()
    report_id = await _report(app)
    client = spapi_client(app)
    status = await client.get_report(report_id)
    assert status.document_id is not None
    await client.get_report_document(status.document_id)
    assert client._limiter.calls == ["report_get", "report_document_get"]
    paths = [call["path"] for call in app.state.fake.calls[1:]]
    assert paths == [
        f"/reports/2021-06-30/reports/{report_id}",
        f"/reports/2021-06-30/documents/{status.document_id}",
    ]
    await client.aclose()


# ---- T7: the report document download ----

DOC_BASE = "https://reports.fake.amazonaws.com"
PROD_ENDPOINT = "https://sellingpartnerapi-eu.amazon.com"
ROWS = [{"sku": "SKU-1", "asin": "B0AAAAAAA1", "price": "499.00"}, {"sku": "SKU-2"}]


async def public(host: str) -> list[str]:
    return ["52.95.1.1"]


class Recording(httpx.AsyncBaseTransport):
    """The fake, recording each request's URL and header names (no network)."""

    def __init__(self, app: Any) -> None:
        self.inner = httpx.ASGITransport(app)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


class _Body(httpx.AsyncByteStream):
    """A streamed body, as a real transport gives (a `content=` reply is pre-read by httpx)."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self) -> Any:
        yield self.body


def _serving(body: bytes) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Body(body))

    return httpx.MockTransport(handler)


def _http(transport: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False)


async def _doc(app: Any, **listings: Any) -> ReportDocument:
    await _control(app, spapi_catalog_listings={"rows": ROWS, **listings})
    client = spapi_client(app)
    status = await client.get_report(await _report(app))
    assert status.document_id is not None
    document: ReportDocument = await client.get_report_document(status.document_id)
    await client.aclose()
    return document


async def _download(app: Any, document: ReportDocument, **over: Any) -> tuple[bytes, Recording]:
    from app.adapters.amazon.reports import download_report

    transport = Recording(app)
    async with _http(transport) as http:
        report = await download_report(
            document,
            http=http,
            app_env=over.pop("app_env", "production"),
            spapi_endpoint=over.pop("spapi_endpoint", PROD_ENDPOINT),
            resolver=over.pop("resolver", public),
            **over,
        )
    return report.data, transport


def _fake(**config: Any) -> Any:
    from tests.support.fake_marketplace import FakeConfig

    return build_fake(FakeConfig(report_doc_base=DOC_BASE, **config))


async def test_plain_and_gzip_documents_decode_the_same() -> None:
    plain_app, gzip_app = _fake(), _fake()
    plain, sent = await _download(plain_app, await _doc(plain_app))
    zipped, _ = await _download(gzip_app, await _doc(gzip_app, gzip=True))
    assert plain == zipped and plain.startswith(b"\xef\xbb\xbfitem-name\t")
    (request,) = sent.requests
    assert request.url.host == "52.95.1.1"  # connected to the checked address
    assert request.headers["host"] == "reports.fake.amazonaws.com"
    assert request.extensions["sni_hostname"] == "reports.fake.amazonaws.com"
    assert request.headers["accept-encoding"] == "identity"


async def test_a_document_on_amazons_file_network_is_read() -> None:
    """Amazon's own sample answer names a `cloudfront.net` link. It is fetched under the same
    checks: the vetted address, the host's own name in TLS and no token."""
    from tests.support.fake_marketplace import FakeConfig

    host = "d0fake.cloudfront.net"
    app = build_fake(FakeConfig(report_doc_base=f"https://{host}"))
    body, sent = await _download(app, await _doc(app))
    assert body.startswith(b"\xef\xbb\xbfitem-name\t")
    (request,) = sent.requests
    assert request.url.host == "52.95.1.1"
    assert request.headers["host"] == request.extensions["sni_hostname"] == host
    assert all(not k.lower().startswith("x-amz") for k in request.headers)


async def test_document_over_the_sp_api_cap_downloads_whole() -> None:
    app = _fake()
    body, _ = await _download(app, await _doc(app, pad_to=3 * 1024 * 1024))
    assert len(body) >= 3 * 1024 * 1024


async def test_no_access_token_is_sent() -> None:
    app = _fake()
    _, sent = await _download(app, await _doc(app))
    (request,) = sent.requests
    assert "x-amz-access-token" not in request.headers
    assert all(not k.lower().startswith("x-amz") for k in request.headers)


async def test_fake_refuses_a_token_on_the_document_link() -> None:
    """Guard-must-fail of the test above: the same link with the SP-API token header is 400."""
    app = _fake()
    document = await _doc(app)
    path = document.url.get_secret_value().split("amazonaws.com", 1)[1]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        reply = await client.get(path, headers={"x-amz-access-token": issue_token(app)})
    assert reply.status_code == 400


async def test_redirect_refused_and_never_followed() -> None:
    app = _fake()
    document = await _doc(app)
    await _control(app, spapi_report_body="redirect")
    with pytest.raises(MarketplaceUnavailable) as caught:
        await _download(app, document)
    assert "refused" in caught.value.report.errors[0].message
    downloads = [c for c in app.state.fake.calls if c["path"].startswith("/__report_docs/")]
    assert len(downloads) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://reports.fake.amazonaws.com/__report_docs/x",
        "https://reports.example.com/__report_docs/x",
        "https://evil.amazonaws.com.attacker.io/__report_docs/x",
        "https://52.95.1.1/__report_docs/x",
        "https://[2001:db8::1]/__report_docs/x",
        "https://user@reports.fake.amazonaws.com/__report_docs/x",
        "https://reports.fake.amazonaws.com:8443/__report_docs/x",
        "https://amazonaws.com/__report_docs/x",
        "https://reports.fake.amazonaws.com./__report_docs/x",
        "http://d0fake.cloudfront.net/__report_docs/x",
        "https://cloudfront.net/__report_docs/x",
        "https://d0fake.cloudfront.net.attacker.io/__report_docs/x",
        "https://d0fakecloudfront.net/__report_docs/x",
        "https://user@d0fake.cloudfront.net/__report_docs/x",
        "https://d0fake.cloudfront.net:8443/__report_docs/x",
    ],
)
async def test_off_policy_links_refused_before_any_send(url: str) -> None:
    from pydantic import SecretStr

    app = _fake()
    with pytest.raises(MarketplaceUnavailable):
        await _download(app, ReportDocument(url=SecretStr(url), compression=None))
    assert app.state.fake.calls == []


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1"])
async def test_private_resolved_address_refused(address: str) -> None:
    app = _fake()
    document = await _doc(app)
    before = len(app.state.fake.calls)

    async def private(host: str) -> list[str]:
        return ["52.95.1.1", address]

    with pytest.raises(MarketplaceUnavailable) as caught:
        await _download(app, document, resolver=private)
    assert "public address" in caught.value.report.errors[0].message
    assert len(app.state.fake.calls) == before


async def test_wire_cap() -> None:
    app = _fake()
    document = await _doc(app)
    whole, _ = await _download(app, document)
    with pytest.raises(MarketplaceUnavailable) as caught:
        await _download(app, document, max_wire=len(whole) - 1)
    assert "too large" in caught.value.report.errors[0].message
    again, _ = await _download(app, document, max_wire=len(whole))
    assert again == whole


async def test_decoded_cap_stops_a_gzip_bomb() -> None:
    import gzip

    from pydantic import SecretStr

    cap = 100_000
    bomb = gzip.compress(b"\0" * (cap + 1), compresslevel=9)
    assert len(bomb) < 1024
    from app.adapters.amazon.reports import download_report

    document = ReportDocument(url=SecretStr(f"{DOC_BASE}/__report_docs/b"), compression="GZIP")
    async with _http(_serving(bomb)) as http:
        with pytest.raises(MarketplaceUnavailable) as caught:
            await download_report(
                document,
                http=http,
                app_env="production",
                spapi_endpoint=PROD_ENDPOINT,
                resolver=public,
                max_decoded=cap,
            )
        assert "too large" in caught.value.report.errors[0].message
        exact = await download_report(
            document,
            http=http,
            app_env="production",
            spapi_endpoint=PROD_ENDPOINT,
            resolver=public,
            max_decoded=cap + 1,
        )
    assert len(exact.data) == cap + 1


async def test_fake_gzip_bomb_refused_at_the_default_cap() -> None:
    app = _fake()
    document = await _doc(app, gzip=True)
    await _control(app, spapi_report_body="gzip_bomb")
    with pytest.raises(MarketplaceUnavailable) as caught:
        await _download(app, document)
    assert "too large" in caught.value.report.errors[0].message


async def test_corrupt_and_truncated_gzip_refused() -> None:
    import gzip

    from pydantic import SecretStr

    app = _fake()
    document = await _doc(app, gzip=True)
    await _control(app, spapi_report_body="corrupt_gzip")
    with pytest.raises(MarketplaceUnavailable):
        await _download(app, document)
    whole = gzip.compress(b"seller-sku\r\nA\r\n" * 100)
    from app.adapters.amazon.reports import download_report

    for body in (whole[:-6], b"not gzip at all", b""):
        doc = ReportDocument(url=SecretStr(f"{DOC_BASE}/__report_docs/t"), compression="GZIP")
        async with _http(_serving(body)) as http:
            with pytest.raises(MarketplaceUnavailable):
                await download_report(
                    doc,
                    http=http,
                    app_env="production",
                    spapi_endpoint=PROD_ENDPOINT,
                    resolver=public,
                )


async def test_multi_member_gzip_reads_whole() -> None:
    import gzip

    from app.adapters.amazon.reports import download_report
    from pydantic import SecretStr

    body = gzip.compress(b"first\r\n") + gzip.compress(b"second\r\n")
    doc = ReportDocument(url=SecretStr(f"{DOC_BASE}/__report_docs/m"), compression="GZIP")
    async with _http(_serving(body)) as http:
        got = await download_report(
            doc, http=http, app_env="production", spapi_endpoint=PROD_ENDPOINT, resolver=public
        )
    assert got.data == b"first\r\nsecond\r\n"


async def test_transport_content_encoding_refused() -> None:
    app = _fake()
    document = await _doc(app)
    await _control(app, spapi_report_body="content_encoding")
    with pytest.raises(MarketplaceUnavailable) as caught:
        await _download(app, document)
    assert "transport encoding" in caught.value.report.errors[0].message


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


@pytest.mark.parametrize("fault", ["redirect", "content_encoding", "corrupt_gzip", "timeout"])
async def test_url_never_in_logs_or_exception_chain(fault: str) -> None:
    from app.adapters.amazon.reports import download_report

    app = _fake()
    document = await _doc(app, gzip=True)
    secret = document.url.get_secret_value()
    if fault != "timeout":
        await _control(app, spapi_report_body=fault)

    class Timeout(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout(f"timed out reading {request.url}", request=request)

    transport: httpx.AsyncBaseTransport = Timeout() if fault == "timeout" else Recording(app)
    with capture_logs() as logs, pytest.raises(MarketplaceUnavailable) as caught:
        async with _http(transport) as http:
            await download_report(
                document,
                http=http,
                app_env="production",
                spapi_endpoint=PROD_ENDPOINT,
                resolver=public,
            )
    chain = _chain(caught.value)
    assert chain == [caught.value]  # no __cause__ and no __context__ at all
    for text in (str(caught.value), repr(caught.value.report), repr(logs)):
        assert REPORT_SIGNATURE not in text and "__report_docs" not in text
        assert "reports.fake.amazonaws.com" not in text and secret not in text
    (line,) = logs
    assert line["path"] == "<report document>"


def test_http_client_loggers_say_nothing_below_warning() -> None:
    from app.core.config import get_settings
    from app.core.logging import configure_logging

    configure_logging(get_settings())
    for name in ("httpx", "httpcore"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO)


# ---- the coding of the file, and what the log line says about it ----

ACCENT = "Caf\u00e9 kurta \u2013 blue"
ACCENT_ROW = {"sku": "SKU-1", "asin": "B0AAAAAAA1", "price": "499.0000", "item_name": ACCENT}


async def _read(app: Any, **listings: Any) -> tuple[Any, list[Any]]:
    """The scripted report through the download and the parser, with the log lines."""
    from app.adapters.amazon.reports import download_report, parse_merchant_listings

    document = await _doc(app, **{"rows": [ACCENT_ROW], **listings})
    with capture_logs() as logs:
        async with _http(Recording(app)) as http:
            report = await download_report(
                document,
                http=http,
                app_env="production",
                spapi_endpoint=PROD_ENDPOINT,
                resolver=public,
            )
        parsed = parse_merchant_listings(report.data, report.coding)
    return parsed, logs


@pytest.mark.parametrize("gzip", [False, True])
@pytest.mark.parametrize(
    ("coding", "content_type", "named", "read_as"),
    [
        ("utf-8-sig", "", "none", "utf-8"),
        ("utf-8", "text/plain;charset=UTF-8", "utf-8", "utf-8"),
        ("utf-8-sig", "text/plain;charset=Cp1252", "cp1252", "utf-8"),  # the header is wrong
        ("cp1252", "text/plain;charset=Cp1252", "cp1252", "cp1252"),
        ("cp1252", "text/plain; charset=windows-1252", "cp1252", "cp1252"),
        ("cp1252", "text/plain; charset=ISO-8859-1", "iso8859-1", "cp1252"),
        ("cp1252", "text/plain;charset=UTF-8", "utf-8", "cp1252"),  # the header is wrong
        ("cp1252", "", "none", "cp1252"),
        ("cp1252", "text/plain; charset=no-such-coding", "other", "cp1252"),
        ("iso8859-15", "text/plain; charset=ISO-8859-15", "iso8859-15", "iso8859-15"),
    ],
)
async def test_the_report_is_read_in_every_coding_it_may_come_in(
    coding: str, content_type: str, named: str, read_as: str, gzip: bool
) -> None:
    title = ACCENT if coding != "iso8859-15" else "Caf\u00e9 kurta \u20ac"
    row = {**ACCENT_ROW, "item_name": title}
    parsed, logs = await _read(
        _fake(), rows=[row], coding=coding, content_type=content_type, gzip=gzip
    )
    ((sku, name, price),) = [(r.seller_sku, r.item_name, str(r.price)) for r in parsed.rows]
    assert (sku, name, price, parsed.malformed) == ("SKU-1", title, "499.00", 0)
    download, read = logs
    assert (download["named_coding"], download["link_host"]) == (named, "amazonaws")
    assert (read["event"], read["coding"], read["rows"]) == ("catalog_report.read", read_as, 1)


async def test_the_log_names_a_known_coding_only() -> None:
    """The header is Amazon's text: only a coding this service knows is written down."""
    _, logs = await _read(
        _fake(), coding="cp1252", content_type="text/plain; charset=person-at-example"
    )
    assert "person-at-example" not in repr(logs)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("http://d34o8swod1owfl.cloudfront.net/Sample?Key=x", "cloudfront"),
        ("https://reports.example.com/x?Signature=y", "other"),
        ("https://evil.amazonaws.com.attacker.io/x", "other"),
        ("https://[broken/x", "other"),
        ("http://reports.fake.amazonaws.com/x", "amazonaws"),
    ],
)
async def test_a_refused_link_is_logged_by_kind_and_never_fetched(url: str, kind: str) -> None:
    from pydantic import SecretStr

    app = _fake()
    with capture_logs() as logs, pytest.raises(MarketplaceUnavailable):
        await _download(app, ReportDocument(url=SecretStr(url), compression=None))
    assert app.state.fake.calls == []
    (line,) = logs
    assert line["link_host"] == kind
    for secret in ("d34o8swod1owfl", "example.com", "attacker", "Sample", "Signature", "broken"):
        assert secret not in repr(logs)


async def test_rows_with_cut_empty_cells_are_read() -> None:
    rows = [
        {"sku": "SKU-1", "asin": "B0AAAAAAA1", "price": "499.00", "status": ""},
        {"sku": "SKU-2", "asin": "", "price": "", "status": ""},
        {"sku": "SKU-3", "asin": "B0AAAAAAA3", "price": "10.00"},
    ]
    parsed, _ = await _read(_fake(), rows=rows, cut_empty=True)
    assert [(r.seller_sku, r.asin, r.status) for r in parsed.rows] == [
        ("SKU-1", "B0AAAAAAA1", None),
        ("SKU-2", None, None),
        ("SKU-3", "B0AAAAAAA3", "Active"),
    ]
    assert parsed.malformed == 0


# ---- T7: the local-only exception (B8, PLAN D14) ----


async def test_local_exception_downloads_from_the_endpoint_origin() -> None:
    app = build_fake()  # no report_doc_base: the link is on the request's origin
    document = await _doc(app)
    assert document.url.get_secret_value().startswith("http://fake.test/__report_docs/")

    async def never(host: str) -> list[str]:
        raise AssertionError("the local exception resolves nothing")

    body, _ = await _download(
        app, document, app_env="local", spapi_endpoint="http://fake.test", resolver=never
    )
    assert body.startswith(b"\xef\xbb\xbf")


@pytest.mark.parametrize("env", ["production", "staging", "test"])
async def test_endpoint_origin_refused_outside_local(env: str) -> None:
    """Guard-must-fail: drop the `app_env` check and these pass."""
    app = build_fake()
    document = await _doc(app)
    before = len(app.state.fake.calls)
    with pytest.raises(MarketplaceUnavailable):
        await _download(app, document, app_env=env, spapi_endpoint="http://fake.test")
    assert len(app.state.fake.calls) == before


@pytest.mark.parametrize(
    "endpoint", ["http://fake.test:8080", "http://other.test", "https://fake.test"]
)
async def test_local_exception_needs_the_exact_origin(endpoint: str) -> None:
    app = build_fake()
    document = await _doc(app)
    before = len(app.state.fake.calls)
    with pytest.raises(MarketplaceUnavailable):
        await _download(app, document, app_env="local", spapi_endpoint=endpoint)
    assert len(app.state.fake.calls) == before


def test_production_cannot_configure_a_loopback_endpoint() -> None:
    from app.adapters.amazon.endpoint import spapi_endpoint_errors

    assert spapi_endpoint_errors("http://127.0.0.1:4120", use_sandbox=False, app_env="production")
    assert not spapi_endpoint_errors("http://127.0.0.1:4120", use_sandbox=False, app_env="local")


async def test_a_redirect_following_client_is_refused() -> None:
    from app.adapters.amazon.reports import download_report

    app = _fake()
    document = await _doc(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), follow_redirects=True) as h:
        with pytest.raises(ValueError):
            await download_report(
                document, http=h, app_env="production", spapi_endpoint=PROD_ENDPOINT
            )
