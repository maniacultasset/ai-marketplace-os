"""The Amazon merchant-listings report: its download and its parser (v2-1 T7, T8; AC3; B8, D12-D14).

`download_report(document, ...)` fetches the pre-signed report document link getReportDocument
named (`SpApiClient.get_report_document`):

- The link must pass `definitions.check_link` under `REPORT_LINK_POLICY` (`https`, port 443, no
  userinfo, no IP literal, a host under `.amazonaws.com` or `.cloudfront.net`, the two Amazon
  names in its own answers); the host is resolved once and every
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
  counts, the duration, the coding the `content-type` names (`coding_label`) and the kind of host
  the link has (`link_host_kind`). Never the URL, its host, its query or the header's own text.

`parse_merchant_listings(raw, coding)` reads the tab-separated report (T8): see its docstring.
"""

from __future__ import annotations

import codecs
import csv
import io
import re
import time
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final
from urllib.parse import urlsplit

import httpx
from mkos_schemas.codes import ErrorCode

from app.adapters.amazon import constants as c
from app.adapters.amazon.client import ASIN_RE, ReportDocument, failure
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

# Amazon's answer names a file on S3 or on its CloudFront network. Both serve other people's files
# too: the link is trusted because Amazon's signed-in answer gave it, and no token goes with it.
REPORT_LINK_POLICY: Final = LinkPolicy((".amazonaws.com", ".cloudfront.net"))
LOG_PATH: Final = "<report document>"
_GZIP_WBITS: Final = 16 + zlib.MAX_WBITS
_CHUNK: Final = 64 * 1024
WINDOWS: Final = "cp1252"
# the codings of plain text a report may name; any other name is `other` and is never used
_CODING_RE: Final = re.compile(r"utf-8|ascii|iso8859-[0-9]{1,2}|cp[0-9]{3,5}", re.ASCII)

Resolver = Callable[[str], Awaitable[Sequence[str]]]
DEFAULT_RESOLVER: Final[Resolver] = _resolve  # the system resolver (getaddrinfo)


class ReportUnreadable(AdapterError):  # noqa: N818 - the plan's name (v2-1 T8)
    """The report is not the expected merchant-listings TSV (bytes of no accepted coding, or no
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


@dataclass(frozen=True)
class DownloadedReport:
    """The decoded bytes of a report document and the coding its `content-type` names."""

    data: bytes
    coding: str  # `coding_label`


def coding_label(named: str | None) -> str:
    """Python's own name of the coding a header names, `none` without one and `other` for one this
    service does not read. The header's text itself goes no further than this function."""
    if not named:
        return "none"
    try:
        found = codecs.lookup(named).name
    except (LookupError, ValueError):
        return "other"
    return found if _CODING_RE.fullmatch(found) else "other"


def link_host_kind(url: str) -> str:
    """`amazonaws`, `cloudfront` or `other`: enough to see where Amazon keeps its reports, never
    the host. It decides nothing: `REPORT_LINK_POLICY` alone says which host is fetched."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return "other"
    if host.endswith(".amazonaws.com"):
        return "amazonaws"
    return "cloudfront" if host.endswith(".cloudfront.net") else "other"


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
) -> DownloadedReport:
    """The report document's decoded bytes with the coding its header names, or
    `MarketplaceUnavailable` (see the module doc)."""
    if http.follow_redirects:
        raise ValueError("the report download follows no redirect")
    url = document.url.get_secret_value()
    started = clock()
    problem: str | None = None
    error: str | None = None
    status: int | None = None
    wire = 0
    decoded = b""
    coding = "none"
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
            coding = coding_label(response.charset_encoding)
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
        named_coding=coding,
        link_host=link_host_kind(url),
        **extra,
    )
    if problem is not None:
        raise _unavailable(problem)  # outside every `except`: no context holds the URL
    return DownloadedReport(decoded, coding)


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
_PRICE_RE: Final = re.compile(r"[0-9]{1,12}(\.[0-9]{1,2}0{0,8})?", re.ASCII)


def parse_price(text: str | None) -> Decimal | None:
    """A plain non-negative ASCII decimal with at most 2 places (zeros after them change nothing:
    `499.0000`), else None (no NaN, Infinity,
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


def _decoded(raw: bytes, coding: str) -> tuple[str, str] | None:
    """The text and the coding it was read in: strict UTF-8 first, so a good file reads the same
    whatever its header says, then the named coding, then Windows-1252. ISO-8859-1 is read as
    Windows-1252, which only adds characters to it."""
    body = raw.removeprefix(codecs.BOM_UTF8)
    named = [coding] if _CODING_RE.fullmatch(coding) and coding != "iso8859-1" else []
    for name in ("utf-8", *named, WINDOWS):
        try:
            return body.decode(name), name
        except UnicodeDecodeError:
            continue
    return None


def _short_row(cells: list[str], width: int, index: dict[str, int]) -> list[str] | None:
    """A row with fewer cells than the header, filled with empty cells, when it holds a SKU and
    its ASIN cell is empty or an ASIN; else None (a piece of a row cut by a line break)."""
    full = cells + [""] * (width - len(cells))
    asin = _cell(full, index, "asin")
    if not full[index["seller_sku"]].strip() or (asin and not ASIN_RE.fullmatch(asin)):
        return None
    return full


def parse_merchant_listings(raw: bytes, coding: str = "none") -> CatalogExport:
    """The rows of a GET_MERCHANT_LISTINGS_ALL_DATA report (T8; D12, D13).

    - Decoded as UTF-8 (with or without the BOM), else in `coding` (what the document's header
      names, a `coding_label`), else as Windows-1252; bytes of none of them are
      `ReportUnreadable`.
    - Tab separated with `QUOTE_NONE` (Amazon's flat files do not quote: a double quote is a
      literal character, and a tab always splits a cell).
    - The header row is matched trimmed and case-insensitively on the English names `seller-sku`,
      `asin1`, `status`, `item-name` and `price`. A missing `seller-sku` header (a report cached
      in another locale) is `ReportUnreadable` naming that header, never the data.
    - A row with fewer cells than the header is read when only cells after its SKU are missing
      (`_short_row`). Any other short line is a piece of a row that a line break cut: it is
      skipped and counted as malformed, and so is the next short line, the rest of that row. A
      row with more cells is skipped and counted too.
    - A blank SKU is skipped; a repeated SKU keeps its first row.
    - `price` is a `Decimal` with 2 places or None.
    - One log line `catalog_report.read`: the coding used, the rows kept and the lines not read.
    """
    decoded = _decoded(raw, coding)
    if decoded is None:
        raise _unreadable("The listings report is not text in a coding this service reads.")
    text, used = decoded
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
    cut = False  # the last short line was a piece of a row: the next short line is its rest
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
            full = _short_row(cells, len(names), index)
            if full is None or cut:
                malformed += 1
                cut = full is None
                continue
            cells = full
        cut = False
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
    log.info("catalog_report.read", coding=used, rows=len(rows), rows_unread=malformed)
    return CatalogExport(rows=rows, malformed=malformed)


def _cell(cells: list[str], index: dict[str, int], field: str) -> str | None:
    at = index.get(field)
    if at is None:
        return None
    value = cells[at].strip()
    return value or None


def _unreadable(message: str) -> ReportUnreadable:
    return ReportUnreadable(failure(ErrorCode.MARKETPLACE_UNAVAILABLE, message))
