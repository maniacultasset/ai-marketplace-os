"""The SP-API Listings Items HTTP client (spec L10561, L11973, L12017, L12719; S20 T10).

One `httpx.AsyncClient` per adapter session: no redirects, no environment (proxies, netrc),
connect 5 s / read 10 s, and each reply read through a 1 MiB cap.

- Before every try the outbound limiter admits the call (`mkt:` buckets, T13).
- 429: at most 3 retries (4 tries), delay `k` = `min(60, 2**k + uniform(0, 0.5))` with the
  injected `sleep` and `rng` (C4); a 429 with a `Retry-After` in seconds waits the longer of
  the two (W1, DOC 2.11). A `Retry-After` over 10 s, or a sleep that would take the
  request past 20 s of 429 waits in all (`base.throttle_wait`), ends it `RateLimited` at
  once, inside the job's timeout; past the retries -> `RateLimited`.
- 401/403: one forced token refresh per session, then one retry; after the fresh token a 401
  is `AuthExpired`, a 403 `PermissionDenied` (C3). A refused refresh raises from the token
  source.
- C2 outcomes: a failure before the request was sent (connect error, pool timeout) is
  `MarketplaceUnavailable`; after a write was sent, a 5xx, a timeout, a redirect, an oversized or
  non-JSON body is `MarketplaceAmbiguous` (read the listing before any retry); any failure of a
  GET is `MarketplaceUnavailable`. Any other answer (2xx, 400, 404) goes back to the adapter.
- v2-1 T4: each route may carry its own reply cap (`_Route.max_body`, else the client's 1 MiB).
  A read whose reply passes it raises `ReplyTooLarge`, a `MarketplaceUnavailable` with the same
  code and message as before; a write's oversize stays `MarketplaceAmbiguous`.
- C16: a SKU of `.` or `..` is refused, and every built request's raw path must equal the
  template with exactly the encoded seller and SKU segments, before anything is sent.
- SI11: `put_preview` is the dry run (`mode=VALIDATION_PREVIEW`, which saves nothing). It has its
  own operation name and limiter bucket, and builds its own route: the mode is set by that route
  alone, no caller passes it, and `put` never carries one. A preview is not a write, so a reply
  it never got is `MarketplaceUnavailable` (retry the job), never ambiguous.
- DW2: one more route, `getDefinitionsProductType` (`get_json("ptd_get", ...)`, GET only, used by
  `app.adapters.amazon.definitions`). The product type must match `PRODUCT_TYPE_PATTERN` before
  the limiter or the token is touched, and the raw-path check holds for it too. A client built
  without a seller (`seller_id=None`, the platform PTD refresh) refuses every item call.
- The connection check (`app.workers.amazon_check`): `get_participations`, Sellers API v1
  getMarketplaceParticipations, GET only, with no query and no seller in the path.
- The publish kill switch (`app.core.flags.publish_enabled`): with `AMAZON_PUBLISH_ENABLED=false`
  every call but a GET or an allow-listed POST read (`put`, `patch`, `put_preview`, and any
  route added later) raises `PublishingPaused` before the limiter, the token or the network is
  touched, and logs `marketplace.write_refused`. GETs (the listing read, PTD, catalog and listing
  searches, restrictions, reports) pass. v2-1 T5: a POST passes only as an exact
  `(operation, method, path template)` triple of `c.POST_READ_ROUTES` (createReport only), with
  `write=False` and a raw path that re-matches its template, as built by `_post_read_route`, the
  one constructor of a POST read. The createReport body is pinned (exactly `reportType` in
  `ALLOWED_REPORT_TYPES` and this marketplace) before the switch is read, so the pin holds with
  publishing on too.
- v2-6 W3CA-17: the competitor reads, both GETs through `_read_route` (no write path, no POST):
  `get_catalog_item` (getCatalogItem 2022-04-01, one ASIN) and `get_competitive_pricing`
  (getCompetitivePricing v0, 1-20 distinct ASINs, `PRICING_DENIED` on a 403). Neither sends a
  seller id or SKU. The pricing route parses numbers as `Decimal` (`_Route.decimal_json`), so an
  amount keeps Amazon's exact text; every other route parses as before.
- One log line `marketplace.call` per try: operation, method, path template, duration, status,
  the rate-limit header, the try number, Amazon's own request number (`amazon_request_id`: its
  support asks for it), the first issue code, and every issue code and field name once
  (`issue_codes`, `issue_fields`; `_issue_names`). Never a URL, SKU, product type, message, value,
  other header or token. The token is a `SecretStr` until the header is built.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal, Protocol
from urllib.parse import quote, urlencode

import httpx
from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorSource, Marketplace, RetryClass
from mkos_schemas.errors import ErrorItem, ErrorReport
from pydantic import SecretStr

from app.adapters.amazon import constants as c
from app.adapters.base import (
    RETRY_AFTER_HEADER,
    AdapterError,
    AuthExpired,
    MarketplaceAmbiguous,
    MarketplaceUnavailable,
    OutboundLimiter,
    PermissionDenied,
    PublishingPaused,
    RateLimited,
    TokenSource,
    throttle_wait,
)
from app.adapters.telemetry import adapter_call_span
from app.core.config import get_settings
from app.core.flags import publish_enabled, publishing_paused_report
from app.core.logging import get_logger

log = get_logger(__name__)

TIMEOUT: Final = httpx.Timeout(10.0, connect=5.0)
MAX_BODY: Final = 1024 * 1024
MAX_RETRIES_429: Final = 3
BACKOFF_CAP_S: Final = 60.0
JITTER_S: Final = 0.5
PATH_TEMPLATE: Final = f"{c.ITEMS_PATH}/{{sellerId}}/{{sku}}"
PTD_PATH_TEMPLATE: Final = f"{c.PTD_PATH}/{{productType}}"
PRODUCT_TYPE_RE: Final = re.compile(c.PRODUCT_TYPE_PATTERN)
ITEM_DENIED: Final = "The Amazon account did not grant the Listings role to this app."
PTD_DENIED: Final = "The Amazon app may not read product type definitions for this marketplace."
UNSAFE_SKUS: Final = frozenset({".", ".."})
SKU_MAX_LENGTH: Final = 40  # Amazon's seller SKU limit


def validate_sku(value: object) -> bool:
    """v2-1 T8: a seller SKU the import may read: a printable string (no control or format
    character), 1-40 characters after trimming, never `.` or `..`. A comma or a slash is valid
    (the path encodes it; a comma SKU is read with a single GET, never a search)."""
    if not isinstance(value, str) or not value.isprintable():
        return False
    trimmed = value.strip()
    return 0 < len(trimmed) <= SKU_MAX_LENGTH and trimmed not in UNSAFE_SKUS


GET_INCLUDED: Final = "summaries,attributes,issues"
PREVIEW_MODE: Final = "VALIDATION_PREVIEW"
# SI13: the read-only pre-check routes. Only ASCII digits for a barcode and an upper-case ASIN, so
# no other character (a full-width digit, a separator, a slash) ever reaches a query string.
BARCODE_RE: Final = re.compile(r"[0-9]{8,14}", re.ASCII)
ASIN_RE: Final = re.compile(r"[A-Z0-9]{10}", re.ASCII)
CATALOG_DENIED: Final = "The Amazon account did not grant the Product Listing role to this app."
SELLERS_DENIED: Final = "The Amazon account did not let this app read its marketplaces."
REPORT_DENIED: Final = (
    "The Amazon account did not grant the Product Listing role to this app (listing reports)."
)
# W3CA-17: getCompetitivePricing needs the Pricing or the Product Listing role
# (docs/v2/SP-API-ROLES.md); a 403 after the fresh token is this message, never an ErrorCode.
PRICING_DENIED: Final = (
    "The Amazon account did not grant the Pricing or Product Listing role to this app"
    " (competitive prices)."
)
# v2-1 T6: the Reports API ids and states, checked before any id reaches a path
# A report id is one path part: Amazon's reference says only "string", and its samples have letters
# and up to 66 characters. No dot, slash, space or percent sign.
REPORT_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
DOCUMENT_ID_RE: Final = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)
REPORT_STATES: Final = frozenset({"IN_QUEUE", "IN_PROGRESS", "DONE", "CANCELLED", "FATAL"})
# v2-1 T11: the keyword search's inputs (ASCII digits only for a classification id)
CLASSIFICATION_RE: Final = re.compile(r"[0-9]{1,20}", re.ASCII)
KEYWORD_MAX_LENGTH: Final = 100
REPORT_PATH_TEMPLATE: Final = f"{c.REPORTS_PATH}/{{reportId}}"
DOCUMENT_PATH_TEMPLATE: Final = f"{c.REPORT_DOCUMENTS_PATH}/{{reportDocumentId}}"
_RETRYABLE: Final = frozenset({RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT})
_BEFORE_SEND: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class Rng(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


@dataclass(frozen=True)
class SpApiResponse:
    status: int
    json: Any
    headers: Mapping[str, str]
    raw: bytes


@dataclass(frozen=True)
class ReportStatus:
    """v2-1 T6: getReport's answer: the processing state and, once DONE, the document id."""

    processing_status: Literal["IN_QUEUE", "IN_PROGRESS", "DONE", "CANCELLED", "FATAL"]
    document_id: str | None


@dataclass(frozen=True)
class ReportDocument:
    """v2-1 T6: getReportDocument's answer. The pre-signed URL is a `SecretStr`, so no repr or
    log line can show it or its signature."""

    url: SecretStr
    compression: Literal["GZIP"] | None


def _unexpected(message: str) -> MarketplaceUnavailable:
    return MarketplaceUnavailable(failure(ErrorCode.MARKETPLACE_UNAVAILABLE, message))


_PAGE_TOKEN_MAX: Final = 2048
# marks a partial search whose next token was refused (not a credential)
UNFOLLOWED_TOKEN: Final = "unfollowed"  # noqa: S105


def _next_token(body: Mapping[str, Any]) -> str | None:
    """`pagination.nextToken` of a searchCatalogItems reply, or None (a bounded string only)."""
    pagination = body.get("pagination")
    token = pagination.get("nextToken") if isinstance(pagination, dict) else None
    if isinstance(token, str) and 0 < len(token) <= _PAGE_TOKEN_MAX and token.isprintable():
        return token
    return None


def _bounded_token(token: object) -> str | None:
    if isinstance(token, str) and 0 < len(token) <= _PAGE_TOKEN_MAX and token.isprintable():
        return token
    return None


def _has_more(body: Mapping[str, Any]) -> bool:
    """True when the reply names any next page, even one `_next_token` refuses to follow."""
    pagination = body.get("pagination")
    return isinstance(pagination, dict) and bool(pagination.get("nextToken"))


def backoff_delay(k: int, rng: Rng) -> float:
    """The delay before retry `k` (0-based)."""
    return min(BACKOFF_CAP_S, 2.0**k + rng.uniform(0.0, JITTER_S))


def _throttle_delay(k: int, rng: Rng, retry_after: str | None, waited: float) -> float | None:
    """W1 (DOC 2.11): the longer of the backoff and the 429's `Retry-After`; None when the reply
    asks for too long or the request's throttle budget is spent (`base.throttle_wait`)."""
    return throttle_wait(backoff_delay(k, rng), retry_after, waited=waited)


def failure(code: ErrorCode, message: str) -> ErrorReport:
    meta = ERROR_CODE_META[code]
    retryable = meta.retry_class in _RETRYABLE
    item = ErrorItem(
        field="listing",
        error_code=code,
        message=message,
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=retryable,
        marketplace=Marketplace.AMAZON,
        error_class=meta.error_class,
        retry_class=meta.retry_class,
    )
    return ErrorReport(status="failed", error_code=code, retryable=retryable, errors=[item])


@dataclass(frozen=True)
class _Route:
    """One built request target: what is sent, and what is logged (the template only)."""

    operation: str
    method: str
    path_template: str
    url: str
    raw_path: bytes
    write: bool
    denied_message: str
    # v2-1 T4: the reply cap of this route; None is the client's own (`MAX_BODY`, 1 MiB)
    max_body: int | None = None
    # W3CA-17 (CODE-PLAN B5): parse JSON numbers as `Decimal`, so a price keeps Amazon's exact
    # text (`499.50` stays `499.50`). Only the competitive pricing read sets it; every other
    # route parses as before.
    decimal_json: bool = False


class _TooLarge(Exception):  # noqa: N818 - private signal
    pass


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def _exact_number(text: str) -> Decimal:
    """A JSON number as `Decimal`. One past Decimal's exponent limit raises `InvalidOperation`,
    an ArithmeticError, so it is re-raised as the ValueError every unreadable body gives."""
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError("not JSON: a number past the exact range") from None


def _parse_json(raw: bytes, *, decimal: bool) -> Any:
    """The reply body. A `decimal` route (W3CA-17) reads every JSON number with a fraction or
    exponent as `Decimal` (its text kept) and refuses `NaN`, `Infinity` and numbers past
    Decimal's range; every other route parses exactly as before."""
    if not decimal:
        return json.loads(raw)
    return json.loads(raw, parse_float=_exact_number, parse_constant=_refuse_constant)


def _included(value: object) -> str:
    """A catalog read's `includedData`: distinct names from `c.CATALOG_INCLUDED_DATA`."""
    names = value.split(",") if isinstance(value, str) else []
    if not names or len(set(names)) != len(names) or not set(names) <= c.CATALOG_INCLUDED_DATA:
        raise ValueError("refused included data")
    return ",".join(names)


_TEMPLATE_NAME: Final = re.compile(r"\{([A-Za-z]+)\}")
_PATH_VALUE: Final = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)


def _template_pattern(template: str) -> re.Pattern[str]:
    """The template re-derived: its literal segments, each `{name}` one encoded segment."""
    parts = _TEMPLATE_NAME.split(template)
    pattern = "".join(re.escape(part) if i % 2 == 0 else r"[^/?#]+" for i, part in enumerate(parts))
    return re.compile(pattern, re.ASCII)


def is_allowed_read(route: _Route) -> bool:
    """v2-1 T5: a GET, or an exact allow-listed POST read (`c.POST_READ_ROUTES`) that is not a
    write and whose raw path (no query) re-matches its template. Nothing else."""
    if route.method == "GET":
        return True
    if (route.operation, route.method, route.path_template) not in c.POST_READ_ROUTES:
        return False
    if route.write is not False:
        return False
    try:
        raw = route.raw_path.decode("ascii")
    except UnicodeDecodeError:
        return False
    return _template_pattern(route.path_template).fullmatch(raw) is not None


class ReplyTooLarge(MarketplaceUnavailable):
    """v2-1 T4: a read's reply passed its route's body cap. Still a `MarketplaceUnavailable` (the
    same code and message as before), so every existing caller sees no change; the catalog read
    catches it to halve a listings search. A write's oversize stays `MarketplaceAmbiguous`."""


REQUEST_NUMBER_HEADER: Final = "x-amzn-RequestId"
_LOGGED_CODE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}", re.ASCII)
_LOGGED_FIELD: Final = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
LOGGED_NAMES_MAX: Final = 100


def _request_number(response: httpx.Response) -> str | None:
    found = response.headers.get(REQUEST_NUMBER_HEADER, "")
    return found if _LOGGED_CODE.fullmatch(found) else None


def _issue_names(body: Any) -> tuple[list[str], list[str]]:
    """The reply's issue codes and attribute names for the log line, each once, in Amazon's order.
    Only text shaped like a code or an attribute name is taken, so no value can ride along, and a
    reply of any other shape gives none: a line about a sent write never raises."""
    codes: dict[str, None] = {}
    fields: dict[str, None] = {}
    for key in ("issues", "errors"):
        rows = body.get(key) if isinstance(body, dict) else None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            code, names = row.get("code"), row.get("attributeNames")
            if isinstance(code, str | int) and _LOGGED_CODE.fullmatch(str(code)):
                codes[str(code)] = None
            for name in names if isinstance(names, list) else []:
                if isinstance(name, str) and _LOGGED_FIELD.fullmatch(name):
                    fields[name] = None
    return list(codes)[:LOGGED_NAMES_MAX], list(fields)[:LOGGED_NAMES_MAX]


class SpApiClient:
    def __init__(
        self,
        *,
        endpoint: str,
        marketplace_id: str,
        seller_id: str | None,
        tokens: TokenSource,
        limiter: OutboundLimiter,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Rng | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_body: int = MAX_BODY,
    ) -> None:
        if seller_id is not None and (not seller_id or seller_id.strip() in UNSAFE_SKUS):
            raise ValueError("seller_id is required")
        self._endpoint = endpoint.rstrip("/")
        self._marketplace_id = marketplace_id
        self._seller = seller_id
        self._tokens = tokens
        self._limiter = limiter
        self._sleep = sleep
        self._rng: Rng = rng or random.SystemRandom()
        self._clock = clock
        self._max_body = max_body
        self._refreshed = False
        self._used: list[SecretStr] = []
        self._http = httpx.AsyncClient(
            transport=transport, timeout=TIMEOUT, follow_redirects=False, trust_env=False
        )

    def __repr__(self) -> str:
        return "SpApiClient()"

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def refreshed(self) -> bool:
        return self._refreshed

    def used_secrets(self) -> list[str]:
        """The token values this session sent, so the adapter can scrub them from any raw
        marketplace text it keeps (an error that echoes the token). Never logged (SI4 A16)."""
        return [s.get_secret_value() for s in self._used]

    def _remember(self, secret: SecretStr) -> None:
        value = secret.get_secret_value()
        if all(seen.get_secret_value() != value for seen in self._used):
            self._used.append(secret)

    # ---- the three calls ----

    async def put(self, sku: str, body: Mapping[str, Any]) -> SpApiResponse:
        return await self._call(self._item_route("put", "PUT", sku), body)

    async def patch(self, sku: str, body: Mapping[str, Any]) -> SpApiResponse:
        return await self._call(self._item_route("patch", "PATCH", sku), body)

    async def get(self, sku: str, *, offers: bool = False) -> SpApiResponse:
        """getListingsItem. `offers` asks for the offers and the stock too, for a listing snapshot;
        without it the request is the V1 one, byte for byte. Both count on the `get` op."""
        included = c.LISTING_INCLUDED_SNAPSHOT if offers else GET_INCLUDED
        return await self._call(self._item_route("get", "GET", sku, included=included), None)

    async def put_preview(self, sku: str, body: Mapping[str, Any]) -> SpApiResponse:
        """SI11: the dry run of a PUT. Amazon answers VALID or INVALID and stores nothing."""
        return await self._call(self._item_route("put_preview", "PUT", sku, preview=True), body)

    async def get_json(
        self,
        operation: Literal["ptd_get"],
        *,
        product_type: str,
        query: Mapping[str, str],
    ) -> SpApiResponse:
        """DW2: a read of the Product Type Definitions API (`app.adapters.amazon.definitions`)."""
        return await self._call(self._ptd_route(operation, product_type, query), None)

    async def search_catalog(
        self,
        identifiers: Sequence[str],
        identifiers_type: Literal["EAN", "UPC", "GTIN"],
    ) -> SpApiResponse:
        """SI13: searchCatalogItems by barcode (at most 20). Sends only the barcodes, their type,
        the marketplace and `pageSize=20`; refused before the limiter or a token when any value
        is not a plain 8-14 digit barcode. Follows `pagination.nextToken` (`pageToken`, each page
        through the limiter) for at most `CATALOG_MAX_PAGES` pages and merges the items. When a
        later page fails, the bound is hit or a next token is refused (too long, not printable),
        the merged reply keeps a `pagination.nextToken`, so the caller knows the search is partial;
        a failed first call raises as before. A first reply that is not a 200 with a list of
        products comes back without `items`: no answer, never an empty one.
        """
        values = list(identifiers) if not isinstance(identifiers, str) else []
        if not values or len(values) > c.CATALOG_MAX_IDENTIFIERS:
            raise ValueError("1 to 20 barcodes per search")
        if not all(isinstance(v, str) and BARCODE_RE.fullmatch(v) for v in values):
            raise ValueError("refused barcode")
        if identifiers_type not in ("EAN", "UPC", "GTIN"):
            raise ValueError("refused identifier type")
        query = {
            "identifiers": ",".join(values),
            "identifiersType": identifiers_type,
            "marketplaceIds": self._marketplace_id,
            "includedData": c.CATALOG_INCLUDED,
            "pageSize": str(c.CATALOG_PAGE_SIZE),
        }
        first = await self._call(self._read_route("catalog_search", c.CATALOG_PATH, query), None)
        body = first.json if isinstance(first.json, dict) else {}
        if first.status != 200 or not isinstance(body.get("items"), list):
            body = {k: v for k, v in body.items() if k != "items"}
            return SpApiResponse(first.status, body, first.headers, first.raw)
        items = list(body["items"])
        token = _next_token(body)
        unfollowed = token is None and _has_more(body)
        pages = 1
        while token is not None and pages < c.CATALOG_MAX_PAGES:
            route = self._read_route(
                "catalog_search", c.CATALOG_PATH, {**query, "pageToken": token}
            )
            try:
                page = await self._call(route, None)
            except AdapterError:
                break  # the token stays: the caller treats the search as incomplete
            found = page.json if isinstance(page.json, dict) else {}
            if page.status != 200 or not isinstance(found.get("items"), list):
                break
            items += found["items"]
            token = _next_token(found)
            unfollowed = token is None and _has_more(found)
            pages += 1
        merged: dict[str, Any] = {**body, "items": items}
        merged.pop("pagination", None)
        if token is not None:
            merged["pagination"] = {"nextToken": token}
        elif unfollowed:  # a next page the client will not follow: still a partial search
            merged["pagination"] = {"nextToken": UNFOLLOWED_TOKEN}
        return SpApiResponse(status=first.status, json=merged, headers=first.headers, raw=first.raw)

    async def get_restrictions(self, asin: str) -> SpApiResponse:
        """SI13: getListingsRestrictions for one ASIN and this seller (condition new)."""
        if not isinstance(asin, str) or not ASIN_RE.fullmatch(asin):
            raise ValueError("refused ASIN")
        if self._seller is None:
            raise ValueError("seller_id is required")
        query = {
            "asin": asin,
            "sellerId": self._seller,
            "marketplaceIds": self._marketplace_id,
            "conditionType": c.RESTRICTION_CONDITION,
        }
        route = self._read_route("restrictions_get", c.RESTRICTIONS_PATH, query)
        return await self._call(route, None)

    async def get_participations(self) -> SpApiResponse:
        """getMarketplaceParticipations: the marketplaces this seller takes part in (a read)."""
        route = self._read_route(
            "participations_get", c.PARTICIPATIONS_PATH, {}, denied=SELLERS_DENIED
        )
        return await self._call(route, None)

    # ---- v2-6 W3CA-17: the competitor reads (GET only) ----

    async def get_catalog_item(
        self, asin: str, *, included: str = c.CATALOG_ITEM_INCLUDED
    ) -> SpApiResponse:
        """getCatalogItem (Catalog Items 2022-04-01) for one ASIN on this marketplace, with
        `CATALOG_ITEM_INCLUDED` (product type from `productTypes`; no `attributes`). Sends only
        the ASIN in the path, the marketplace and the included set: no seller. Refused before
        the limiter or the token when the ASIN is not 10 upper-case ASCII letters or digits, or
        when `included` (V2 week 2 T01) is not distinct names from `CATALOG_INCLUDED_DATA`."""
        if not isinstance(asin, str) or not ASIN_RE.fullmatch(asin):
            raise ValueError("refused ASIN")
        query = {"marketplaceIds": self._marketplace_id, "includedData": _included(included)}
        route = self._read_route(
            "catalog_item_get",
            f"{c.CATALOG_PATH}/{asin}",
            query,
            template=c.CATALOG_ITEM_PATH,
        )
        return await self._call(route, None)

    async def get_competitive_pricing(self, asins: Sequence[str]) -> SpApiResponse:
        """getCompetitivePricing (Product Pricing v0) for 1-20 distinct ASINs on this
        marketplace: `MarketplaceId`, `ItemType=Asin` and `Asins`, nothing else (no seller, no
        SKU, no customer type). The reply's numbers are parsed as `Decimal`, so an amount keeps
        Amazon's exact text. A 403 after the fresh token is `PermissionDenied` with
        `PRICING_DENIED`. Refused before the limiter or the token on any bad input."""
        values = list(asins) if not isinstance(asins, str) else []
        if not values or len(values) > c.COMPETITIVE_PRICE_MAX_ASINS:
            raise ValueError("1 to 20 ASINs per pricing call")
        if not all(isinstance(v, str) and ASIN_RE.fullmatch(v) for v in values):
            raise ValueError("refused ASIN")
        if len(set(values)) != len(values):
            raise ValueError("repeated ASIN")
        query = {
            "MarketplaceId": self._marketplace_id,
            "ItemType": c.COMPETITIVE_PRICE_ITEM_TYPE,
            "Asins": ",".join(values),
        }
        route = self._read_route(
            "pricing_competitive_get",
            c.COMPETITIVE_PRICE_PATH,
            query,
            denied=PRICING_DENIED,
            decimal_json=True,
        )
        return await self._call(route, None)

    async def get_item_offers(self, asin: str) -> SpApiResponse:
        """V2 week 2 T01: getItemOffers (Product Pricing v0) for one ASIN on this marketplace,
        condition new. The staff report `ops catalog-fields` alone calls it, to count which
        fields come filled. Refused before the limiter or the token on a bad ASIN."""
        if not isinstance(asin, str) or not ASIN_RE.fullmatch(asin):
            raise ValueError("refused ASIN")
        query = {
            "MarketplaceId": self._marketplace_id,
            "ItemCondition": c.ITEM_OFFERS_CONDITION,
        }
        route = self._read_route(
            "pricing_item_offers_get",
            c.ITEM_OFFERS_PATH.replace("{asin}", asin),
            query,
            denied=PRICING_DENIED,
            template=c.ITEM_OFFERS_PATH,
        )
        return await self._call(route, None)

    # ---- v2-1 T10, T11: the listings search by SKU and the catalog search by keywords ----

    async def search_listings(
        self, skus: Sequence[str], *, page_token: str | None = None
    ) -> SpApiResponse:
        """searchListingsItems by SKU (T10; D11): 1-20 SKUs, each passing `validate_sku` with no
        comma (a comma SKU is read with a single `get`), for this seller and marketplace, with the
        snapshot `includedData` and `pageSize=20`. The reply cap is `LISTINGS_SEARCH_MAX_BODY`
        (4 MiB; past it `ReplyTooLarge`). Follows `pagination.nextToken` for at most
        `LISTINGS_SEARCH_MAX_PAGES` pages and merges the items; a page not followed leaves a
        `pagination.nextToken` in the reply (as `search_catalog`), so the caller knows it is
        partial. Refused before the limiter or the token on any bad input."""
        values = list(skus) if not isinstance(skus, str) else []
        if not values or len(values) > c.LISTINGS_SEARCH_MAX_IDENTIFIERS:
            raise ValueError("1 to 20 seller SKUs per search")
        if not all(validate_sku(v) and "," not in v for v in values):
            raise ValueError("refused seller SKU")
        if self._seller is None:
            raise ValueError("seller_id is required")
        if page_token is not None and _bounded_token(page_token) is None:
            raise ValueError("refused page token")
        query = {
            "marketplaceIds": self._marketplace_id,
            "identifiers": ",".join(values),
            "identifiersType": "SKU",
            "includedData": c.LISTINGS_INCLUDED_SNAPSHOT,
            "pageSize": str(c.LISTINGS_SEARCH_PAGE_SIZE),
        }
        path = f"{c.ITEMS_PATH}/{quote(self._seller, safe='')}"

        def route(token: str | None) -> _Route:
            paged = {**query, "pageToken": token} if token is not None else query
            return self._read_route(
                "listings_search",
                path,
                paged,
                denied=ITEM_DENIED,
                template=c.LISTINGS_SEARCH_PATH,
                max_body=c.LISTINGS_SEARCH_MAX_BODY,
            )

        return await self._paged(route, page_token, c.LISTINGS_SEARCH_MAX_PAGES)

    async def search_catalog_keywords(
        self,
        keywords: Sequence[str],
        *,
        classification_ids: Sequence[str] = (),
        page_size: int = c.CATALOG_PAGE_SIZE,
        included: str = c.CATALOG_KEYWORD_INCLUDED,
        max_pages: int = c.CATALOG_MAX_PAGES,
    ) -> SpApiResponse:
        """searchCatalogItems by keywords (T11; v2-6 market data), on its own
        `catalog_keyword_search` op. 1-20 keywords, each printable, 1-100 characters, no comma;
        at most 20 classification ids of 1-20 ASCII digits; one marketplace; `identifiers` is
        never sent, so keywords XOR identifiers holds by construction. Pages are bounded by
        `max_pages` (1 to `CATALOG_MAX_PAGES`, the default) with the same partial marker as
        `search_catalog` (which is unchanged). W3CA-18: `included` is the `includedData` sent
        (default `CATALOG_KEYWORD_INCLUDED`, so a call without it is byte-identical to before);
        it must be distinct names from `CATALOG_INCLUDED_DATA`, e.g. `CATALOG_ITEM_INCLUDED`
        for the product type. The reply cap is `CATALOG_SEARCH_MAX_BODY` (4 MiB; past it
        `ReplyTooLarge`)."""
        words = list(keywords) if not isinstance(keywords, str) else []
        if not words or len(words) > c.CATALOG_MAX_KEYWORDS:
            raise ValueError("1 to 20 keywords per search")
        if not all(
            isinstance(w, str)
            and w.isprintable()
            and w.strip()
            and len(w) <= KEYWORD_MAX_LENGTH
            and "," not in w
            for w in words
        ):
            raise ValueError("refused keyword")
        classes = list(classification_ids) if not isinstance(classification_ids, str) else None
        if classes is None or len(classes) > c.CATALOG_MAX_CLASSIFICATIONS:
            raise ValueError("at most 20 classification ids")
        if not all(isinstance(x, str) and CLASSIFICATION_RE.fullmatch(x) for x in classes):
            raise ValueError("refused classification id")
        if isinstance(page_size, bool) or not isinstance(page_size, int):
            raise ValueError("refused page size")
        if not 1 <= page_size <= c.CATALOG_PAGE_SIZE:
            raise ValueError("refused page size")
        if isinstance(max_pages, bool) or not isinstance(max_pages, int):
            raise ValueError("refused page bound")
        if not 1 <= max_pages <= c.CATALOG_MAX_PAGES:
            raise ValueError("refused page bound")
        query = {
            "keywords": ",".join(words),
            "marketplaceIds": self._marketplace_id,
            "includedData": _included(included),
            "pageSize": str(page_size),
        }
        if classes:
            query["classificationIds"] = ",".join(classes)

        def route(token: str | None) -> _Route:
            paged = {**query, "pageToken": token} if token is not None else query
            return self._read_route(
                "catalog_keyword_search",
                c.CATALOG_PATH,
                paged,
                max_body=c.CATALOG_SEARCH_MAX_BODY,
            )

        return await self._paged(route, None, max_pages)

    async def _paged(
        self,
        route: Callable[[str | None], _Route],
        first_token: str | None,
        max_pages: int,
    ) -> SpApiResponse:
        """The first page (a failure raises), then each `nextToken` for at most `max_pages`
        pages, items merged. A page that fails, the bound, or a token refused (too long, not
        printable) leaves `pagination.nextToken` in the merged reply: the search is partial."""
        first = await self._call(route(first_token), None)
        body = first.json if isinstance(first.json, dict) else {}
        items = list(body.get("items") or []) if isinstance(body.get("items"), list) else []
        token = _next_token(body)
        unfollowed = token is None and _has_more(body)
        pages = 1
        while token is not None and pages < max_pages:
            try:
                page = await self._call(route(token), None)
            except AdapterError:
                break  # the token stays: the caller treats the search as incomplete
            found = page.json if isinstance(page.json, dict) else {}
            if page.status != 200 or not isinstance(found.get("items"), list):
                break
            items += found["items"]
            token = _next_token(found)
            unfollowed = token is None and _has_more(found)
            pages += 1
        merged: dict[str, Any] = {**body, "items": items}
        merged.pop("pagination", None)
        if token is not None:
            merged["pagination"] = {"nextToken": token}
        elif unfollowed:
            merged["pagination"] = {"nextToken": UNFOLLOWED_TOKEN}
        return SpApiResponse(status=first.status, json=merged, headers=first.headers, raw=first.raw)

    # ---- v2-1 T6: the Reports API 2021-06-30 (the merchant-listings export) ----

    async def create_report(self, report_type: str) -> str:
        """createReport for one allowed report type (`GET_MERCHANT_LISTINGS_ALL_DATA`) on this
        marketplace, with no `reportOptions` (D12). The only POST read: built by
        `_post_read_route`, so it passes the kill switch while publishing is paused. Answers the
        report id (`REPORT_ID_RE`), else `MarketplaceUnavailable`."""
        if report_type not in c.ALLOWED_REPORT_TYPES:
            raise ValueError("refused report type")
        body = {"reportType": report_type, "marketplaceIds": [self._marketplace_id]}
        reply = await self._call(self._post_read_route("report_create", {}, {}), body)
        found = reply.json.get("reportId") if isinstance(reply.json, dict) else None
        if reply.status not in (200, 202) or not isinstance(found, str):
            raise _unexpected("Amazon answered with an unexpected report.")
        if not REPORT_ID_RE.fullmatch(found):
            raise _unexpected("Amazon answered with an unexpected report id.")
        return found

    async def get_report(self, report_id: str) -> ReportStatus:
        """getReport: the report's state. The id must match `REPORT_ID_RE` (refused before the
        limiter or the token); an unknown state or document id is `MarketplaceUnavailable`."""
        if not isinstance(report_id, str) or not REPORT_ID_RE.fullmatch(report_id):
            raise ValueError("refused report id")
        route = self._read_route(
            "report_get",
            f"{c.REPORTS_PATH}/{report_id}",
            {},
            denied=REPORT_DENIED,
            template=REPORT_PATH_TEMPLATE,
        )
        reply = await self._call(route, None)
        body = reply.json if isinstance(reply.json, dict) else None
        if reply.status != 200 or body is None:
            raise _unexpected("Amazon answered with an unexpected report.")
        state = body.get("processingStatus")
        document = body.get("reportDocumentId")
        if state not in REPORT_STATES:
            raise _unexpected("Amazon answered with an unknown report state.")
        if document is not None and (
            not isinstance(document, str) or not DOCUMENT_ID_RE.fullmatch(document)
        ):
            raise _unexpected("Amazon answered with an unexpected report document id.")
        return ReportStatus(processing_status=state, document_id=document)

    async def get_report_document(self, document_id: str) -> ReportDocument:
        """getReportDocument: the pre-signed link of a DONE report (expires after 5 minutes) and
        its compression. Only `GZIP` or none is accepted."""
        if not isinstance(document_id, str) or not DOCUMENT_ID_RE.fullmatch(document_id):
            raise ValueError("refused report document id")
        route = self._read_route(
            "report_document_get",
            f"{c.REPORT_DOCUMENTS_PATH}/{document_id}",
            {},
            denied=REPORT_DENIED,
            template=DOCUMENT_PATH_TEMPLATE,
        )
        reply = await self._call(route, None)
        body = reply.json if isinstance(reply.json, dict) else None
        url = body.get("url") if body is not None else None
        if reply.status != 200 or body is None or not isinstance(url, str) or not url:
            raise _unexpected("Amazon answered with an unexpected report document.")
        compression = body.get("compressionAlgorithm")
        if compression not in (None, "GZIP"):
            raise _unexpected("Amazon answered with an unknown report compression.")
        return ReportDocument(url=SecretStr(url), compression=compression)

    # ---- internals ----

    def _read_route(
        self,
        operation: str,
        path: str,
        query: Mapping[str, str],
        *,
        denied: str = CATALOG_DENIED,
        template: str | None = None,
        max_body: int | None = None,
        decimal_json: bool = False,
    ) -> _Route:
        """A GET with no body (`write=False`), checked raw-path-exact as every other route.
        `template` is the logged path when `path` carries an id; `max_body` the route's cap;
        `decimal_json` parses the reply's numbers as `Decimal` (W3CA-17)."""
        raw = f"{path}?{urlencode(dict(query), safe='')}" if query else path
        return _Route(
            operation,
            "GET",
            template or path,
            self._endpoint + raw,
            raw.encode("ascii"),
            False,
            denied,
            max_body,
            decimal_json,
        )

    def _post_read_route(
        self, operation: str, path_params: Mapping[str, str], query: Mapping[str, str]
    ) -> _Route:
        """v2-1 T4/T5: the ONLY constructor of a POST `_Route` with `write=False`. The operation
        must have an entry in `c.POST_READ_ROUTES`; the raw path is built from that entry's
        template, each `{name}` replaced by its validated, encoded value (a missing or extra
        name, or a value outside `[A-Za-z0-9._-]`, `.` or `..`, raises)."""
        entries = [t for t in c.POST_READ_ROUTES if t[0] == operation]
        if len(entries) != 1:
            raise ValueError("not a POST read")
        _, method, template = entries[0]
        names = _TEMPLATE_NAME.findall(template)
        if set(path_params) != set(names) or len(names) != len(set(names)):
            raise ValueError("refused path parameters")
        path = template
        for name in names:
            value = path_params[name]
            if (
                not isinstance(value, str)
                or not _PATH_VALUE.fullmatch(value)
                or value in UNSAFE_SKUS
            ):
                raise ValueError("refused path parameter")
            path = path.replace(f"{{{name}}}", quote(value, safe=""))
        raw = f"{path}?{urlencode(dict(query), safe='')}" if query else path
        return _Route(
            operation,
            method,
            template,
            self._endpoint + raw,
            raw.encode("ascii"),
            False,
            REPORT_DENIED,
        )

    def _item_route(
        self,
        operation: str,
        method: str,
        sku: str,
        *,
        preview: bool = False,
        included: str = GET_INCLUDED,
    ) -> _Route:
        if self._seller is None:
            raise ValueError("seller_id is required")
        if not isinstance(sku, str) or not sku or sku.strip() in UNSAFE_SKUS:
            raise ValueError("refused seller SKU")
        path = f"{c.ITEMS_PATH}/{quote(self._seller, safe='')}/{quote(sku, safe='')}"
        query: dict[str, str] = {"marketplaceIds": self._marketplace_id}
        if method == "GET":
            query["includedData"] = included
        if preview:
            query["mode"] = PREVIEW_MODE
        raw = f"{path}?{urlencode(query, safe='')}"
        return _Route(
            operation,
            method,
            PATH_TEMPLATE,
            self._endpoint + raw,
            raw.encode("ascii"),
            method != "GET" and not preview,
            ITEM_DENIED,
        )

    def _ptd_route(self, operation: str, product_type: str, query: Mapping[str, str]) -> _Route:
        if operation not in c.PTD_OPERATIONS:
            raise ValueError("unknown PTD operation")
        if not isinstance(product_type, str) or not PRODUCT_TYPE_RE.fullmatch(product_type):
            raise ValueError("refused product type")
        raw = f"{c.PTD_PATH}/{product_type}?{urlencode(dict(query), safe='')}"
        return _Route(
            operation,
            "GET",
            PTD_PATH_TEMPLATE,
            self._endpoint + raw,
            raw.encode("ascii"),
            False,
            PTD_DENIED,
        )

    def _request(self, route: _Route, content: bytes | None, token: str) -> httpx.Request:
        headers = {"x-amz-access-token": token, "accept": "application/json"}
        if content is not None:
            headers["content-type"] = "application/json"
        request = self._http.build_request(
            route.method, route.url, content=content, headers=headers
        )
        if request.url.raw_path != route.raw_path:  # C16: no dot segment or re-encoding
            raise ValueError("request path differs from the SP-API template")
        return request

    async def _read(self, response: httpx.Response, cap: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():  # decoded: the cap holds for gzip too
            size += len(chunk)
            if size > cap:
                raise _TooLarge
            chunks.append(chunk)
        return b"".join(chunks)

    def _log(self, route: _Route, started: float, status: int | None, **extra: Any) -> None:
        log.info(
            "marketplace.call",
            marketplace="amazon",
            operation=route.operation,
            method=route.method,
            path=route.path_template,
            duration_ms=round((self._clock() - started) * 1000, 1),
            status=status,
            **extra,
        )

    def _unknown(self, write: bool, message: str) -> AdapterError:
        if write:
            return MarketplaceAmbiguous(failure(ErrorCode.MARKETPLACE_UNCONFIRMED, message))
        return MarketplaceUnavailable(failure(ErrorCode.MARKETPLACE_UNAVAILABLE, message))

    def _pin_report_body(self, body: Mapping[str, Any] | None) -> None:
        """v2-1 T5 (AC2(d)): a createReport body is exactly `{reportType, marketplaceIds}`, the
        type allowed and this one marketplace. Checked before the switch is read."""
        if (
            not isinstance(body, Mapping)
            or set(body) != {"reportType", "marketplaceIds"}
            or body["reportType"] not in c.ALLOWED_REPORT_TYPES
            or body["marketplaceIds"] != [self._marketplace_id]
        ):
            raise ValueError("refused report request")

    def _refuse_paused_write(self, route: _Route, body: Mapping[str, Any] | None = None) -> None:
        """The kill switch, at the one door every request passes. Default deny: anything but a
        GET or an allow-listed POST read is a write (a preview included) and is refused while
        publishing to Amazon is paused. The createReport body pin runs first, switch on or off."""
        if route.operation == "report_create":
            self._pin_report_body(body)
        if is_allowed_read(route) or publish_enabled(Marketplace.AMAZON, get_settings()):
            return
        log.warning(
            "marketplace.write_refused",
            marketplace="amazon",
            operation=route.operation,
            method=route.method,
            path=route.path_template,
            reason="publishing_paused",
        )
        raise PublishingPaused(publishing_paused_report(Marketplace.AMAZON))

    async def _call(self, route: _Route, body: Mapping[str, Any] | None) -> SpApiResponse:
        # the route was built (and refused) before the limiter or the token is touched
        self._refuse_paused_write(route, body)
        content = None
        if body is not None:
            content = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        write = route.write
        retries = 0
        throttled = 0.0  # seconds slept on 429s for this request (THROTTLE_BUDGET_S)
        attempt = 0
        while True:
            attempt += 1
            with adapter_call_span(
                "amazon", route.operation, route.method, route.path_template
            ) as span:
                await self._limiter.acquire(route.operation)
                secret = await self._tokens.get()
                self._remember(secret)
                request = self._request(route, content, secret.get_secret_value())
                del secret
                started = self._clock()
                try:
                    response = await self._http.send(request, stream=True)
                except _BEFORE_SEND as exc:
                    self._log(route, started, None, attempt=attempt, error=type(exc).__name__)
                    raise MarketplaceUnavailable(
                        failure(ErrorCode.MARKETPLACE_UNAVAILABLE, "Amazon could not be reached.")
                    ) from None
                except httpx.HTTPError as exc:
                    self._log(route, started, None, attempt=attempt, error=type(exc).__name__)
                    raise self._unknown(
                        write, "Amazon did not answer the request in time."
                    ) from None
                asked = _request_number(response)
                try:
                    raw = await self._read(response, route.max_body or self._max_body)
                except _TooLarge:
                    self._log(
                        route,
                        started,
                        response.status_code,
                        attempt=attempt,
                        amazon_request_id=asked,
                    )
                    if write:
                        raise self._unknown(
                            True, "Amazon answered with an oversized reply."
                        ) from None
                    raise ReplyTooLarge(
                        failure(
                            ErrorCode.MARKETPLACE_UNAVAILABLE,
                            "Amazon answered with an oversized reply.",
                        )
                    ) from None
                except httpx.HTTPError as exc:
                    self._log(
                        route,
                        started,
                        response.status_code,
                        attempt=attempt,
                        amazon_request_id=asked,
                        error=type(exc).__name__,
                    )
                    raise self._unknown(write, "Amazon's reply was cut off.") from None
                finally:
                    await response.aclose()
                status = response.status_code
                span.status(status)
                parsed: Any = None
                parsed_ok = True
                try:
                    parsed = _parse_json(raw, decimal=route.decimal_json) if raw else {}
                except (ValueError, RecursionError):  # a deeply nested body is unreadable too
                    parsed_ok = False
                codes, fields = _issue_names(parsed)
                self._log(
                    route,
                    started,
                    status,
                    attempt=attempt,
                    rate_limit=response.headers.get("x-amzn-RateLimit-Limit"),
                    amazon_request_id=asked,
                    issue_code=codes[0] if codes else None,
                    issue_codes=codes,
                    issue_fields=fields,
                )
                if status == 429:
                    wait = (
                        None
                        if retries >= MAX_RETRIES_429
                        else _throttle_delay(
                            retries, self._rng, response.headers.get(RETRY_AFTER_HEADER), throttled
                        )
                    )
                    if wait is None:
                        raise RateLimited(
                            failure(ErrorCode.RATE_LIMITED, "Amazon throttled the request.")
                        )
                    await self._sleep(wait)
                    throttled += wait
                    retries += 1
                    continue
                if status in (401, 403):
                    if not self._refreshed:
                        self._refreshed = True
                        await self._tokens.refresh()
                        continue
                    if status == 401:
                        raise AuthExpired(
                            failure(ErrorCode.AUTH_EXPIRED, "Amazon refused the account's token.")
                        )
                    raise PermissionDenied(
                        failure(ErrorCode.ACCOUNT_PERMISSION_DENIED, route.denied_message)
                    )
                if 300 <= status < 400:
                    raise self._unknown(write, "Amazon answered with a redirect.")
                if status >= 500:
                    raise self._unknown(write, "Amazon answered with a server error.")
                if not parsed_ok:
                    raise self._unknown(write, "Amazon answered with a body that is not JSON.")
                return SpApiResponse(
                    status=status, json=parsed, headers=dict(response.headers), raw=raw
                )
