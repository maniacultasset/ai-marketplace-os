"""The Amazon merchant-listings report: its download and its parser (v2-1 T7, T8; AC3; B8, D12-D14).

`download_report(document, ...)` fetches the pre-signed report document link getReportDocument
named (`SpApiClient.get_report_document`):

- The link must pass `definitions.check_link` under `REPORT_LINK_POLICY` (`https`, port 443, no
  userinfo, no IP literal, a host under `.amazonaws.com`); the host is resolved once and every
  address must be public; the request connects to that address with `Host` and the TLS server
  name set to the host (`definitions.pinned_request`), as the PTD schema download does.
- Local only (B8, PLAN D14): with `app_env == "local"` and a link whose origin (scheme, host,
  port) equals the configured SP-API endpoint's, the link and address checks are skipped, so the
  live fake marketplace on loopback can serve the document. `spapi_endpoint_errors` refuses a
  loopback endpoint outside local, so no other environment can reach this branch.
- The request sends `accept-encoding: identity` and **no** `x-amz-access-token` (the link is
  pre-signed), follows no redirect and the client ignores the environment.
- The body is read raw (`aiter_raw`), at most `max_wire` bytes. A transport `Content-Encoding`
  other than none or `identity` is refused: the document's own compression is the
  `compressionAlgorithm` field. A GZIP document is inflated as a stream with `max_length`, so the
  decoded bytes never pass `max_decoded` (a gzip bomb stops at the cap); a corrupt or truncated
  stream is refused.
- A non-200, a redirect, a timeout, a cap hit or a refused link is `MarketplaceUnavailable`. Every
  failure is recorded as a message and raised after the `except` block, so no httpx exception
  (which holds the pre-signed URL) is the error's `__context__` or `__cause__`.
- One log line `marketplace.call` with the fixed path `<report document>`, the status, the byte
  counts and the duration. Never the URL, its host or its query.

`parse_merchant_listings(raw)` reads the tab-separated report (T8): see its docstring.
"""

from __future__ import annotations

import csv
import io
import re
import time
import zlib
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Final
from urllib.parse import urlsplit

import httpx
from mkos_schemas.codes import ErrorCode

from app.adapters.amazon import constants as c
from app.adapters.amazon.client import ReportDocument, failure
from app.adapters.amazon.definitions import (
    LinkPolicy,
    _resolve,
    check_link,
    pinned_request,
    public_addresses,
)
from app.adapters.base import AdapterError, MarketplaceUnavailable
from app.adapters.snapshots import CatalogExport, CatalogRow
from app.core.logging import get_logger

log = get_logger(__name__)

REPORT_LINK_POLICY: Final = LinkPolicy((".amazonaws.com",))
LOG_PATH: Final = "<report document>"
_GZIP_WBITS: Final = 16 + zlib.MAX_WBITS
_CHUNK: Final = 64 * 1024

Resolver = Callable[[str], Awaitable[Sequence[str]]]
DEFAULT_RESOLVER: Final[Resolver] = _resolve  # the system resolver (getaddrinfo)


class ReportUnreadable(AdapterError):  # noqa: N818 - the plan's name (v2-1 T8)
    """The report is not the expected merchant-listings TSV (bytes that are not UTF-8, or no
    English `seller-sku` header, e.g. a report cached in another locale)."""


class _Problem(Exception):  # noqa: N818 - private signal, never escapes this module
    def __init__(self, message: str) -> None:
        self.message = message


def _unavailable(message: str) -> MarketplaceUnavailable:
    return MarketplaceUnavailable(failure(ErrorCode.MARKETPLACE_UNAVAILABLE, message))


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if not host or parts.scheme not in ("http", "https") or parts.username or parts.password:
        return None
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80)


def _local_origin(url: str, *, app_env: str, spapi_endpoint: str) -> bool:
    """B8: the one local exception. True only under `APP_ENV=local` for a link on exactly the
    configured SP-API endpoint's origin (the fake marketplace)."""
    if app_env != "local":
        return False
    link, endpoint = _origin(url), _origin(spapi_endpoint)
    return link is not None and link == endpoint


class _Inflater:
    """A streaming gunzip that never yields more than `cap` bytes in all (multi-member safe)."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._out = bytearray()
        self._d = zlib.decompressobj(_GZIP_WBITS)

    def feed(self, data: bytes) -> None:
        pending = data
        while pending:
            if self._d.eof:  # the previous gzip member ended: a following member starts
                self._d = zlib.decompressobj(_GZIP_WBITS)
            piece = self._d.decompress(pending, self._cap - len(self._out) + 1)
            self._out += piece
            if len(self._out) > self._cap:
                raise _Problem("The report document is too large.")
            pending = self._d.unused_data if self._d.eof else self._d.unconsumed_tail

    def finish(self) -> bytes:
        tail = self._d.flush()
        self._out += tail
        if len(self._out) > self._cap:
            raise _Problem("The report document is too large.")
        if not self._d.eof:
            raise _Problem("The report document is cut off.")
        return bytes(self._out)


async def download_report(
    document: ReportDocument,
    *,
    http: httpx.AsyncClient,
    app_env: str,
    spapi_endpoint: str,
    resolver: Resolver = DEFAULT_RESOLVER,
    clock: Callable[[], float] = time.monotonic,
    max_wire: int = c.REPORT_MAX_WIRE,
    max_decoded: int = c.REPORT_MAX_DECODED,
) -> bytes:
    """The report document's decoded bytes, or `MarketplaceUnavailable` (see the module doc)."""
    if http.follow_redirects:
        raise ValueError("the report download follows no redirect")
    url = document.url.get_secret_value()
    started = clock()
    problem: str | None = None
    error: str | None = None
    status: int | None = None
    wire = 0
    decoded = b""
    try:
        request = await _request(url, http, app_env, spapi_endpoint, resolver)
        try:
            response = await http.send(request, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            error = type(exc).__name__
            raise _Problem("The report document could not be downloaded.") from None
        try:
            status = response.status_code
            if status != 200:
                raise _Problem("The report document link was refused.")
            encoding = response.headers.get("content-encoding", "identity").strip().lower()
            if encoding not in ("", "identity"):
                raise _Problem("The report document came with a transport encoding.")
            inflater = _Inflater(max_decoded) if document.compression == "GZIP" else None
            chunks: list[bytes] = []
            async for chunk in response.aiter_raw(_CHUNK):
                wire += len(chunk)
                if wire > max_wire:
                    raise _Problem("The report document is too large.")
                if inflater is not None:
                    inflater.feed(chunk)
                else:
                    if wire > max_decoded:
                        raise _Problem("The report document is too large.")
                    chunks.append(chunk)
            decoded = inflater.finish() if inflater is not None else b"".join(chunks)
        except httpx.HTTPError as exc:
            error = type(exc).__name__
            raise _Problem("The report document download was cut off.") from None
        except zlib.error:
            raise _Problem("The report document is not readable gzip.") from None
        finally:
            await response.aclose()
    except _Problem as stop:
        problem = stop.message
    extra = {"error": error} if error else {}
    log.info(
        "marketplace.call",
        marketplace="amazon",
        operation="report_document_download",
        method="GET",
        path=LOG_PATH,
        duration_ms=round((clock() - started) * 1000, 1),
        status=status,
        wire_bytes=wire,
        decoded_bytes=len(decoded),
        **extra,
    )
    if problem is not None:
        raise _unavailable(problem)  # outside every `except`: no context holds the URL
    return decoded


async def _request(
    url: str, http: httpx.AsyncClient, app_env: str, spapi_endpoint: str, resolver: Resolver
) -> httpx.Request:
    headers = {"accept-encoding": "identity"}
    if _local_origin(url, app_env=app_env, spapi_endpoint=spapi_endpoint):
        return http.build_request("GET", url, headers=headers)
    refused = "Amazon named a report link this service does not fetch."
    try:
        link = check_link(url, REPORT_LINK_POLICY)
    except MarketplaceUnavailable:
        link = None
    if link is None:
        raise _Problem(refused)
    try:
        addresses = await public_addresses(
            resolver, link.host, "The report link's host is not a public address."
        )
    except MarketplaceUnavailable:
        addresses = []
    if not addresses:
        raise _Problem("The report link's host is not a public address.")
    return pinned_request(http, link, addresses[0], headers)


# ---- T8: the merchant listings (all data) TSV ----

REPORT_HEADERS: Final = {
    "seller-sku": "seller_sku",
    "asin1": "asin",
    "status": "status",
    "item-name": "item_name",
    "price": "price",
}
_PRICE_RE: Final = re.compile(r"[0-9]{1,12}(\.[0-9]{1,2})?", re.ASCII)


def parse_price(text: str | None) -> Decimal | None:
    """A plain non-negative ASCII decimal with at most 2 places, else None (no NaN, Infinity,
    exponent, sign, comma group or full-width digit)."""
    if text is None:
        return None
    value = text.strip()
    if not _PRICE_RE.fullmatch(value):
        return None
    try:
        return Decimal(value).quantize(Decimal("0.01"))
    except InvalidOperation:  # pragma: no cover - the regex admits only plain decimals
        return None


def parse_merchant_listings(raw: bytes) -> CatalogExport:
    """The rows of a GET_MERCHANT_LISTINGS_ALL_DATA report (T8; D12, D13).

    - Decoded as `utf-8-sig` (the BOM); bytes that do not decode are `ReportUnreadable`.
    - Tab separated with `QUOTE_NONE` (Amazon's flat files do not quote: a double quote is a
      literal character, and a tab always splits a cell).
    - The header row is matched trimmed and case-insensitively on the English names `seller-sku`,
      `asin1`, `status`, `item-name` and `price`. A missing `seller-sku` header (a report cached
      in another locale) is `ReportUnreadable` naming that header, never the data.
    - A row with fewer cells than the header is skipped and counted as malformed; a blank SKU is
      skipped; a repeated SKU keeps its first row.
    - `price` is a `Decimal` with 2 places or None.
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _unreadable("The listings report is not UTF-8 text.") from None
    if not text.strip():
        return CatalogExport(rows=[], malformed=0)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t", quoting=csv.QUOTE_NONE)
    try:
        header = next(reader)
    except (StopIteration, csv.Error):
        raise _unreadable("The listings report has no header row.") from None
    names = [cell.strip().lower() for cell in header]
    if "seller-sku" not in names:
        raise _unreadable("The listings report has no seller-sku header.")
    index = {field: names.index(name) for name, field in REPORT_HEADERS.items() if name in names}
    rows: list[CatalogRow] = []
    seen: set[str] = set()
    malformed = 0
    while True:
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error:
            malformed += 1
            continue
        if not cells or (len(cells) == 1 and not cells[0].strip()):
            continue  # a blank line
        if len(cells) < len(names):
            malformed += 1
            continue
        if len(cells) > len(names):  # a tab inside a cell (QUOTE_NONE): the row is malformed
            malformed += 1
            continue
        sku = cells[index["seller_sku"]].strip()
        if not sku or sku in seen:
            continue
        seen.add(sku)
        rows.append(
            CatalogRow(
                seller_sku=sku,
                asin=_cell(cells, index, "asin"),
                status=_cell(cells, index, "status"),
                item_name=_cell(cells, index, "item_name"),
                price=parse_price(_cell(cells, index, "price")),
            )
        )
    return CatalogExport(rows=rows, malformed=malformed)


def _cell(cells: list[str], index: dict[str, int], field: str) -> str | None:
    at = index.get(field)
    if at is None:
        return None
    value = cells[at].strip()
    return value or None


def _unreadable(message: str) -> ReportUnreadable:
    return ReportUnreadable(failure(ErrorCode.MARKETPLACE_UNAVAILABLE, message))
