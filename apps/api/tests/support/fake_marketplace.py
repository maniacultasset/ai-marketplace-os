"""The local fake marketplace (S15; RULES.md:128 stand-ins): an OAuth consent page and token
endpoint for Amazon (Login with Amazon) and Flipkart, so the connect flow runs end to end with no
real credentials and no network.

The app never imports this module and it is not in the image (`tests/` is not copied). Tests mount
it in process (`httpx.ASGITransport(build_fake(config))`); `make fake-marketplace` serves it on
127.0.0.1 for the e2e script.

- `GET /{mkt}/authorize`: one exact parameter set per marketplace (the real shapes are confirmed
  with the marketplaces at DW9). Amazon: `application_id`, `redirect_uri`, `state` (no PKCE).
  Flipkart: `client_id`, `redirect_uri`, `response_type=code`, `state`, `code_challenge`,
  `code_challenge_method=S256`. Two control parameters ride along: `seller=` picks the seller,
  `deny=1` answers `error=access_denied`. Any other or missing parameter is 400. It 302s to the
  redirect URI with a single-use code bound to that redirect URI, the seller and the challenge.
  Amazon calls back with `spapi_oauth_code`, `selling_partner_id` and `state`; Flipkart with
  `code` and `state`.
- `POST /{mkt}/token`, form-encoded: `authorization_code` checks the client credentials, the
  redirect URI, the single-use code and (Flipkart) the PKCE verifier; Amazon refuses a
  `code_verifier`. `refresh_token` returns a new access token and the same refresh token (as LWA).
  Token values carry the canary `CANARYzq9-<16 hex>`, which no log, body or row may ever hold.
- `POST /__control` (JSON): `next_refresh` (`ok|invalid_grant|server_error|timeout`),
  `next_exchange` (`ok|invalid_grant|server_error`), `next_exchange_seller`, `expires_in`. Each
  `next_*` applies once. `GET /healthz`.

SP-API Listings Items 2021-08-01 (S20 T9; the shapes are believed from the public docs and
confirmed at DW1): `PUT|PATCH|GET /listings/2021-08-01/items/{sellerId}/{sku}?marketplaceIds=`.
- `x-amz-access-token` must be a token this fake issued (an LWA grant or `issue_token`); any
  other is 403 `Unauthorized`.
- PUT stores the item per (seller, sku) and answers `{sku, status, submissionId, issues}`: an
  attribute with an ERROR issue is not stored; when every sent attribute is rejected, or the SKU
  is marked invalid, the status is `INVALID` and nothing is stored. PATCH applies `replace` ops
  to the named attributes only (404 for an unknown SKU). GET answers `summaries[{marketplaceId,
  asin, status}]`, the stored attributes and the last issues, or 404.
- `/__control` also takes: `spapi_issues {sku: [issue]}` (once per SKU), `spapi_reject
  {attribute: [code, message]}` (every SKU), `spapi_invalid [sku]`, `spapi_429 n`,
  `spapi_after_write {sku: status}` (apply, then answer that status, once), `spapi_auth
  {mode: expired|denied, times}` (expired -> 401, denied -> 403), `spapi_summary {sku:
  BUYABLE|DISCOVERABLE}`, `spapi_body redirect|oversize|html` (the next SP-API answer, once).
- `GET /__calls`: every SP-API call (method, path, time, body sha256; v2-1: the item route's raw
  `query` too; the item route's PUT and PATCH also keep the request `body` as text, so an e2e can
  name the attributes a write sent).
- V1 hardening #11 (the seller check of a connect): a token from an LWA grant acts only for its
  own seller, so an SP-API call under another `sellerId` is 403 `Unauthorized` (a callback whose
  `selling_partner_id` was swapped, or `next_exchange_seller`, which grants another seller).
  `/__control spapi_bad_seller [sellerId]` makes every call under those ids 400 `InvalidInput`.
- S26 (failure injection): `spapi_body` also takes `malformed_json` (a truncated JSON reply) and
  `extra_field` (the real reply plus `"unexpected": 1`); `spapi_drop_after_write [sku]` stores the
  write, then drops the connection (`httpx.RemoteProtocolError` in process: no reply at all);
  `next_refresh` also takes `malformed`, `oversize` and `extra_field`, each reply embedding the
  `canary` string the control call passes (so a test can prove it is never echoed).
- Audit JOBS-3: `spapi_body odd_shape` applies the write, then answers its real reply with
  `"issues": 3` (valid JSON the adapter cannot read).
- S21 (CP15): `spapi_get {sku: buyable|discoverable|inactive|rejected|gone|no_summary|no_asin}` sets
  what a GET of the SKU reads until changed (gone = 404; SI9: `no_summary` answers `summaries: []`,
  no product page yet; `no_asin` a summary with no `asin` and an empty status); `POST /__control/reset {"prefix": "<sku prefix>"}` forgets
  the items, issues, GET states and calls of SKUs with that prefix (an e2e run cleans up after
  itself without touching another run's SKUs).
- SI11 (T4): a PUT with `mode=VALIDATION_PREVIEW` is the dry run: it never stores, answers
  `{sku, status: VALID|INVALID, issues}` and counts `state.spapi_preview_calls`; any other `mode`
  (or a `mode` on PATCH) is 400. `/__control spapi_preview_reply {sku: "ACCEPTED"}` (once) makes
  the next preview of the SKU answer that status (the "it may have stored it" fault).
  `/__control spapi_scenario {sku: name}` (sticky) decides issues from the value actually sent,
  so a fixed resend passes and an unchanged one fails again (`SCENARIOS`): `enum_fold` (`color`
  outside Red/Blue), `size_alias` (`size` outside S/M/L/XL/2XL), `missing_derivable` (no
  `department`), `locked_attribute` (`item_type_keyword` on a stored SKU), `title_too_long`
  (`item_name` over 150), `identifier_invalid` (a barcode with separators), `image_main` (the
  first main image ever sent), `brand_gating` (every write, never clears), `unknown_code` (code
  77777, no category), `async_after_accept` (the write is accepted; the GETs carry the
  `enum_fold` issue until a resend fixes it), `recurring` (the `color` issue after any resend).
  A GET of a scenario SKU answers BUYABLE once no scenario issue remains. The reset by prefix
  clears scenarios, preview replies and the first-image memory too.
- v2-1 T12 (the listing snapshot read): a GET whose `includedData` names `offers` adds
  `offers: [{marketplaceId, offerType: "B2C", price: {currencyCode: "INR", amount}}]`, the amount
  from `/__control spapi_offer {sku: "499.00"}` (sticky), else from the stored
  `purchasable_offer` `our_price` (none stored: `[]`); a GET without it has no `offers` key, as
  today. A GET that names `fulfillmentAvailability` adds the channels of `/__control spapi_stock
  {sku: [5, null]}` (sticky; null: a channel with no quantity). `/__control spapi_shown
  {sku: {title, image}}` (sticky) adds `itemName` and `mainImage` to the summary: what Amazon shows
  a buyer, beside the seller's own attributes (none set: neither key, as today). `/__control
  spapi_edit {sku: {attribute: text|null}}` changes a stored item once, as a change made outside
  Kuinn: the text of that attribute is another one (null: the attribute is gone) until the next
  write of it. An item that is not stored stays unknown. `/__control spapi_price {sku: {our_price,
  mrp}}` changes the stored offer once in the same way: the named amounts are other ones until the
  next write of the offer. `/__control spapi_enforcement {sku: {action, exemption}}` (sticky) adds an issue with
  `enforcements: {actions: [{action}], exemption: {status}}` (no `exemption`: the key is left out).
  `expiry_date` beside it adds `expiryDate`. AMAZON: the three statuses, and a date that is not
  required (getListingsItem reference, `IssueExemption`). GUESS: the status Amazon shows once that
  date is past.
  `spapi_get {sku: buyable_only}` answers `[BUYABLE]` with no `DISCOVERABLE`. The reset by prefix
  clears both knobs.
- v2-1 T12 (rest): `GET /listings/2021-08-01/items/{seller}` (searchListingsItems) needs
  `identifiersType=SKU`, 1-20 `identifiers` and `pageSize` <= 20 (else 400), and answers
  `{numberOfResults, items: [{sku, summaries, attributes, issues, offers}]}` for stored SKUs (as
  their snapshot GET reads) and the scripted catalog rows, leaving unknown SKUs out.
  `/__control spapi_search_oversize [sku]` (or `{sku: bytes}`) pads those SKUs' attributes (by
  default 300 KiB, so a padded page of 20 passes 4 MiB and one of 10 fits);
  `spapi_search_paginate n` pages the search at n items (`nextToken` `p<offset>`). The Catalog
  Items route also takes `keywords` (XOR `identifiers`, else 400; `classificationIds` only with
  keywords), answering `spapi_catalog_keywords {keyword: [items]}` (`nextToken` `k<offset>`); an
  item's `relationships`, `attributes` and `images` only when `includedData` names them.
  `catalog_attributes` and `catalog_images` build the last two as Amazon gives them.
- v2-1 T13 (Reports 2021-06-30): `POST /reports/2021-06-30/reports` needs a known `reportType`
  and one marketplace id (body sha256 in `/__calls`), and answers 202 `{reportId}` (sequential
  digits). `GET .../reports/{id}` walks the states scripted by `/__control spapi_report {states:
  [...]}` (default `["DONE"]`), one per call, naming `reportDocumentId` once DONE.
  `spapi_report {"states": [...], "id": text}` names the next reports. AMAZON (the reference page
  of createReport): every sample id has letters (`ID323`), the schema says only "string".
  `GET .../documents/{docId}` answers `{reportDocumentId, url, compressionAlgorithm?}`, the url
  `<base>/__report_docs/<token>?X-Amz-Signature=<canary>`, `<base>` being
  `FakeConfig.report_doc_base` or the request's own origin. `GET /__report_docs/{token}` answers
  400 when `x-amz-access-token` is sent, 403 past `spapi_report_expire_after n` downloads, and
  serves the merchant-listings TSV (BOM, English headers) from `spapi_catalog_listings {rows:
  [{sku, asin, status, item_name, price}], gzip, pad_to, coding, content_type, cut_empty}`.
  AMAZON (the page "Report Type Values: Inventory"): this report is a tab-delimited file that
  starts with a UTF-8 BOM, the default here. AMAZON (the page "Retrieve a Report"): the download
  names its character set in `content-type`. GUESS: that a file comes in another coding
  (`coding` writes the bytes, `content_type` is the header sent, and they may disagree), that a
  row's empty last cells are cut (`cut_empty`), and a price such as `499.0000`. The listings search reads the same
  rows (product type `SHIRT`, `item_name`; a row's optional `bullets` list and `description`
  become `bullet_point` and `product_description`, so an imported row can be brought into
  Kuinn). `spapi_report_body gzip_bomb|corrupt_gzip|redirect|content_encoding` is a one-shot
  download fault.
- One store: `/__control spapi_one_store true` (sticky; off by default) also makes each
  `spapi_catalog_listings` row one item of the seller that GET, PUT and PATCH see. AMAZON (the
  reference pages): getListingsItem "returns details about a listings item for a selling partner",
  putListingsItem "creates a new or fully updates an existing listings item". `spapi_deleted [sku]`
  (sticky): the seller deleted the item; it is stored again only by a PUT. AMAZON (the page of
  getListingsItem): a read of an unknown item is 404. `spapi_unknown_change 404|400|invalid|accepted`
  (sticky) is what a PATCH of an unknown SKU answers; no item is ever made. GUESS: the page of
  patchListingsItem does not say it, so nothing may rest on one of these answers.
- `FakeConfig.enforce_quotas` gives each SP-API read op a token bucket at Amazon's published rate
  and burst (`QUOTAS`, on `FakeConfig.clock`), answering 429 when it is empty.
- SI13 (T2): more `spapi_scenario` names. Read side: `wrong_product_type` (a GET's
  `summaries[0].productType` is `PANTS`, whatever was sent), `reassign_burst` (a GET carries three
  90220 MISSING_ATTRIBUTE issues once the SKU is stored). Write side: `category_code` (writes
  answer 4000003 while the product type is the first one sent), `child_missing_axis` (a write
  without `size_name` answers 90220 naming it; cleared once sent).
  Catalog Items 2022-04-01 `GET /catalog/2022-04-01/items` (`identifiers`, `identifiersType`,
  `marketplaceIds`, `includedData`) answers `{numberOfResults, items: [{asin, summaries: [{brand,
  itemName, productType, marketplaceId}], identifiers}]}`; Listings Restrictions 2021-08-01
  `GET /listings/2021-08-01/restrictions` (`asin`, `sellerId`, `marketplaceIds`, `conditionType`)
  answers `{restrictions: [{marketplaceId, conditionType, reasons: [{reasonCode, message, links}]}]}`.
  `/__control spapi_catalog {ean: {"scenario": name, "brand": "<the seller's brand>",
  "restriction": name}}` (sticky) scripts them: `other_brand_ean` (brand `Acme Traders`),
  `similar_brand_ean` (`<brand> Co`), `same_brand_ean` (`<brand>`), `no_brand_ean` (no brand),
  `catalog_5xx`; `"copies": "<n>"` files the EAN under n ASINs. Search pages as Amazon does
  (`pageSize` default 10, max 20; `pagination.nextToken`, sent back as `pageToken`);
  `spapi_catalog_page_5xx: true` fails every page after the first. Restriction `brand_restricted` (APPROVAL_REQUIRED with a Seller Central https
  link), `brand_restricted_bad_link` (an `http://` link), `restrictions_5xx`. An unscripted EAN has
  no match and an unscripted ASIN no restriction. Both are recorded in `/__calls`.
- v2-6 W3CA-21 (the competitor reads): Catalog Items 2022-04-01 `GET
  /catalog/2022-04-01/items/{asin}` (getCatalogItem; `marketplaceIds` required) answers the item
  scripted by `/__control spapi_catalog_item {asin: item}` (sticky), else 404 `NotFound`; a bad
  ASIN is 400. Product Pricing v0 `GET /products/pricing/v0/competitivePrice`
  (getCompetitivePricing) needs `MarketplaceId`, `ItemType=Asin` and 1-20 ASINs in `Asins`
  (else 400) and answers `{payload: [Price]}`, one per ASIN: a New Buy Box entry
  (`CompetitivePriceId` "1") whose `ListingPrice.Amount` is the scripted amount written as raw
  JSON number text (so `499.50` is on the wire), from `/__control spapi_pricing {asin: {amount,
  currency, status, condition}}` (sticky; `condition` is `New` by default. AMAZON, the reference
  page of getCompetitivePricing: its text says "New", every sample shows `new`); an unscripted ASIN has no competitive price. Each entry carries
  a fake `sellerId` and `belongsToRequester`, so a test can prove they never reach a DTO.
  `GET /products/pricing/v0/items/{asin}/offers` (getItemOffers; `MarketplaceId` and
  `ItemCondition` required, else 400) answers `{payload}` as scripted by `/__control
  spapi_item_offers {asin: payload}` (sticky), else one with an empty `Summary` and no offer.
  `/__control spapi_market_fail {op: mode}` (op `catalog_facts_search`: the keyword search, only
  when it asks for `attributes`, a guess at a real refusal; `catalog_item_get`, `pricing_competitive_get` or
  `pricing_item_offers_get`; sticky, or `{mode, times}` for the next n calls): `403`
  (`Unauthorized`), `429` (`QuotaExceeded` with `Retry-After: 1`), `500` (`InternalFailure`),
  `client_error` (pricing: every item's `status` is `ClientError`; catalog: 400
  `InvalidInput`), `oversize` (`catalog_facts_search`: more than 4 MiB), `non_inr` (pricing: every amount in USD). `POST /__control/reset
  {"market": true}` clears all four knobs. The reads are recorded in `/__calls` and have
  quota buckets (`QUOTAS`: 2/s burst 2, and 0.5/s burst 1 for each pricing read).
- The Amazon connection check: Sellers v1 `GET /sellers/v1/marketplaceParticipations` (no query)
  answers `{payload: [{marketplace: {id, countryCode, name, ...}, participation:
  {isParticipating, hasSuspendedListings}, storeName}]}` for the token's seller, with the
  `x-amzn-RateLimit-Limit` header Amazon sends. `/__control spapi_participations` (sticky):
  `participating` (the default: Amazon.in), `suspended` (Amazon.in with suspended listings),
  `not_participating` (Amazon.in, `isParticipating: false`), `other_only` (Amazon.ae only),
  `bare_list` (Amazon.in, the list without `payload`. AMAZON, the reference page of
  getMarketplaceParticipations: its example is the bare list, its schema and sandbox reply have
  `payload`; which one a real answer has is a GUESS).

Flipkart Seller API listings v3 (S22 T9; believed, DW1) under `/flipkart/sellers`:
`POST /listings/v3` (create, a batch), `POST /listings/v3/update` (named attributes only) and
`GET /listings/v3/{sku,sku,...}`. The `Authorization: Bearer` token must be one this fake issued
(an OAuth grant or `issue_token`), else 401. Items are stored per (seller, sku); an attribute with
an ERROR is not stored, and a SKU whose every attribute is refused, or that is marked rejected,
is `FAILURE` and stores nothing. Answers `{request_id, results: [{sku, status, errors}]}`; an
update of an unknown SKU is `FAILURE` with `LISTING_NOT_FOUND`. GET lists the stored SKUs only.
- `/__control` also takes: `fk_errors {sku: {attribute: code}}` (once per SKU),
  `fk_warnings {sku: {attribute: code}}` (once), `fk_reject_attribute {attribute: [code, text]}`
  (every SKU), `fk_attribute_errors {sku: [issue]}` (the reply's `attribute_errors`, once per
  SKU, stored for the read too), `fk_reject [sku]`, `fk_429 n`, `fk_after_write status` (apply, then answer that
  status, once), `fk_auth {mode: expired|denied, times}`, `fk_state {sku: ACTIVE|INACTIVE}`,
  `fk_body redirect|oversize|html` (once), `reset_calls`.
- `GET /__calls?marketplace=flipkart|amazon`: `{count, calls}` of that marketplace only.

Product Type Definitions 2020-09-01 (DW2 T7; hand-written fixtures in `tests/fixtures/amazon_ptd`):
`GET /definitions/2020-09-01/productTypes/{productType}?marketplaceIds=&requirements=&locale=`.
- The same token check as the Listings route (403 `Unauthorized`). `marketplaceIds=ATVPDKIKX0DER`
  (US) is 403, as the sandbox answers. An unknown product type is 404.
- The envelope is the fixture's, with `schema.link.resource` set to a pre-signed-looking
  `https://ptd-schemas.fake.amazonaws.com/__ptd_schema/<token>?X-Amz-...` and `schema.checksum`
  = base64(md5) of the bytes that link serves. Tests route that host to this app (the client
  connects to a checked address with the host in `Host`; the ASGI transport ignores both).
- `GET /__ptd_schema/{token}` serves those bytes; it needs no token (a pre-signed link).
- `/__control` `ptd`: `{"schema": "<fixture name>"}` (sticky: the fixture served for every
  product type), `"status": [429, 500, ...]` (one answer per PTD GET, consumed), and the one-shot
  switches `bad_checksum`, `hex_checksum` (AMAZON, the reference page of
  getDefinitionsProductType: its text says "Base64 MD5", its samples show 32 hex digits; which one
  a real answer has is a GUESS), `deny` (403), `not_enforced`, `external_ref` (the served schema gains
  an external `$ref`), `oversize` (the link serves 16 MiB + 1 bytes), `redirect_link` (the link
  answers 302). `POST /__control/reset {"ptd": true}` clears them.
- `/__calls` records each PTD and link call with the request's header names only.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import gzip
import hashlib
import json
import re
import secrets
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

try:  # the script form (`python apps/api/tests/support/fake_marketplace.py`) has no package
    from tests.support.fake_google import FakeGoogleConfig, build_fake_google
except ModuleNotFoundError:  # pragma: no cover - the e2e server
    from fake_google import (  # type: ignore[no-redef,import-not-found]
        FakeGoogleConfig,
        build_fake_google,
    )

CANARY: Final = "CANARYzq9"
CONTROL_PARAMS: Final = frozenset({"seller", "deny"})
AMAZON_PARAMS: Final = frozenset({"application_id", "redirect_uri", "state"})
FLIPKART_PARAMS: Final = frozenset(
    {
        "client_id",
        "redirect_uri",
        "response_type",
        "state",
        "code_challenge",
        "code_challenge_method",
    }
)


@dataclass(frozen=True)
class FakeApp:
    client_id: str
    client_secret: str
    redirect_uri: str


@dataclass(frozen=True)
class FakeConfig:
    """The credentials the fake accepts. The defaults are the `.env.example` placeholders and the
    frozen local redirect URIs (CANON.md:37-38)."""

    amazon: FakeApp = FakeApp(
        "amzn1.application-oa2-client.REPLACE_ME",
        "REPLACE_ME",
        "http://localhost:8000/api/v1/marketplaces/amazon/callback",
    )
    flipkart: FakeApp = FakeApp(
        "REPLACE_ME",
        "REPLACE_ME",
        "http://localhost:8000/api/v1/marketplaces/flipkart/callback",
    )
    amazon_application_id: str = "amzn1.sp.solution.REPLACE_ME"
    # ADR-0020: the fake Google, mounted under /google
    google: FakeGoogleConfig = field(default_factory=FakeGoogleConfig)
    default_seller: str = "A1FAKESELLER"
    expires_in: int = 3600
    timeout_s: float = 15.0
    # v2-1 T13: the origin of a report document link (None: the request's own origin, so the
    # live fake serves a link the local download exception accepts), the clock of the quota
    # buckets, and whether each SP-API read op answers 429 past Amazon's published rate
    report_doc_base: str | None = None
    clock: Callable[[], float] = time.monotonic
    enforce_quotas: bool = False


@dataclass
class _Grant:
    marketplace: str
    redirect_uri: str
    seller: str
    challenge: str | None


@dataclass
class FakeState:
    codes: dict[str, _Grant] = field(default_factory=dict)
    refresh_tokens: dict[str, tuple[str, str]] = field(default_factory=dict)  # -> (mkt, seller)
    next_refresh: str = "ok"
    next_exchange: str = "ok"
    next_exchange_seller: str | None = None
    expires_in: int | None = None
    exchanges: int = 0
    refreshes: int = 0
    token_requests: list[dict[str, str]] = field(default_factory=list)
    # ---- SP-API (S20 T9) ----
    access_tokens: set[str] = field(default_factory=set)
    spapi_items: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    spapi_issues: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    spapi_reject: dict[str, tuple[str, str]] = field(default_factory=dict)
    spapi_invalid: set[str] = field(default_factory=set)
    spapi_429: int = 0
    spapi_request_ids: list[str] = field(default_factory=list)  # one per listings item call
    spapi_after_write: dict[str, int] = field(default_factory=dict)
    spapi_auth_mode: str | None = None
    spapi_auth_times: int = 0
    spapi_summary: dict[str, str] = field(default_factory=dict)
    spapi_body: str | None = None
    spapi_get: dict[str, str] = field(default_factory=dict)
    # ---- one store for every item of the seller, whoever made it ----
    spapi_one_store: bool = False
    spapi_deleted: set[str] = field(default_factory=set)
    spapi_unknown_change: str = "404"
    # ---- v2-1 T12: the snapshot read (offers and enforcements, both sticky) ----
    spapi_offer: dict[str, str] = field(default_factory=dict)
    spapi_stock: dict[str, list[Any]] = field(default_factory=dict)
    spapi_shown: dict[str, dict[str, Any]] = field(default_factory=dict)
    spapi_enforcement: dict[str, dict[str, str]] = field(default_factory=dict)
    # ---- SI11: the dry run and the scripted rejection scenarios ----
    spapi_preview_calls: int = 0
    spapi_preview_reply: dict[str, str] = field(default_factory=dict)
    spapi_scenario: dict[str, str] = field(default_factory=dict)
    spapi_first_main: dict[str, Any] = field(default_factory=dict)
    # ---- SI13: catalog search, restrictions, the first product type sent ----
    spapi_catalog: dict[str, dict[str, str]] = field(default_factory=dict)
    spapi_catalog_page_5xx: bool = False  # a request with a pageToken answers 500
    spapi_first_type: dict[str, str] = field(default_factory=dict)
    spapi_participations: str = "participating"  # the connection check (Sellers v1)
    # ---- v2-1 T12/T13: listings search, keyword search, reports, quotas ----
    spapi_search_oversize: dict[str, int] = field(default_factory=dict)  # sku -> pad bytes
    spapi_search_paginate: int | None = None  # page the listings search at this size
    spapi_catalog_keywords: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    spapi_report_states: list[str] = field(default_factory=lambda: ["DONE"])
    spapi_report_id: str | None = None  # the id createReport answers (default: a number)
    reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    report_docs: dict[str, dict[str, Any]] = field(default_factory=dict)  # doc id -> served doc
    report_served: dict[str, dict[str, Any]] = field(default_factory=dict)  # token -> doc
    spapi_catalog_listings: dict[str, Any] = field(default_factory=dict)
    spapi_report_expire_after: int | None = None
    report_downloads: int = 0
    spapi_report_body: str | None = None  # a one-shot download fault
    quota_buckets: dict[str, tuple[float, float]] = field(default_factory=dict)
    # ---- S26 failure injection ----
    spapi_drop_after_write: set[str] = field(default_factory=set)
    spapi_bad_seller: set[str] = field(default_factory=set)  # V1 hardening #11
    # ---- v2-6 W3CA-21: the competitor reads ----
    spapi_catalog_item: dict[str, dict[str, Any]] = field(default_factory=dict)
    spapi_pricing: dict[str, dict[str, str]] = field(default_factory=dict)
    spapi_item_offers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # op -> [mode, calls left] (None: sticky)
    spapi_market_fail: dict[str, list[Any]] = field(default_factory=dict)
    refresh_canary: str = "CANARYzq9-0000000000000000"
    calls: list[dict[str, Any]] = field(default_factory=list)
    submissions: int = 0
    # ---- Flipkart listings v3 (S22 T9) ----
    access_sellers: dict[str, str] = field(default_factory=dict)
    fk_items: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    fk_errors: dict[str, dict[str, str]] = field(default_factory=dict)
    fk_warnings: dict[str, dict[str, str]] = field(default_factory=dict)
    fk_reject_attribute: dict[str, tuple[str, str]] = field(default_factory=dict)
    fk_attribute_errors: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    fk_reject: set[str] = field(default_factory=set)
    fk_429: int = 0
    fk_after_write: int | None = None
    fk_auth_mode: str | None = None
    fk_auth_times: int = 0
    fk_state: dict[str, str] = field(default_factory=dict)
    fk_body: str | None = None
    fk_requests: int = 0
    # ---- Product Type Definitions (DW2 T7) ----
    ptd: dict[str, Any] = field(default_factory=dict)
    ptd_served: dict[str, bytes] = field(default_factory=dict)


def canary_token() -> str:
    return f"{CANARY}-{secrets.token_hex(8)}"


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _bad(reason: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status)


def build_fake(config: FakeConfig | None = None) -> Starlette:
    cfg = config or FakeConfig()
    state = FakeState()
    apps = {"amazon": cfg.amazon, "flipkart": cfg.flipkart}

    def _app(request: Request) -> tuple[str, FakeApp] | None:
        mkt = request.path_params["mkt"]
        return (mkt, apps[mkt]) if mkt in apps else None

    async def authorize(request: Request) -> Response:
        found = _app(request)
        if found is None:
            return _bad("unknown marketplace", 404)
        mkt, app = found
        params = request.query_params
        if len(params.keys()) != len(params.multi_items()):
            return _bad("repeated parameter")
        names = set(params.keys()) - CONTROL_PARAMS
        expected = AMAZON_PARAMS if mkt == "amazon" else FLIPKART_PARAMS
        if names != expected:
            return _bad("wrong parameter set")
        if params["redirect_uri"] != app.redirect_uri or not params["state"]:
            return _bad("redirect_uri mismatch")
        if mkt == "amazon":
            if params["application_id"] != cfg.amazon_application_id:
                return _bad("unknown application_id")
        else:
            if params["client_id"] != app.client_id or params["response_type"] != "code":
                return _bad("unknown client")
            if params["code_challenge_method"] != "S256" or len(params["code_challenge"]) != 43:
                return _bad("S256 PKCE required")
        if params.get("deny") == "1":
            query = {"error": "access_denied", "state": params["state"]}
            return RedirectResponse(f"{app.redirect_uri}?{urlencode(query)}", status_code=302)
        seller = params.get("seller", cfg.default_seller)
        code = f"code-{secrets.token_hex(12)}"
        challenge = params.get("code_challenge") if mkt == "flipkart" else None
        state.codes[code] = _Grant(mkt, app.redirect_uri, seller, challenge)
        if mkt == "amazon":
            query = {
                "spapi_oauth_code": code,
                "selling_partner_id": seller,
                "state": params["state"],
            }
        else:
            query = {"code": code, "state": params["state"]}
        return RedirectResponse(f"{app.redirect_uri}?{urlencode(query)}", status_code=302)

    def _tokens(mkt: str, seller: str, refresh: str | None = None) -> dict[str, Any]:
        expires_in = state.expires_in if state.expires_in is not None else cfg.expires_in
        refresh_token = refresh or canary_token()
        state.refresh_tokens[refresh_token] = (mkt, seller)
        access = canary_token()
        state.access_tokens.add(access)
        state.access_sellers[access] = seller
        body: dict[str, Any] = {
            "access_token": access,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "expires_in": expires_in,
            "scope": "sellingpartnerapi::listings" if mkt == "amazon" else "Seller_Api",
        }
        if mkt == "flipkart":
            body["seller_id"] = seller
        return body

    async def _exchange(mkt: str, app: FakeApp, form: dict[str, str]) -> Response:
        state.exchanges += 1
        outcome, state.next_exchange = state.next_exchange, "ok"
        if outcome == "server_error":
            return _bad("server_error", 500)
        grant = state.codes.pop(form.get("code", ""), None)
        if outcome == "invalid_grant" or grant is None or grant.marketplace != mkt:
            return _bad("invalid_grant")
        if form.get("redirect_uri") != grant.redirect_uri:
            return _bad("invalid_grant")
        verifier = form.get("code_verifier")
        if mkt == "amazon":
            if verifier is not None:
                return _bad("invalid_request")
        elif verifier is None or grant.challenge is None or s256(verifier) != grant.challenge:
            return _bad("invalid_grant")
        seller, state.next_exchange_seller = (
            state.next_exchange_seller or grant.seller,
            None,
        )
        return JSONResponse(_tokens(mkt, seller))

    async def _refresh(mkt: str, form: dict[str, str]) -> Response:
        state.refreshes += 1
        outcome, state.next_refresh = state.next_refresh, "ok"
        if outcome == "server_error":
            return _bad("server_error", 500)
        if outcome == "timeout":
            await asyncio.sleep(cfg.timeout_s)
        canary = state.refresh_canary
        if outcome == "malformed":
            return Response(
                f'{{"access_token": "{canary}", "token_ty', media_type="application/json"
            )
        if outcome == "oversize":
            pad = "x" * OVERSIZE_BYTES
            return JSONResponse({"access_token": canary, "token_type": "bearer", "pad": pad})
        known = state.refresh_tokens.get(form.get("refresh_token", ""))
        if outcome == "invalid_grant" or known is None or known[0] != mkt:
            return _bad("invalid_grant")
        body = _tokens(mkt, known[1], refresh=form["refresh_token"])
        if mkt == "flipkart":
            body.pop("seller_id", None)
        if outcome == "extra_field":
            body["unexpected"] = canary
        return JSONResponse(body)

    async def token(request: Request) -> Response:
        found = _app(request)
        if found is None:
            return _bad("unknown marketplace", 404)
        mkt, app = found
        if request.headers.get("content-type", "").split(";")[0] != (
            "application/x-www-form-urlencoded"
        ):
            return _bad("invalid_request")
        form = {k: str(v) for k, v in (await request.form()).items()}
        state.token_requests.append({"marketplace": mkt, **form})
        if form.get("client_id") != app.client_id or form.get("client_secret") != (
            app.client_secret
        ):
            return _bad("invalid_client", 401)
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            return await _exchange(mkt, app, form)
        if grant_type == "refresh_token":
            return await _refresh(mkt, form)
        return _bad("unsupported_grant_type")

    async def control(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, dict):
            return _bad("expected an object")
        if body.get("next_refresh") in REFRESH_OUTCOMES:
            state.next_refresh = body["next_refresh"]
        if isinstance(body.get("canary"), str):
            state.refresh_canary = body["canary"]
        if body.get("next_exchange") in ("ok", "invalid_grant", "server_error"):
            state.next_exchange = body["next_exchange"]
        if isinstance(body.get("next_exchange_seller"), str):
            state.next_exchange_seller = body["next_exchange_seller"]
        if "expires_in" in body:
            state.expires_in = body["expires_in"]
        _spapi_control(state, body)
        _v2_read_control(state, body)
        _flipkart_control(state, body)
        _ptd_control(state, body)
        _market_control(state, body)
        return JSONResponse({"ok": True})

    async def reset(request: Request) -> Response:
        body = await request.json()
        if isinstance(body, dict) and body.get("ptd") is True:
            state.ptd.clear()
            state.ptd_served.clear()
            return JSONResponse({"reset": "ptd"})
        if isinstance(body, dict) and body.get("market") is True:
            state.spapi_catalog_item.clear()
            state.spapi_pricing.clear()
            state.spapi_item_offers.clear()
            state.spapi_market_fail.clear()
            return JSONResponse({"reset": "market"})
        if not isinstance(body, dict) or not isinstance(body.get("prefix"), str):
            return _bad("expected {prefix}")
        return JSONResponse({"reset": reset_prefix(state, body["prefix"])})

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def restrictions(request: Request) -> Response:
        return _restrictions(state, request)

    async def participations(request: Request) -> Response:
        return _participations(state, request)

    async def calls(request: Request) -> Response:
        marketplace = request.query_params.get("marketplace")
        if marketplace is None:
            return JSONResponse(state.calls)
        picked = [c for c in state.calls if c.get("marketplace", "amazon") == marketplace]
        return JSONResponse({"count": len(picked), "calls": picked})

    async def flipkart(request: Request) -> Response:
        return await _flipkart(state, request)

    async def ptd_get(request: Request) -> Response:
        return _ptd_get(state, request)

    async def ptd_schema(request: Request) -> Response:
        return _ptd_schema(state, request)

    def _limited(op: str) -> Response | None:
        return _quota(state, cfg, op)

    async def spapi_quota(request: Request) -> Response:
        if request.method == "GET" and (refused := _limited("get")) is not None:
            return refused
        reply = await _spapi(state, request)
        # Amazon answers every call with its own request number, the one its support asks for
        state.spapi_request_ids.append(str(uuid.uuid4()))
        reply.headers["x-amzn-RequestId"] = state.spapi_request_ids[-1]
        return reply

    async def listings_search(request: Request) -> Response:
        return _limited("listings_search") or _listings_search(state, request)

    async def catalog_quota(request: Request) -> Response:
        keywords = "keywords" in request.query_params
        if keywords and (refused := _limited("catalog_keyword_search")) is not None:
            return refused
        return _catalog_search(state, request)

    async def report_create(request: Request) -> Response:
        return _limited("report_create") or await _report_create(state, request)

    async def report_get(request: Request) -> Response:
        return _limited("report_get") or _report_get(state, request)

    async def report_document(request: Request) -> Response:
        base = cfg.report_doc_base or f"{request.url.scheme}://{request.url.netloc}"
        return _limited("report_document_get") or _report_document(state, request, base)

    async def report_download(request: Request) -> Response:
        return _report_download(state, request)

    async def catalog_item(request: Request) -> Response:
        _record(state, request)
        return _limited("catalog_item_get") or _catalog_item_get(state, request)

    async def competitive_price(request: Request) -> Response:
        _record(state, request)
        return _limited("pricing_competitive_get") or _competitive_price(state, request)

    async def item_offers(request: Request) -> Response:
        _record(state, request)
        return _limited("pricing_item_offers_get") or _item_offers(state, request)

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Mount("/google", app=build_fake_google(cfg.google)),
            Route("/__control", control, methods=["POST"]),
            Route("/__control/reset", reset, methods=["POST"]),
            Route("/__calls", calls, methods=["GET"]),
            Route(CATALOG_ROUTE, catalog_quota, methods=["GET"]),
            Route(CATALOG_ITEM_ROUTE, catalog_item, methods=["GET"]),
            Route(COMPETITIVE_PRICE_ROUTE, competitive_price, methods=["GET"]),
            Route(ITEM_OFFERS_ROUTE, item_offers, methods=["GET"]),
            Route(RESTRICTIONS_ROUTE, restrictions, methods=["GET"]),
            Route(PARTICIPATIONS_ROUTE, participations, methods=["GET"]),
            Route(LISTINGS_SEARCH_ROUTE, listings_search, methods=["GET"]),
            Route(REPORTS_ROUTE, report_create, methods=["POST"]),
            Route(REPORT_ROUTE, report_get, methods=["GET"]),
            Route(REPORT_DOCUMENT_ROUTE, report_document, methods=["GET"]),
            Route(REPORT_DOWNLOAD_ROUTE, report_download, methods=["GET"]),
            Route(SPAPI_ROUTE, spapi_quota, methods=["GET", "PUT", "PATCH"]),
            Route(PTD_GET_ROUTE, ptd_get, methods=["GET"]),
            Route(PTD_SCHEMA_ROUTE, ptd_schema, methods=["GET"]),
            Route(FK_CREATE_ROUTE, flipkart, methods=["POST"]),
            Route(FK_UPDATE_ROUTE, flipkart, methods=["POST"]),
            Route(FK_GET_ROUTE, flipkart, methods=["GET"]),
            Route("/{mkt}/authorize", authorize, methods=["GET"]),
            Route("/{mkt}/token", token, methods=["POST"]),
        ]
    )
    app.state.fake = state
    app.state.config = cfg
    return app


# ---- SP-API Listings Items (S20 T9) ----

SPAPI_ROUTE: Final = "/listings/2021-08-01/items/{seller}/{sku:path}"
OVERSIZE_BYTES: Final = 2 * 1024 * 1024
REFRESH_OUTCOMES: Final = frozenset(
    {"ok", "invalid_grant", "server_error", "timeout", "malformed", "oversize", "extra_field"}
)
SPAPI_BODIES: Final = frozenset(
    {"redirect", "oversize", "html", "malformed_json", "extra_field", "odd_shape"}
)


def issue_token(app: Starlette) -> str:
    """A fresh access token the fake accepts (tests that skip the LWA flow)."""
    token = canary_token()
    app.state.fake.access_tokens.add(token)
    return token


def _spapi_control(state: FakeState, body: dict[str, Any]) -> None:
    if isinstance(body.get("spapi_issues"), dict):
        state.spapi_issues.update(body["spapi_issues"])
    if isinstance(body.get("spapi_reject"), dict):
        state.spapi_reject.update({k: (v[0], v[1]) for k, v in body["spapi_reject"].items()})
    if isinstance(body.get("spapi_invalid"), list):
        state.spapi_invalid |= set(body["spapi_invalid"])
    if isinstance(body.get("spapi_429"), int):
        state.spapi_429 = body["spapi_429"]
    if isinstance(body.get("spapi_after_write"), dict):
        state.spapi_after_write.update(body["spapi_after_write"])
    auth = body.get("spapi_auth")
    if isinstance(auth, dict) and auth.get("mode") in ("expired", "denied"):
        state.spapi_auth_mode, state.spapi_auth_times = auth["mode"], int(auth.get("times", 1))
    if isinstance(body.get("spapi_summary"), dict):
        state.spapi_summary.update(body["spapi_summary"])
    if body.get("spapi_body") in SPAPI_BODIES:
        state.spapi_body = body["spapi_body"]
    if isinstance(body.get("spapi_drop_after_write"), list):
        state.spapi_drop_after_write |= {str(sku) for sku in body["spapi_drop_after_write"]}
    gets = body.get("spapi_get")
    if isinstance(gets, dict):
        states = (
            "buyable",
            "discoverable",
            "inactive",
            "rejected",
            "gone",
            "no_summary",
            "no_asin",
            "buyable_only",
        )
        state.spapi_get.update({k: v for k, v in gets.items() if v in states})
    if isinstance(body.get("spapi_one_store"), bool):
        state.spapi_one_store = body["spapi_one_store"]
    if body.get("spapi_unknown_change") in ("404", "400", "invalid", "accepted"):
        state.spapi_unknown_change = body["spapi_unknown_change"]
    if isinstance(body.get("spapi_deleted"), list):
        state.spapi_deleted |= {str(sku) for sku in body["spapi_deleted"]}
        for key in [k for k in state.spapi_items if k[1] in state.spapi_deleted]:
            del state.spapi_items[key]
    offers = body.get("spapi_offer")
    if isinstance(offers, dict):
        state.spapi_offer.update({str(k): str(v) for k, v in offers.items()})
    stock = body.get("spapi_stock")
    if isinstance(stock, dict):
        state.spapi_stock.update({str(k): list(v) for k, v in stock.items() if isinstance(v, list)})
    shown = body.get("spapi_shown")
    if isinstance(shown, dict):
        state.spapi_shown.update({str(k): dict(v) for k, v in shown.items() if isinstance(v, dict)})
    edits = body.get("spapi_edit")
    if isinstance(edits, dict):
        _edit_items(state, edits)
    prices = body.get("spapi_price")
    if isinstance(prices, dict):
        _edit_offers(state, prices)
    enforcements = body.get("spapi_enforcement")
    if isinstance(enforcements, dict):
        state.spapi_enforcement.update(
            {
                str(k): {key: str(v[key]) for key in ENFORCEMENT_KEYS if key in v}
                for k, v in enforcements.items()
                if isinstance(v, dict) and isinstance(v.get("action"), str)
            }
        )
    if isinstance(body.get("spapi_bad_seller"), list):
        state.spapi_bad_seller.update(str(x) for x in body["spapi_bad_seller"])
    scenarios = body.get("spapi_scenario")
    if isinstance(scenarios, dict):
        state.spapi_scenario.update({k: v for k, v in scenarios.items() if v in SCENARIOS})
    catalog = body.get("spapi_catalog")
    if isinstance(catalog, dict):
        for ean, spec in catalog.items():
            if isinstance(spec, dict) and spec.get("scenario") in CATALOG_SCENARIOS:
                state.spapi_catalog[str(ean)] = {k: str(v) for k, v in spec.items()}
    if body.get("spapi_participations") in PARTICIPATION_SCENARIOS:
        state.spapi_participations = body["spapi_participations"]
    if isinstance(body.get("spapi_catalog_page_5xx"), bool):
        state.spapi_catalog_page_5xx = body["spapi_catalog_page_5xx"]
    replies = body.get("spapi_preview_reply")
    if isinstance(replies, dict):
        state.spapi_preview_reply.update({k: str(v) for k, v in replies.items()})


def _edit_items(state: FakeState, edits: dict[str, Any]) -> None:
    """Change stored items as someone else would: a text keeps the entry it is in."""
    for (_, sku), item in state.spapi_items.items():
        named = edits.get(sku)
        if not isinstance(named, dict):
            continue
        for name, text in named.items():
            if text is None:
                item["attributes"].pop(name, None)
                continue
            entry: dict[str, Any] = next(iter(item["attributes"].get(name) or []), {})
            item["attributes"][name] = [{**entry, "value": str(text)}]


def _edit_offers(state: FakeState, prices: dict[str, Any]) -> None:
    """Change the stored offer of items as someone else would: only the named amounts."""
    keys = {"our_price": "our_price", "mrp": "maximum_retail_price"}
    for (_, sku), item in state.spapi_items.items():
        named = prices.get(sku)
        if not isinstance(named, dict):
            continue
        offer: dict[str, Any] = copy.deepcopy(
            next(iter(item["attributes"].get("purchasable_offer") or []), {})
        )
        for name, key in keys.items():
            if name in named:
                offer[key] = [{"schedule": [{"value_with_tax": float(named[name])}]}]
        item["attributes"]["purchasable_offer"] = [offer]


def reset_prefix(state: FakeState, prefix: str) -> int:
    """Forget every SP-API item, issue, GET state and call of SKUs starting with `prefix`."""
    if not prefix:
        return 0
    gone = [key for key in state.spapi_items if key[1].startswith(prefix)]
    for key in gone:
        del state.spapi_items[key]
    state.spapi_deleted = {s for s in state.spapi_deleted if not s.startswith(prefix)}
    for table in (
        state.spapi_issues,
        state.spapi_get,
        state.spapi_summary,
        state.spapi_scenario,
        state.spapi_preview_reply,
        state.spapi_first_main,
        state.spapi_first_type,
        state.spapi_offer,
        state.spapi_stock,
        state.spapi_shown,
        state.spapi_enforcement,
    ):
        for sku in [s for s in table if s.startswith(prefix)]:
            del table[sku]
    state.calls = [c for c in state.calls if f"/{prefix}" not in c["path"]]
    return len(gone)


def _errors(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"errors": [{"code": code, "message": message}]}, status_code=status)


def _issues_for(
    state: FakeState,
    sku: str,
    attributes: dict[str, Any],
    *,
    stored: bool = False,
    preview: bool = False,
) -> list[dict[str, Any]]:
    issues = [] if preview else list(state.spapi_issues.pop(sku, []))
    scenario = state.spapi_scenario.get(sku)
    if scenario is not None:
        issues.extend(
            _scenario_write_issues(state, scenario, sku, attributes, stored=stored, preview=preview)
        )
    for name in sorted(attributes):
        if name in state.spapi_reject:
            code, message = state.spapi_reject[name]
            issues.append(
                {
                    "code": code,
                    "message": message,
                    "severity": "ERROR",
                    "attributeNames": [name],
                    "categories": ["INVALID_ATTRIBUTE"],
                }
            )
    return issues


def _rejected(issues: list[dict[str, Any]]) -> set[str]:
    return {
        name
        for issue in issues
        if issue.get("severity") == "ERROR"
        for name in issue.get("attributeNames", [])
    }


# ---- SI11: the dry run and the scripted rejection scenarios ----

PREVIEW_MODE: Final = "VALIDATION_PREVIEW"
EXTERNAL_ID: Final = "externally_assigned_product_identifier"
MAIN_IMAGE: Final = "main_product_image_locator"
AMAZON_COLOURS: Final = frozenset({"Red", "Blue"})
AMAZON_SIZES: Final = frozenset({"S", "M", "L", "XL", "2XL"})
MAX_TITLE: Final = 150
# name -> the issue it raises: the attribute (None: the whole item), the code and the category.
SCENARIOS: Final[dict[str, dict[str, Any]]] = {
    "enum_fold": {"attribute": "color", "code": "99300", "category": "INVALID_ATTRIBUTE"},
    "size_alias": {"attribute": "size", "code": "99300", "category": "INVALID_ATTRIBUTE"},
    "missing_derivable": {
        "attribute": "department",
        "code": "90220",
        "category": "MISSING_ATTRIBUTE",
    },
    "locked_attribute": {
        "attribute": "item_type_keyword",
        "code": "4005033",
        "category": "INVALID_ATTRIBUTE",
    },
    "title_too_long": {"attribute": "item_name", "code": "99301", "category": "INVALID_ATTRIBUTE"},
    "identifier_invalid": {
        "attribute": EXTERNAL_ID,
        "code": "99302",
        "category": "INVALID_ATTRIBUTE",
    },
    "image_main": {"attribute": MAIN_IMAGE, "code": "99310", "category": "INVALID_IMAGE"},
    "brand_gating": {"attribute": None, "code": "99320", "category": "QUALIFICATION_REQUIRED"},
    "unknown_code": {"attribute": None, "code": "77777", "category": None},
    "async_after_accept": {"attribute": "color", "code": "99300", "category": "INVALID_ATTRIBUTE"},
    "recurring": {"attribute": "color", "code": "99300", "category": "INVALID_ATTRIBUTE"},
    # SI13 (T2)
    "wrong_product_type": {"attribute": None, "code": None, "category": None},
    "reassign_burst": {"attribute": None, "code": "90220", "category": "MISSING_ATTRIBUTE"},
    "category_code": {"attribute": None, "code": "4000003", "category": "INVALID_ATTRIBUTE"},
    "child_missing_axis": {
        "attribute": "size_name",
        "code": "90220",
        "category": "MISSING_ATTRIBUTE",
    },
}
BURST_ATTRIBUTES: Final = ("fabric_type", "neck_style", "sleeve_type")
READ_PRODUCT_TYPE: Final = "PANTS"
SCENARIO_MESSAGES: Final[dict[str, str]] = {
    "enum_fold": "The value provided for 'color' is not one of the allowed values.",
    "size_alias": "The value provided for 'size' is not one of the allowed values.",
    "missing_derivable": "'department' is required but not supplied.",
    "locked_attribute": "The value for 'item_type_keyword' cannot be changed after creation.",
    "title_too_long": "The value for 'item_name' is longer than 150 characters.",
    "identifier_invalid": "The product identifier is not a valid barcode.",
    "image_main": "The main image does not meet the image requirements.",
    "brand_gating": "You need approval to list products of this brand.",
    "unknown_code": "Something unusual went wrong with this listing.",
    "async_after_accept": "The value provided for 'color' is not one of the allowed values.",
    "recurring": "The value provided for 'color' is not one of the allowed values.",
    "wrong_product_type": "",
    "reassign_burst": "'{attribute}' is required but not supplied.",
    "category_code": "The product type is not valid for this item.",
    "child_missing_axis": "'size_name' is required but not supplied.",
}


def _first(attributes: Mapping[str, Any], name: str, key: str = "value") -> Any:
    """The first value of an SP-API attribute list (`[{"value": ...}]`), or None."""
    values = attributes.get(name)
    if isinstance(values, list) and values and isinstance(values[0], dict):
        return values[0].get(key)
    return None


def _scenario_issue(name: str) -> dict[str, Any]:
    spec = SCENARIOS[name]
    issue: dict[str, Any] = {
        "code": spec["code"],
        "message": SCENARIO_MESSAGES[name],
        "severity": "ERROR",
        "attributeNames": [spec["attribute"]] if spec["attribute"] else [],
    }
    if spec["category"]:
        issue["categories"] = [spec["category"]]
    return issue


def _value_fails(name: str, attributes: Mapping[str, Any], first_main: Any) -> bool:
    """The value-based rule of `name` on the attributes an item holds (or a write sends)."""
    if name in ("enum_fold", "async_after_accept"):
        return "color" in attributes and _first(attributes, "color") not in AMAZON_COLOURS
    if name == "size_alias":
        return "size" in attributes and _first(attributes, "size") not in AMAZON_SIZES
    if name == "title_too_long":
        return len(str(_first(attributes, "item_name") or "")) > MAX_TITLE
    if name == "identifier_invalid":
        value = str(_first(attributes, EXTERNAL_ID) or "")
        return any(ch in value for ch in " -")
    if name == "image_main":
        sent = _first(attributes, MAIN_IMAGE, "media_location")
        return sent is not None and sent == first_main
    if name == "recurring":
        return "color" in attributes
    return False


def _scenario_write_issues(
    state: FakeState,
    name: str,
    sku: str,
    attributes: Mapping[str, Any],
    *,
    stored: bool,
    preview: bool,
) -> list[dict[str, Any]]:
    if name in ("brand_gating", "unknown_code"):
        return [_scenario_issue(name)]
    if name in ("async_after_accept", "wrong_product_type", "reassign_burst"):
        return []  # accepted now; the GETs carry the signal
    if name == "category_code":
        return []  # decided on the product type in `_issues_for`
    if name == "child_missing_axis":
        held = dict(state_attributes(state, sku)) if stored else {}
        held.update(attributes)
        return [] if "size_name" in held else [_scenario_issue(name)]
    if name == "missing_derivable":
        held = dict(state_attributes(state, sku)) if stored else {}
        held.update(attributes)
        return [] if "department" in held else [_scenario_issue(name)]
    if name == "locked_attribute":
        return [_scenario_issue(name)] if stored and "item_type_keyword" in attributes else []
    if name == "image_main" and not preview:
        sent = _first(attributes, MAIN_IMAGE, "media_location")
        if sent is not None:
            state.spapi_first_main.setdefault(sku, sent)
    first_main = state.spapi_first_main.get(sku)
    return [_scenario_issue(name)] if _value_fails(name, attributes, first_main) else []


def _scenario_read_issues(
    state: FakeState, name: str, sku: str, stored: dict[str, Any]
) -> list[dict[str, Any]]:
    """What a GET reads for a scenario SKU: the scenario's rule on the stored attributes."""
    held = stored["attributes"]
    if name == "reassign_burst":
        return [
            _scenario_issue(name)
            | {
                "message": SCENARIO_MESSAGES[name].format(attribute=attribute),
                "attributeNames": [attribute],
            }
            for attribute in BURST_ATTRIBUTES
        ]
    if name == "child_missing_axis":
        return [] if "size_name" in held else [_scenario_issue(name)]
    if name in ("wrong_product_type", "category_code"):
        return []
    if name == "missing_derivable":
        return [] if "department" in held else [_scenario_issue(name)]
    if _value_fails(name, held, state.spapi_first_main.get(sku)):
        return [_scenario_issue(name)]
    return []


def state_attributes(state: FakeState, sku: str) -> Mapping[str, Any]:
    for (_, stored_sku), item in state.spapi_items.items():
        if stored_sku == sku:
            return item["attributes"]  # type: ignore[no-any-return]
    return {}


def _blocks_write(state: FakeState, sku: str, issues: list[dict[str, Any]], *, put: bool) -> bool:
    """A scenario that refuses the whole write: gating and unknown codes always; on a PUT any
    scenario ERROR (an INVALID create stores nothing, as SP-API)."""
    name = state.spapi_scenario.get(sku)
    if name is None:
        return False
    if name in ("brand_gating", "unknown_code"):
        return True
    if name in ("wrong_product_type", "reassign_burst", "category_code", "child_missing_axis"):
        return False  # accepted with the issue (stored), as a MISSING_ATTRIBUTE after accept
    code = SCENARIOS[name]["code"]
    return put and any(i.get("code") == code and i.get("severity") == "ERROR" for i in issues)


def _spapi_preview(state: FakeState, key: tuple[str, str], body: dict[str, Any]) -> Response:
    """`mode=VALIDATION_PREVIEW`: the verdict on the payload, nothing stored."""
    sku = key[1]
    attributes = body.get("attributes")
    if not isinstance(attributes, dict) or not isinstance(body.get("productType"), str):
        return _errors("InvalidInput", "productType and attributes are required", 400)
    state.spapi_preview_calls += 1
    issues = _issues_for(state, sku, attributes, stored=key in state.spapi_items, preview=True)
    issues.extend(_category_issues(state, sku, body["productType"]))
    status = "INVALID" if any(i.get("severity") == "ERROR" for i in issues) else "VALID"
    forced = state.spapi_preview_reply.pop(sku, None)
    return JSONResponse({"sku": sku, "status": forced or status, "issues": issues})


async def _spapi(state: FakeState, request: Request) -> Response:
    raw = await request.body()
    seller, sku = request.path_params["seller"], request.path_params["sku"]
    state.calls.append(
        {
            "marketplace": "amazon",
            "method": request.method,
            "path": request.url.path,
            "raw_path": request.scope.get("raw_path", b"").decode("latin-1"),
            # v2-1 T12: the raw query as sent, so a test pins `includedData` byte for byte
            "query": request.scope.get("query_string", b"").decode("latin-1"),
            "time": time.monotonic(),
            "body_sha256": hashlib.sha256(raw).hexdigest(),
        }
    )
    if request.method in ("PUT", "PATCH"):
        state.calls[-1]["body"] = raw.decode("utf-8", "replace")
    if request.query_params.get("marketplaceIds") is None:
        return _errors("InvalidInput", "marketplaceIds is required", 400)
    token = request.headers.get("x-amz-access-token", "")
    if state.spapi_auth_mode is not None and state.spapi_auth_times > 0:
        state.spapi_auth_times -= 1
        mode = state.spapi_auth_mode
        if state.spapi_auth_times == 0:
            state.spapi_auth_mode = None
        if mode == "expired":
            return _errors("Unauthorized", "The access token you provided has expired.", 401)
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    if token not in state.access_tokens:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    granted = state.access_sellers.get(token)
    if granted is not None and granted != seller:  # V1 hardening #11
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    if seller in state.spapi_bad_seller:
        return _errors("InvalidInput", "Invalid sellerId.", 400)
    if state.spapi_429 > 0:
        state.spapi_429 -= 1
        return _errors("QuotaExceeded", "You exceeded your quota for the requested resource.", 429)
    shaped = state.spapi_body
    state.spapi_body = None
    if shaped == "redirect":
        # a same-host SP-API path, so a client that follows it shows up in `/__calls`
        target = f"/listings/2021-08-01/items/{seller}/REDIRECTED?marketplaceIds=A21TJRUUN4KGV"
        return RedirectResponse(target, status_code=302)
    if shaped == "html":
        return Response("<html>maintenance</html>", status_code=200, media_type="text/html")
    if shaped == "oversize":
        filler = "x" * OVERSIZE_BYTES
        return JSONResponse({"sku": sku, "status": "ACCEPTED", "pad": filler})
    if shaped == "malformed_json":
        return Response(f'{{"sku": "{sku}", "status": "ACC', media_type="application/json")
    key = (seller, sku)
    if state.spapi_one_store:
        _store_row(state, key)
    if request.method == "GET":
        included = request.query_params.get("includedData", "").split(",")
        return _spapi_get(
            state, key, offers="offers" in included, stock="fulfillmentAvailability" in included
        )
    query_mode = request.query_params.get("mode")
    if query_mode is not None and (query_mode != PREVIEW_MODE or request.method != "PUT"):
        return _errors("InvalidInput", f"mode {query_mode[:40]} is not supported here", 400)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _errors("InvalidInput", "body is not JSON", 400)
    if query_mode == PREVIEW_MODE:
        return _spapi_preview(state, key, body)
    if request.method == "PATCH":
        response = _spapi_patch(state, key, body)
    else:
        response = _spapi_put(state, key, body)
    after = state.spapi_after_write.pop(sku, None)
    if after is not None:
        return _errors("InternalFailure", "We encountered an internal error.", after)
    if sku in state.spapi_drop_after_write:
        state.spapi_drop_after_write.discard(sku)
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
    if shaped == "extra_field":
        reply = json.loads(bytes(response.body))
        reply["unexpected"] = 1
        return JSONResponse(reply, status_code=response.status_code)
    if shaped == "odd_shape":
        reply = json.loads(bytes(response.body))
        reply["issues"] = 3
        return JSONResponse(reply, status_code=response.status_code)
    return response


def _accepted(state: FakeState, sku: str, issues: list[dict[str, Any]], status: str) -> Response:
    state.submissions += 1
    return JSONResponse(
        {
            "sku": sku,
            "status": status,
            "submissionId": f"fake-submission-{state.submissions:06d}",
            "issues": issues,
        }
    )


def _store_row(state: FakeState, key: tuple[str, str]) -> None:
    """`spapi_one_store`: the scripted catalog row of the SKU is kept as an item, once."""
    row = None if key in state.spapi_items else _search_item(state, *key)
    if row is None:
        return
    (summary,) = row["summaries"]
    state.spapi_items[key] = {
        "productType": summary["productType"],
        "attributes": row["attributes"],
        "issues": [],
        "asin": summary["asin"],
    }
    state.spapi_summary.setdefault(key[1], "BUYABLE")
    for offer in row["offers"]:
        state.spapi_offer.setdefault(key[1], offer["price"]["amount"])


def _spapi_put(state: FakeState, key: tuple[str, str], body: dict[str, Any]) -> Response:
    sku = key[1]
    attributes = body.get("attributes")
    if not isinstance(attributes, dict) or not isinstance(body.get("productType"), str):
        return _errors("InvalidInput", "productType and attributes are required", 400)
    issues = _issues_for(state, sku, attributes, stored=key in state.spapi_items)
    category = _category_issues(state, sku, body["productType"])
    if category:
        return _accepted(state, sku, issues + category, "INVALID")
    rejected = _rejected(issues)
    sent = set(attributes)
    if (
        sku in state.spapi_invalid
        or (sent and sent <= rejected)
        or _blocks_write(state, sku, issues, put=True)
    ):
        return _accepted(state, sku, issues, "INVALID")
    state.spapi_items[key] = {
        "productType": body["productType"],
        "attributes": {k: v for k, v in attributes.items() if k not in rejected},
        "issues": issues,
        **{k: v for k, v in state.spapi_items.get(key, {}).items() if k == "asin"},
    }
    return _accepted(state, sku, issues, "ACCEPTED")


def _spapi_patch(state: FakeState, key: tuple[str, str], body: dict[str, Any]) -> Response:
    stored = state.spapi_items.get(key)
    if stored is None:
        if state.spapi_unknown_change == "400":
            return _errors("InvalidInput", "The requested listing cannot be changed.", 400)
        if state.spapi_unknown_change in ("invalid", "accepted"):
            return _accepted(state, key[1], [], state.spapi_unknown_change.upper())
        return _errors("NOT_FOUND", "The requested listing was not found.", 404)
    patches = body.get("patches")
    if not isinstance(patches, list) or not patches:
        return _errors("InvalidInput", "patches are required", 400)
    named: dict[str, Any] = {}
    for patch in patches:
        path = patch.get("path", "")
        if patch.get("op") != "replace" or not path.startswith("/attributes/"):
            return _errors("InvalidInput", "only replace of /attributes/<name>", 400)
        named[path.removeprefix("/attributes/")] = patch.get("value")
    issues = _issues_for(state, key[1], named, stored=True)
    rejected = _rejected(issues)
    if (
        key[1] in state.spapi_invalid
        or set(named) <= rejected
        or _blocks_write(state, key[1], issues, put=False)
    ):
        return _accepted(state, key[1], issues, "INVALID")
    stored["attributes"].update({k: v for k, v in named.items() if k not in rejected})
    stored["issues"] = issues
    return _accepted(state, key[1], issues, "ACCEPTED")


def _spapi_get(state: FakeState, key: tuple[str, str], *, offers: bool = False, stock: bool = False) -> Response:  # fmt: skip
    stored = state.spapi_items.get(key)
    mode = state.spapi_get.get(key[1])
    if stored is None or mode == "gone":
        return _errors("NOT_FOUND", "The requested listing was not found.", 404)
    status = state.spapi_summary.get(key[1], "DISCOVERABLE")
    issues = stored["issues"]
    scenario = state.spapi_scenario.get(key[1])
    if scenario is not None:
        issues = _scenario_read_issues(state, scenario, key[1], stored)
        status = "DISCOVERABLE" if issues else "BUYABLE"
    if mode == "buyable":
        status = "BUYABLE"
    elif mode == "discoverable":
        status, issues = "DISCOVERABLE", []
    elif mode == "rejected":
        status = "DISCOVERABLE"
        issues = [{"code": "90220", "message": "The listing was rejected.", "severity": "ERROR"}]
    statuses: list[str] = (
        []
        if mode in ("inactive", "no_asin")
        else [status] if status == "DISCOVERABLE" else [status, "DISCOVERABLE"]
    )
    if mode == "buyable_only":
        statuses = ["BUYABLE"]
    enforcement = state.spapi_enforcement.get(key[1])
    if enforcement is not None:
        issues = [*issues, _enforcement_issue(enforcement)]
    summary: dict[str, Any] = {
        "marketplaceId": "A21TJRUUN4KGV",
        "asin": "B0" + hashlib.sha256("/".join(key).encode()).hexdigest()[:8].upper(),
        "productType": (
            READ_PRODUCT_TYPE if scenario == "wrong_product_type" else stored["productType"]
        ),
        "status": statuses,
    }
    if "asin" in stored:  # a catalog row kept as an item
        summary["asin"] = stored["asin"]
        for entry in stored["attributes"].get("item_name", [])[:1]:
            summary["itemName"] = entry["value"]
    if mode == "no_asin":
        del summary["asin"]
    shown = state.spapi_shown.get(key[1], {})
    if "title" in shown:
        summary["itemName"] = shown["title"]
    if "image" in shown:
        summary["mainImage"] = {"link": shown["image"], "height": 1500, "width": 1200}
    reply: dict[str, Any] = {
        "sku": key[1],
        "summaries": [] if mode == "no_summary" else [summary],
        "attributes": stored["attributes"],
        "issues": issues,
    }
    if offers:
        reply["offers"] = _offers(state, key[1], stored["attributes"])
    if stock and key[1] in state.spapi_stock:
        reply["fulfillmentAvailability"] = [
            {"fulfillmentChannelCode": "DEFAULT", **({} if n is None else {"quantity": n})}
            for n in state.spapi_stock[key[1]]
        ]
    return JSONResponse(reply)


ENFORCEMENT_KEYS = ("action", "exemption", "expiry_date")


def _enforcement_issue(spec: Mapping[str, str]) -> dict[str, Any]:
    """v2-1 T12: an issue carrying an Amazon enforcement (search or listing suppression)."""
    enforcements: dict[str, Any] = {"actions": [{"action": spec["action"]}]}
    if "exemption" in spec:
        enforcements["exemption"] = {"status": spec["exemption"]}
        if "expiry_date" in spec:
            enforcements["exemption"]["expiryDate"] = spec["expiry_date"]
    return {
        "code": "18027",
        "message": "This listing is suppressed.",
        "severity": "ERROR",
        "categories": ["INVALID_ATTRIBUTE"],
        "enforcements": enforcements,
    }


def _offers(state: FakeState, sku: str, attributes: Mapping[str, Any]) -> list[dict[str, Any]]:
    """v2-1 T12: the B2C offer a snapshot GET reads: the `spapi_offer` amount, else the stored
    `purchasable_offer` `our_price`, else none."""
    amount = state.spapi_offer.get(sku)
    if amount is None:
        try:
            value = attributes["purchasable_offer"][0]["our_price"][0]["schedule"][0]
            amount = f"{float(value['value_with_tax']):.2f}"
        except (KeyError, IndexError, TypeError, ValueError):
            return []
    price = {"currencyCode": "INR", "amount": amount}
    return [{"marketplaceId": "A21TJRUUN4KGV", "offerType": "B2C", "price": price}]


def _category_issues(state: FakeState, sku: str, product_type: str) -> list[dict[str, Any]]:
    """`category_code`: 4000003 while the write names the first product type ever sent."""
    if state.spapi_scenario.get(sku) != "category_code":
        return []
    first = state.spapi_first_type.setdefault(sku, product_type)
    return [_scenario_issue("category_code")] if product_type == first else []


# ---- SI13: Catalog Items search and Listings Restrictions ----

CATALOG_ROUTE: Final = "/catalog/2022-04-01/items"
RESTRICTIONS_ROUTE: Final = "/listings/2021-08-01/restrictions"
CATALOG_SCENARIOS: Final = frozenset(
    {"other_brand_ean", "similar_brand_ean", "same_brand_ean", "no_brand_ean", "catalog_5xx"}
)
RESTRICTION_SCENARIOS: Final = frozenset(
    {"brand_restricted", "brand_restricted_bad_link", "restrictions_5xx"}
)
OTHER_BRAND: Final = "Acme Traders"
SELLER_CENTRAL_LINK: Final = "https://sellercentral.amazon.in/hz/approvalrequest?asin={asin}"


def catalog_asin(ean: str) -> str:
    """The ASIN the fake catalog files an EAN under (deterministic, so tests can name it)."""
    return "B0" + hashlib.sha256(f"catalog:{ean}".encode()).hexdigest()[:8].upper()


def _record(state: FakeState, request: Request) -> None:
    state.calls.append(
        {
            "marketplace": "amazon",
            "method": request.method,
            "path": request.url.path,
            "raw_path": request.scope.get("raw_path", b"").decode("latin-1"),
            "query": str(request.url.query),
            "time": time.monotonic(),
            "body_sha256": hashlib.sha256(b"").hexdigest(),
        }
    )


def _read_auth(state: FakeState, request: Request) -> Response | None:
    if request.query_params.get("marketplaceIds") is None:
        return _errors("InvalidInput", "marketplaceIds is required", 400)
    if request.headers.get("x-amz-access-token", "") not in state.access_tokens:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    return None


def _catalog_item(ean: str, spec: Mapping[str, str], copy: int = 0) -> dict[str, Any]:
    scenario = spec["scenario"]
    brand = {
        "other_brand_ean": OTHER_BRAND,
        "similar_brand_ean": f"{spec.get('brand', 'Brand')} Co",
        "same_brand_ean": spec.get("brand", "Brand"),
    }.get(scenario)
    summary: dict[str, Any] = {
        "marketplaceId": "A21TJRUUN4KGV",
        "itemName": "A catalog item",
        "productType": "SHIRT",
    }
    if brand is not None:
        summary["brand"] = brand
    return {
        "asin": catalog_asin(ean if copy == 0 else f"{ean}#{copy}"),
        "summaries": [summary],
        "identifiers": [
            {
                "marketplaceId": "A21TJRUUN4KGV",
                "identifiers": [{"identifierType": "EAN", "identifier": ean}],
            }
        ],
    }


def _catalog_search(state: FakeState, request: Request) -> Response:
    _record(state, request)
    refused = _read_auth(state, request)
    if refused is not None:
        return refused
    if "keywords" in request.query_params or "classificationIds" in request.query_params:
        return _catalog_keywords(state, request)
    eans = [e for e in request.query_params.get("identifiers", "").split(",") if e]
    if not eans or request.query_params.get("identifiersType") not in ("EAN", "UPC", "GTIN"):
        return _errors("InvalidInput", "identifiers and identifiersType are required", 400)
    if len(eans) > 20:
        return _errors("InvalidInput", "at most 20 identifiers", 400)
    specs = {ean: state.spapi_catalog[ean] for ean in eans if ean in state.spapi_catalog}
    if any(spec["scenario"] == "catalog_5xx" for spec in specs.values()):
        return _errors("InternalFailure", "We encountered an internal error.", 500)
    items = [
        _catalog_item(ean, spec, copy)
        for ean, spec in specs.items()
        for copy in range(max(1, min(int(spec.get("copies", "1") or 1), 20)))
    ]
    size_text = request.query_params.get("pageSize", "10")
    token = request.query_params.get("pageToken")
    if not size_text.isdigit() or not 1 <= int(size_text) <= 20:
        return _errors("InvalidInput", "pageSize must be 1 to 20", 400)
    if token is not None and (not token.startswith("o") or not token[1:].isdigit()):
        return _errors("InvalidInput", "bad pageToken", 400)
    if token is not None and state.spapi_catalog_page_5xx:
        return _errors("InternalFailure", "We encountered an internal error.", 500)
    size, start = int(size_text), 0 if token is None else int(token[1:])
    body: dict[str, Any] = {"numberOfResults": len(items), "items": items[start : start + size]}
    if start + size < len(items):
        body["pagination"] = {"nextToken": f"o{start + size}"}
    return JSONResponse(body)


def _restrictions(state: FakeState, request: Request) -> Response:
    _record(state, request)
    refused = _read_auth(state, request)
    if refused is not None:
        return refused
    asin = request.query_params.get("asin", "")
    if not request.query_params.get("sellerId") or not asin:
        return _errors("InvalidInput", "asin and sellerId are required", 400)
    scenario = next(
        (
            spec.get("restriction")
            for ean, spec in state.spapi_catalog.items()
            if catalog_asin(ean) == asin
        ),
        None,
    )
    if scenario == "restrictions_5xx":
        return _errors("InternalFailure", "We encountered an internal error.", 500)
    if scenario not in ("brand_restricted", "brand_restricted_bad_link"):
        return JSONResponse({"restrictions": []})
    link = SELLER_CENTRAL_LINK.format(asin=asin)
    if scenario == "brand_restricted_bad_link":
        link = link.replace("https://", "http://", 1)
    reason = {
        "reasonCode": "APPROVAL_REQUIRED",
        "message": "You need approval to list in this brand.",
        "links": [
            {"resource": link, "verb": "GET", "title": "Request approval", "type": "text/html"}
        ],
    }
    return JSONResponse(
        {
            "restrictions": [
                {
                    "marketplaceId": "A21TJRUUN4KGV",
                    "conditionType": request.query_params.get("conditionType", "new_new"),
                    "reasons": [reason],
                }
            ]
        }
    )


# ---- Sellers v1 getMarketplaceParticipations (the Amazon connection check) ----

PARTICIPATIONS_ROUTE: Final = "/sellers/v1/marketplaceParticipations"
PARTICIPATION_SCENARIOS: Final = frozenset(
    {"participating", "suspended", "not_participating", "other_only", "bare_list"}
)
PARTICIPATIONS_RATE: Final = "0.016"
_MARKETPLACES: Final = {
    "A21TJRUUN4KGV": ("IN", "Amazon.in", "INR", "en_IN", "www.amazon.in"),
    "A2VIGQ35RCS4UG": ("AE", "Amazon.ae", "AED", "en_AE", "www.amazon.ae"),
}


def _participation(marketplace_id: str, *, participating: bool, suspended: bool) -> dict[str, Any]:
    country, name, currency, language, domain = _MARKETPLACES[marketplace_id]
    return {
        "marketplace": {
            "id": marketplace_id,
            "countryCode": country,
            "name": name,
            "defaultCurrencyCode": currency,
            "defaultLanguageCode": language,
            "domainName": domain,
        },
        "participation": {
            "isParticipating": participating,
            "hasSuspendedListings": suspended,
        },
        "storeName": "Fake Store",
    }


def _participations(state: FakeState, request: Request) -> Response:
    _record(state, request)
    if request.headers.get("x-amz-access-token", "") not in state.access_tokens:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    scenario = state.spapi_participations
    if scenario == "other_only":
        payload = [_participation("A2VIGQ35RCS4UG", participating=True, suspended=False)]
    else:
        payload = [
            _participation(
                "A21TJRUUN4KGV",
                participating=scenario != "not_participating",
                suspended=scenario == "suspended",
            )
        ]
    return JSONResponse(
        payload if scenario == "bare_list" else {"payload": payload},
        headers={"x-amzn-RateLimit-Limit": PARTICIPATIONS_RATE},
    )


# ---- Flipkart listings v3 (S22 T9; believed, DW1) ----

FK_BASE: Final = "/flipkart/sellers"
FK_CREATE_ROUTE: Final = f"{FK_BASE}/listings/v3"
FK_UPDATE_ROUTE: Final = f"{FK_BASE}/listings/v3/update"
FK_GET_ROUTE: Final = f"{FK_BASE}/listings/v3/{{sku_ids}}"


def _flipkart_control(state: FakeState, body: dict[str, Any]) -> None:
    for name in ("fk_errors", "fk_warnings"):
        value = body.get(name)
        if isinstance(value, dict):
            getattr(state, name).update({k: dict(v) for k, v in value.items()})
    if isinstance(body.get("fk_reject_attribute"), dict):
        state.fk_reject_attribute.update(
            {k: (v[0], v[1]) for k, v in body["fk_reject_attribute"].items()}
        )
    if isinstance(body.get("fk_attribute_errors"), dict):
        state.fk_attribute_errors.update(
            {k: [dict(i) for i in v] for k, v in body["fk_attribute_errors"].items()}
        )
    if isinstance(body.get("fk_reject"), list):
        state.fk_reject |= set(body["fk_reject"])
    if isinstance(body.get("fk_429"), int):
        state.fk_429 = body["fk_429"]
    if isinstance(body.get("fk_after_write"), int):
        state.fk_after_write = body["fk_after_write"]
    auth = body.get("fk_auth")
    if isinstance(auth, dict) and auth.get("mode") in ("expired", "denied"):
        state.fk_auth_mode, state.fk_auth_times = auth["mode"], int(auth.get("times", 1))
    if isinstance(body.get("fk_state"), dict):
        state.fk_state.update(body["fk_state"])
    if body.get("fk_body") in ("redirect", "oversize", "html"):
        state.fk_body = body["fk_body"]
    if body.get("reset_calls") is True:
        state.calls.clear()


def _fk_error(code: str, description: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"errors": [{"code": code, "description": description, "severity": "ERROR"}]},
        status_code=status,
    )


def _fk_shaped(state: FakeState) -> Response | None:
    shaped, state.fk_body = state.fk_body, None
    if shaped == "redirect":
        return RedirectResponse(f"{FK_BASE}/listings/v3/REDIRECTED", status_code=302)
    if shaped == "html":
        return Response("<html>maintenance</html>", status_code=200, media_type="text/html")
    if shaped == "oversize":
        return JSONResponse({"request_id": "x", "results": [], "pad": "x" * OVERSIZE_BYTES})
    return None


def _fk_auth(state: FakeState, request: Request) -> Response | str:
    """The seller of a token this fake issued, or the 401/403 answer."""
    if state.fk_auth_mode is not None and state.fk_auth_times > 0:
        state.fk_auth_times -= 1
        mode = state.fk_auth_mode
        if state.fk_auth_times == 0:
            state.fk_auth_mode = None
        if mode == "expired":
            return _fk_error("UNAUTHORIZED", "The access token has expired.", 401)
        return _fk_error("FORBIDDEN", "The seller did not grant this application.", 403)
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or token not in state.access_tokens:
        return _fk_error("UNAUTHORIZED", "Invalid access token.", 401)
    return state.access_sellers.get(token, "FKDEFAULT")


def _fk_issues(state: FakeState, sku: str, attributes: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for name, code in sorted(state.fk_errors.pop(sku, {}).items()):
        issues.append(
            {
                "code": code,
                "description": f"{name} is invalid.",
                "severity": "ERROR",
                "attribute": name,
            }
        )
    for name, code in sorted(state.fk_warnings.pop(sku, {}).items()):
        issues.append(
            {
                "code": code,
                "description": f"{name} looks odd.",
                "severity": "WARNING",
                "attribute": name,
            }
        )
    for name in sorted(attributes):
        if name in state.fk_reject_attribute:
            code, text = state.fk_reject_attribute[name]
            issues.append(
                {"code": code, "description": text, "severity": "ERROR", "attribute": name}
            )
    return issues


def _fk_write(state: FakeState, seller: str, entry: Any, *, update: bool) -> dict[str, Any]:
    if not isinstance(entry, dict) or not isinstance(entry.get("sku"), str):
        return {
            "sku": None,
            "status": "FAILURE",
            "errors": [
                {"code": "INVALID_REQUEST", "description": "sku is required", "severity": "ERROR"}
            ],
        }
    sku = entry["sku"]
    attributes = entry.get("attributes")
    key = (seller, sku)
    if not isinstance(attributes, dict) or (not update and not entry.get("vertical")):
        return {
            "sku": sku,
            "status": "FAILURE",
            "errors": [
                {
                    "code": "INVALID_REQUEST",
                    "description": "vertical and attributes are required",
                    "severity": "ERROR",
                }
            ],
        }
    if update and key not in state.fk_items:
        return {
            "sku": sku,
            "status": "FAILURE",
            "errors": [
                {
                    "code": "LISTING_NOT_FOUND",
                    "description": "No listing for this SKU.",
                    "severity": "ERROR",
                }
            ],
        }
    issues = _fk_issues(state, sku, attributes)
    refused = {i["attribute"] for i in issues if i["severity"] == "ERROR" and i.get("attribute")}
    if sku in state.fk_reject:
        issues.append(
            {"code": "FK-REJECTED", "description": "The listing was rejected.", "severity": "ERROR"}
        )
        return {"sku": sku, "status": "FAILURE", "errors": issues}
    if attributes and set(attributes) <= refused:
        return {"sku": sku, "status": "FAILURE", "errors": issues}
    kept = {k: v for k, v in attributes.items() if k not in refused}
    if update:
        state.fk_items[key]["attributes"].update(kept)
        state.fk_items[key]["errors"] = [i for i in issues if i["severity"] == "ERROR"]
    else:
        state.fk_items[key] = {
            "vertical": entry["vertical"],
            "attributes": kept,
            "errors": [i for i in issues if i["severity"] == "ERROR"],
            "listing_id": "LST" + hashlib.sha256("/".join(key).encode()).hexdigest()[:12].upper(),
            "fsn": "FSN" + hashlib.sha256(sku.encode()).hexdigest()[:13].upper(),
        }
    stored = state.fk_items[key]
    reply: dict[str, Any] = {
        "sku": sku,
        "status": "SUCCESS",
        "listing_id": stored["listing_id"],
        "errors": issues,
    }
    extra = state.fk_attribute_errors.pop(sku, None)
    if extra:
        reply["attribute_errors"] = stored["attribute_errors"] = extra
    return reply


async def _flipkart(state: FakeState, request: Request) -> Response:
    raw = await request.body()
    state.calls.append(
        {
            "marketplace": "flipkart",
            "method": request.method,
            "path": request.url.path,
            "raw_path": request.scope.get("raw_path", b"").decode("latin-1"),
            "time": time.monotonic(),
            "body_sha256": hashlib.sha256(raw).hexdigest(),
            "body": raw.decode("utf-8", "replace"),
        }
    )
    seller = _fk_auth(state, request)
    if isinstance(seller, Response):
        return seller
    if state.fk_429 > 0:
        state.fk_429 -= 1
        return _fk_error("RATE_LIMITED", "Too many requests.", 429)
    shaped = _fk_shaped(state)
    if shaped is not None:
        return shaped
    if request.method == "GET":
        skus = request.path_params["sku_ids"].split(",")
        found = []
        for sku in skus:
            stored = state.fk_items.get((seller, sku))
            if stored is not None:
                found.append(
                    {
                        "sku": sku,
                        "status": state.fk_state.get(sku, "INACTIVE"),
                        "fsn": stored["fsn"],
                        "listing_id": stored["listing_id"],
                        "attributes": stored["attributes"],
                        "errors": stored["errors"],
                        **(
                            {"attribute_errors": stored["attribute_errors"]}
                            if "attribute_errors" in stored
                            else {}
                        ),
                    }
                )
        return JSONResponse({"listings": found})
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _fk_error("INVALID_REQUEST", "body is not JSON", 400)
    entries = body.get("listings") if isinstance(body, dict) else None
    if not isinstance(entries, list) or not entries:
        return _fk_error("INVALID_REQUEST", "listings are required", 400)
    update = request.url.path.endswith("/update")
    results = [_fk_write(state, seller, entry, update=update) for entry in entries]
    state.fk_requests += 1
    after, state.fk_after_write = state.fk_after_write, None
    if after is not None:
        return _fk_error("INTERNAL_ERROR", "Something went wrong.", after)
    return JSONResponse({"request_id": f"fk-req-{state.fk_requests:06d}", "results": results})


# ---- Product Type Definitions (DW2 T7) ----

PTD_GET_ROUTE: Final = "/definitions/2020-09-01/productTypes/{productType}"
PTD_SCHEMA_ROUTE: Final = "/__ptd_schema/{token}"
PTD_LINK_HOST: Final = "ptd-schemas.fake.amazonaws.com"
PTD_FIXTURES: Final = Path(__file__).resolve().parents[1] / "fixtures" / "amazon_ptd"
PTD_US_MARKETPLACE: Final = "ATVPDKIKX0DER"
PTD_SWITCHES: Final = (
    "bad_checksum",
    "hex_checksum",
    "deny",
    "not_enforced",
    "external_ref",
    "oversize",
    "redirect_link",
)
PTD_OVERSIZE: Final = 16 * 1024 * 1024 + 1


def _ptd_control(state: FakeState, body: dict[str, Any]) -> None:
    ptd = body.get("ptd")
    if not isinstance(ptd, dict):
        return
    for name in PTD_SWITCHES:
        if isinstance(ptd.get(name), bool):
            state.ptd[name] = ptd[name]
    if isinstance(ptd.get("schema"), str):
        state.ptd["schema"] = ptd["schema"]
    if isinstance(ptd.get("status"), list):
        state.ptd["status"] = [int(code) for code in ptd["status"]]


def _ptd_once(state: FakeState, name: str) -> bool:
    return bool(state.ptd.pop(name, False))


def _ptd_record(state: FakeState, request: Request, kind: str) -> None:
    state.calls.append(
        {
            "marketplace": "amazon",
            "kind": kind,
            "method": request.method,
            "path": request.url.path,
            "raw_path": request.scope.get("raw_path", b"").decode("latin-1"),
            "query": request.url.query,
            "header_names": sorted(request.headers.keys()),
            "time": time.monotonic(),
        }
    )


def ptd_fixture(name: str) -> bytes:
    """The bytes of one fixture file under `tests/fixtures/amazon_ptd` (names only, no path)."""
    if "/" in name or name.startswith("."):
        raise ValueError("a fixture name, not a path")
    return (PTD_FIXTURES / name).read_bytes()


def ptd_checksum(body: bytes, *, hexadecimal: bool = False) -> str:
    if hexadecimal:
        return hashlib.md5(body, usedforsecurity=False).hexdigest()
    return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode("ascii")


def _ptd_get(state: FakeState, request: Request) -> Response:
    _ptd_record(state, request, "ptd")
    product_type = request.path_params["productType"]
    marketplace = request.query_params.get("marketplaceIds")
    if not marketplace:
        return _errors("InvalidInput", "marketplaceIds is required", 400)
    if request.headers.get("x-amz-access-token", "") not in state.access_tokens:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    statuses = state.ptd.get("status") or []
    if statuses:
        code = statuses.pop(0)
        return _errors("InternalFailure" if code >= 500 else "QuotaExceeded", "fault", code)
    if marketplace == PTD_US_MARKETPLACE or _ptd_once(state, "deny"):
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    requirements = request.query_params.get("requirements") or "LISTING_PRODUCT_ONLY"
    name = state.ptd.get("schema") or f"{product_type}.schema.json"
    if not state.ptd.get("schema") and requirements == "LISTING":
        # SI2: the LISTING definition (the PRODUCT_ONLY one plus the offer), when one is written
        listing_name = f"{product_type}.listing.schema.json"
        if (PTD_FIXTURES / listing_name).is_file():
            name = listing_name
    try:
        envelope = json.loads(ptd_fixture(f"{product_type}.envelope.json"))
        body = ptd_fixture(name)
    except (FileNotFoundError, ValueError):
        return _errors("NotFound", "Product type not found.", 404)
    if _ptd_once(state, "external_ref"):
        schema = json.loads(body)
        schema["properties"]["item_name"] = {"$ref": "https://schemas.example.invalid/x.json#/a"}
        body = json.dumps(schema).encode("utf-8")
    token = secrets.token_hex(8)
    state.ptd_served[token] = body
    in_hex = _ptd_once(state, "hex_checksum")
    checksum = ptd_checksum(body, hexadecimal=in_hex)
    if _ptd_once(state, "bad_checksum"):
        checksum = ptd_checksum(body + b" ", hexadecimal=in_hex)
    envelope["productType"] = product_type
    if "requirements" in envelope:
        envelope["requirements"] = requirements
    envelope["schema"] = {
        "link": {
            "resource": f"https://{PTD_LINK_HOST}/__ptd_schema/{token}"
            f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature={secrets.token_hex(16)}",
            "verb": "GET",
        },
        "checksum": checksum,
    }
    if _ptd_once(state, "not_enforced"):
        envelope["requirementsEnforced"] = "NOT_ENFORCED"
    return JSONResponse(envelope)


def _ptd_schema(state: FakeState, request: Request) -> Response:
    _ptd_record(state, request, "ptd_schema")
    body = state.ptd_served.get(request.path_params["token"])
    if body is None:
        return Response(b"<Error><Code>AccessDenied</Code></Error>", status_code=403)
    if _ptd_once(state, "redirect_link"):
        return RedirectResponse(f"https://{PTD_LINK_HOST}/elsewhere", status_code=302)
    if _ptd_once(state, "oversize"):
        return Response(b'"' + b"x" * (PTD_OVERSIZE - 2) + b'"', media_type="application/json")
    return Response(body, media_type="application/json")


# ---- v2-1 T12 (rest) and T13: listings search, keyword search, reports, quotas ----

LISTINGS_SEARCH_ROUTE: Final = "/listings/2021-08-01/items/{seller}"
REPORTS_ROUTE: Final = "/reports/2021-06-30/reports"
REPORT_ROUTE: Final = "/reports/2021-06-30/reports/{report_id}"
REPORT_DOCUMENT_ROUTE: Final = "/reports/2021-06-30/documents/{document_id}"
REPORT_DOWNLOAD_ROUTE: Final = "/__report_docs/{token}"
MARKETPLACE_ID: Final = "A21TJRUUN4KGV"
SEARCH_PAD_BYTES: Final = 300 * 1024  # 20 padded SKUs pass 4 MiB, 10 fit
REPORT_TYPES: Final = frozenset(
    {"GET_MERCHANT_LISTINGS_ALL_DATA", "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"}
)
REPORT_STATES: Final = frozenset({"IN_QUEUE", "IN_PROGRESS", "DONE", "CANCELLED", "FATAL"})
REPORT_FAULTS: Final = frozenset({"gzip_bomb", "corrupt_gzip", "redirect", "content_encoding"})
REPORT_SIGNATURE: Final = f"{CANARY}sig"  # the canary in every document link's signature
GZIP_BOMB_BYTES: Final = 64 * 1024 * 1024 + 1
# the columns of a merchant listings (all data) report, English headers (a subset, in order)
REPORT_COLUMNS: Final = (
    "item-name",
    "item-description",
    "listing-id",
    "seller-sku",
    "price",
    "quantity",
    "open-date",
    "asin1",
    "fulfillment-channel",
    "status",
)
# Amazon's published rate and burst per op (SP-API-FACTS §2.2-2.3): (tokens per second, burst)
QUOTAS: Final[Mapping[str, tuple[float, float]]] = {
    "listings_search": (5.0, 5.0),
    "report_create": (0.0167, 15.0),
    "report_get": (2.0, 15.0),
    "report_document_get": (0.0167, 15.0),
    "catalog_keyword_search": (2.0, 2.0),
    "get": (5.0, 10.0),
    # v2-6 W3CA-21 (SP-API-FACTS §2.3-2.4)
    "catalog_item_get": (2.0, 2.0),
    "pricing_competitive_get": (0.5, 1.0),
    "pricing_item_offers_get": (0.5, 1.0),
}


def _v2_read_control(state: FakeState, body: dict[str, Any]) -> None:
    oversize = body.get("spapi_search_oversize")
    if isinstance(oversize, list):
        state.spapi_search_oversize.update({str(sku): SEARCH_PAD_BYTES for sku in oversize})
    elif isinstance(oversize, dict):
        state.spapi_search_oversize.update({str(k): int(v) for k, v in oversize.items()})
    if isinstance(body.get("spapi_search_paginate"), int):
        state.spapi_search_paginate = max(1, body["spapi_search_paginate"])
    keywords = body.get("spapi_catalog_keywords")
    if isinstance(keywords, dict):
        state.spapi_catalog_keywords.update(
            {str(k): list(v) for k, v in keywords.items() if isinstance(v, list)}
        )
    report = body.get("spapi_report")
    if isinstance(report, dict) and isinstance(report.get("states"), list):
        states = [str(x) for x in report["states"] if x in REPORT_STATES]
        state.spapi_report_states = states or ["DONE"]
        state.spapi_report_id = report["id"] if isinstance(report.get("id"), str) else None
    if isinstance(body.get("spapi_report_expire_after"), int):
        state.spapi_report_expire_after = body["spapi_report_expire_after"]
        state.report_downloads = 0
    if body.get("spapi_report_body") in REPORT_FAULTS:
        state.spapi_report_body = body["spapi_report_body"]
    listings = body.get("spapi_catalog_listings")
    if isinstance(listings, dict) and isinstance(listings.get("rows"), list):
        state.spapi_catalog_listings = {
            "rows": [dict(r) for r in listings["rows"] if isinstance(r, dict)],
            "gzip": listings.get("gzip") is True,
            "pad_to": int(listings.get("pad_to") or 0),
            "coding": str(listings.get("coding") or ""),
            "content_type": str(listings.get("content_type") or ""),
            "cut_empty": listings.get("cut_empty") is True,
        }


def _quota(state: FakeState, cfg: FakeConfig, op: str) -> Response | None:
    """A token bucket per op at Amazon's published rate and burst (`enforce_quotas` only)."""
    if not cfg.enforce_quotas or op not in QUOTAS:
        return None
    rate, burst = QUOTAS[op]
    now = cfg.clock()
    tokens, at = state.quota_buckets.get(op, (burst, now))
    tokens = min(burst, tokens + (now - at) * rate)
    if tokens < 1:
        state.quota_buckets[op] = (tokens, now)
        return _errors("QuotaExceeded", "You exceeded your quota for the requested resource.", 429)
    state.quota_buckets[op] = (tokens - 1, now)
    return None


def _token_auth(state: FakeState, request: Request) -> Response | None:
    if request.headers.get("x-amz-access-token", "") not in state.access_tokens:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    return None


def _catalog_row(state: FakeState, sku: str) -> dict[str, Any] | None:
    """The scripted catalog row of `sku` (first wins), through an index built once per catalog,
    so a 10,000-row catalog search stays cheap (the rate simulation, T25)."""
    if sku in state.spapi_deleted:
        return None
    rows = state.spapi_catalog_listings.get("rows") or []
    index = state.spapi_catalog_listings.get("_index")
    if not isinstance(index, dict) or state.spapi_catalog_listings.get("_indexed") is not rows:
        index = {}
        for row in rows:
            index.setdefault(str(row.get("sku")), row)
        state.spapi_catalog_listings["_index"] = index
        state.spapi_catalog_listings["_indexed"] = rows
    found = index.get(sku)
    return found if isinstance(found, dict) else None


def _search_item(state: FakeState, seller: str, sku: str) -> dict[str, Any] | None:
    """One searchListingsItems item: a stored SKU as its snapshot GET reads, else a row of the
    scripted catalog (`spapi_catalog_listings`), else None (Amazon leaves it out)."""
    if (seller, sku) in state.spapi_items:
        response = _spapi_get(state, (seller, sku), offers=True)
        if response.status_code != 200:
            return None
        item: dict[str, Any] = json.loads(bytes(response.body))
    else:
        row = _catalog_row(state, sku)
        if row is None:
            return None
        asin = str(row.get("asin") or "B0" + hashlib.sha256(sku.encode()).hexdigest()[:8].upper())
        name = str(row.get("item_name") or "A catalog listing")
        summary = {
            "marketplaceId": MARKETPLACE_ID,
            "asin": asin,
            "productType": "SHIRT",
            "status": ["BUYABLE", "DISCOVERABLE"],
            "itemName": name,
        }
        price = row.get("price")
        offers = (
            [
                {
                    "marketplaceId": MARKETPLACE_ID,
                    "offerType": "B2C",
                    "price": {"currencyCode": "INR", "amount": str(price)},
                }
            ]
            if price not in (None, "")
            else []
        )
        attributes: dict[str, Any] = {
            "item_name": [{"value": name, "marketplace_id": MARKETPLACE_ID}]
        }
        bullets = row.get("bullets")
        if isinstance(bullets, list) and bullets:
            attributes["bullet_point"] = [
                {"value": str(b), "marketplace_id": MARKETPLACE_ID} for b in bullets
            ]
        if row.get("description") not in (None, ""):
            attributes["product_description"] = [
                {"value": str(row["description"]), "marketplace_id": MARKETPLACE_ID}
            ]
        item = {
            "sku": sku,
            "summaries": [summary],
            "attributes": attributes,
            "issues": [],
            "offers": offers,
        }
    pad = state.spapi_search_oversize.get(sku)
    if pad:
        item["attributes"] = {**item["attributes"], "pad": [{"value": "x" * pad}]}
    return item


def _listings_search(state: FakeState, request: Request) -> Response:
    """searchListingsItems by SKU: `identifiersType=SKU`, 1-20 identifiers, `pageSize` <= 20."""
    _record(state, request)
    refused = _read_auth(state, request)
    if refused is not None:
        return refused
    seller = request.path_params["seller"]
    granted = state.access_sellers.get(request.headers.get("x-amz-access-token", ""))
    if granted is not None and granted != seller:
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    params = request.query_params
    skus = [s for s in params.get("identifiers", "").split(",") if s]
    if params.get("identifiersType") != "SKU" or not 1 <= len(skus) <= 20:
        return _errors("InvalidInput", "1 to 20 SKU identifiers with identifiersType=SKU", 400)
    size_text = params.get("pageSize", "10")
    if not size_text.isdigit() or not 1 <= int(size_text) <= 20:
        return _errors("InvalidInput", "pageSize must be 1 to 20", 400)
    token = params.get("pageToken")
    if token is not None and (not token.startswith("p") or not token[1:].isdigit()):
        return _errors("InvalidInput", "bad pageToken", 400)
    found = [item for sku in skus if (item := _search_item(state, seller, sku)) is not None]
    size = state.spapi_search_paginate or int(size_text)
    start = 0 if token is None else int(token[1:])
    body: dict[str, Any] = {"numberOfResults": len(found), "items": found[start : start + size]}
    if start + size < len(found):
        body["pagination"] = {"nextToken": f"p{start + size}"}
    return JSONResponse(body)


def catalog_attributes(**values: Any) -> dict[str, Any]:
    """The `attributes` of a scripted catalog item: a text or number, or a list of them, each in
    the shape of Amazon's sample (`{value, language_tag?, marketplace_id}`)."""

    def entry(value: Any) -> dict[str, Any]:
        tag = {"language_tag": "en_IN"} if isinstance(value, str) else {}
        return {"value": value, "marketplace_id": MARKETPLACE_ID, **tag}

    return {
        name: [entry(v) for v in (value if isinstance(value, list) else [value])]
        for name, value in values.items()
    }


def catalog_images(count: int, *, swatch: bool = True) -> list[dict[str, Any]]:
    """The `images` of a scripted catalog item with `count` pictures. As in Amazon's sample each
    picture is there in two sizes; `swatch` adds the small colour picture."""
    variants = ["MAIN", *(f"PT{n:02d}" for n in range(1, 9))][:count]
    images = [
        {
            "variant": variant,
            "link": f"https://m.media-amazon.com/images/I/{variant}-{side}.jpg",
            "height": side,
            "width": side,
        }
        for variant in [*variants, *(["SWCH"] if swatch else [])]
        for side in (2560, 500)
    ]
    return [{"marketplaceId": MARKETPLACE_ID, "images": images}]


def _catalog_keywords(state: FakeState, request: Request) -> Response:
    """searchCatalogItems by keywords: `keywords` XOR `identifiers`; `classificationIds` only
    with keywords. Items come from `spapi_catalog_keywords {keyword: [items]}`; their
    `relationships`, `attributes` and `images` are left out unless `includedData` names them."""
    params = request.query_params
    if "keywords" not in params:
        return _errors("InvalidInput", "classificationIds needs keywords", 400)
    if "identifiers" in params:
        return _errors("InvalidInput", "keywords and identifiers are exclusive", 400)
    words = [w for w in params.get("keywords", "").split(",") if w]
    if not words or len(words) > 20:
        return _errors("InvalidInput", "1 to 20 keywords", 400)
    items: list[dict[str, Any]] = []
    for word in words:
        items += state.spapi_catalog_keywords.get(word, [])
    asked = params.get("includedData", "").split(",")
    if "attributes" in asked:
        mode = _market_fault(state, "catalog_facts_search")
        if (fault := _fault_reply(mode)) is not None:
            return fault
        if mode == "client_error":
            return _errors("InvalidInput", "Invalid includedData.", 400)
        if mode == "oversize":
            return JSONResponse({"items": [], "pad": "x" * OVERSIZE_PAGE})
    left_out = {"relationships", "attributes", "images"} - set(asked)
    items = [{k: v for k, v in item.items() if k not in left_out} for item in items]
    size_text = params.get("pageSize", "10")
    token = params.get("pageToken")
    if not size_text.isdigit() or not 1 <= int(size_text) <= 20:
        return _errors("InvalidInput", "pageSize must be 1 to 20", 400)
    if token is not None and (not token.startswith("k") or not token[1:].isdigit()):
        return _errors("InvalidInput", "bad pageToken", 400)
    size, start = int(size_text), 0 if token is None else int(token[1:])
    body: dict[str, Any] = {"numberOfResults": len(items), "items": items[start : start + size]}
    if start + size < len(items):
        body["pagination"] = {"nextToken": f"k{start + size}"}
    return JSONResponse(body)


def _record_body(state: FakeState, request: Request, raw: bytes) -> None:
    _record(state, request)
    state.calls[-1]["body_sha256"] = hashlib.sha256(raw).hexdigest()


async def _report_create(state: FakeState, request: Request) -> Response:
    raw = await request.body()
    _record_body(state, request, raw)
    refused = _token_auth(state, request)
    if refused is not None:
        return refused
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _errors("InvalidInput", "body is not JSON", 400)
    marketplaces = body.get("marketplaceIds") if isinstance(body, dict) else None
    if (
        not isinstance(body, dict)
        or body.get("reportType") not in REPORT_TYPES
        or not isinstance(marketplaces, list)
        or len(marketplaces) != 1
    ):
        return _errors("InvalidInput", "reportType and one marketplaceId are required", 400)
    report_id = state.spapi_report_id
    if report_id is None:
        report_id = str(50_000 + len(state.reports) + 1)
    state.reports[report_id] = {
        "type": body["reportType"],
        "states": list(state.spapi_report_states),
        "polls": 0,
    }
    return JSONResponse({"reportId": report_id}, status_code=202)


def _report_get(state: FakeState, request: Request) -> Response:
    _record(state, request)
    refused = _token_auth(state, request)
    if refused is not None:
        return refused
    report_id = request.path_params["report_id"]
    report = state.reports.get(report_id)
    if report is None:
        return _errors("NotFound", "The report was not found.", 404)
    states = report["states"]
    status = states[min(report["polls"], len(states) - 1)]
    report["polls"] += 1
    reply: dict[str, Any] = {
        "reportId": report_id,
        "reportType": report["type"],
        "processingStatus": status,
        "marketplaceIds": [MARKETPLACE_ID],
    }
    if status == "DONE":
        reply["reportDocumentId"] = f"amzn1.spdoc.1.4.eu.{report_id}"
    return JSONResponse(reply)


def merchant_listings_tsv(
    rows: list[Mapping[str, Any]],
    pad_to: int = 0,
    *,
    coding: str = "utf-8-sig",
    cut_empty: bool = False,
) -> bytes:
    """The merchant listings report a test scripts: a BOM, English headers, CRLF line ends.
    `coding` writes other bytes (no BOM), `cut_empty` leaves out a row's empty last cells."""
    lines = ["\t".join(REPORT_COLUMNS)]
    for n, row in enumerate(rows):
        cells = {
            "item-name": str(row.get("item_name", f"Listing {n}")),
            "item-description": "",
            "listing-id": f"L{n:08d}",
            "seller-sku": str(row.get("sku", "")),
            "price": str(row.get("price", "")),
            "quantity": "1",
            "open-date": "2026-11-01 10:00:00 IST",
            "asin1": str(row.get("asin", "")),
            "fulfillment-channel": "DEFAULT",
            "status": str(row.get("status", "Active")),
        }
        line = "\t".join(cells[c] for c in REPORT_COLUMNS)
        lines.append(line.rstrip("\t") if cut_empty else line)
    text = "\r\n".join(lines) + "\r\n"
    data = text.encode(coding)
    if len(data) < pad_to:  # a blank-SKU row whose description fills the rest
        filler = "\t" * 1 + "x" * (pad_to - len(data)) + "\t" * (len(REPORT_COLUMNS) - 2)
        data += (filler + "\r\n").encode("utf-8")
    return data


def _report_document(state: FakeState, request: Request, base: str) -> Response:
    _record(state, request)
    refused = _token_auth(state, request)
    if refused is not None:
        return refused
    document_id = request.path_params["document_id"]
    if not document_id.startswith("amzn1.spdoc.1.4.eu."):
        return _errors("NotFound", "The report document was not found.", 404)
    listings = state.spapi_catalog_listings
    body = merchant_listings_tsv(
        listings.get("rows") or [],
        listings.get("pad_to") or 0,
        coding=listings.get("coding") or "utf-8-sig",
        cut_empty=listings.get("cut_empty") is True,
    )
    compressed = listings.get("gzip") is True
    token = secrets.token_hex(8)
    state.report_served[token] = {
        "body": gzip.compress(body) if compressed else body,
        "content_type": listings.get("content_type") or "application/octet-stream",
    }
    reply: dict[str, Any] = {
        "reportDocumentId": document_id,
        "url": f"{base}/__report_docs/{token}?X-Amz-Expires=300&X-Amz-Signature={REPORT_SIGNATURE}",
    }
    if compressed:
        reply["compressionAlgorithm"] = "GZIP"
    return JSONResponse(reply)


_BOMB: list[bytes] = []


def _gzip_bomb() -> bytes:
    if not _BOMB:
        _BOMB.append(gzip.compress(b"\0" * GZIP_BOMB_BYTES, compresslevel=9))
    return _BOMB[0]


def _report_download(state: FakeState, request: Request) -> Response:
    """The pre-signed document link: 400 if a token is sent (S3 refuses the SP-API header), 403
    once expired (`spapi_report_expire_after n`), one-shot faults from `spapi_report_body`."""
    _record(state, request)
    if "x-amz-access-token" in request.headers:
        return Response(b"<Error><Code>InvalidArgument</Code></Error>", status_code=400)
    served = state.report_served.get(request.path_params["token"])
    if served is None:
        return Response(b"<Error><Code>AccessDenied</Code></Error>", status_code=403)
    state.report_downloads += 1
    expiry = state.spapi_report_expire_after
    if expiry is not None and state.report_downloads > expiry:
        return Response(b"<Error><Code>AccessDenied</Code></Error>", status_code=403)
    fault, state.spapi_report_body = state.spapi_report_body, None
    if fault == "redirect":
        return RedirectResponse("/__report_docs/elsewhere", status_code=302)
    if fault == "gzip_bomb":
        return Response(_gzip_bomb(), media_type="application/octet-stream")
    if fault == "corrupt_gzip":
        whole = gzip.compress(b"seller-sku\tprice\r\nA\t1\r\n" * 50)
        return Response(whole[: len(whole) // 2], media_type="application/octet-stream")
    if fault == "content_encoding":
        return Response(
            gzip.compress(served["body"]),
            media_type="text/tab-separated-values",
            headers={"content-encoding": "gzip"},
        )
    return Response(served["body"], headers={"content-type": served["content_type"]})


CONFIG_KEYS: Final = (
    "AMAZON_APP_ID",
    "AMAZON_CLIENT_ID",
    "AMAZON_CLIENT_SECRET",
    "AMAZON_OAUTH_REDIRECT_URI",
    "FLIPKART_CLIENT_ID",
    "FLIPKART_CLIENT_SECRET",
    "FLIPKART_OAUTH_REDIRECT_URI",
    # ADR-0020: the fake Google accepts the local API's client and redirect URI
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "DASHBOARD_BASE_URL",
)


def _dotenv(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    if not path.is_file():
        return found
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        found[key.strip()] = value.strip().strip("'\"")
    return found


def config_from_env(environ: Mapping[str, str], dotenv: Path) -> FakeConfig:
    """The credentials the local API uses, read the way the API reads them: the environment wins
    over `.env`; a blank or missing value keeps the fake's default. So the fake accepts exactly
    the client ids, secrets, redirect URIs and application id this checkout's API sends."""
    file_values = _dotenv(dotenv)
    values = {k: environ.get(k) or file_values.get(k) or "" for k in CONFIG_KEYS}
    base = FakeConfig()

    def pick(key: str, default: str) -> str:
        return values[key] or default

    return FakeConfig(
        amazon=FakeApp(
            pick("AMAZON_CLIENT_ID", base.amazon.client_id),
            pick("AMAZON_CLIENT_SECRET", base.amazon.client_secret),
            pick("AMAZON_OAUTH_REDIRECT_URI", base.amazon.redirect_uri),
        ),
        flipkart=FakeApp(
            pick("FLIPKART_CLIENT_ID", base.flipkart.client_id),
            pick("FLIPKART_CLIENT_SECRET", base.flipkart.client_secret),
            pick("FLIPKART_OAUTH_REDIRECT_URI", base.flipkart.redirect_uri),
        ),
        amazon_application_id=pick("AMAZON_APP_ID", base.amazon_application_id),
        google=FakeGoogleConfig(
            client_id=pick("GOOGLE_OAUTH_CLIENT_ID", base.google.client_id),
            client_secret=pick("GOOGLE_OAUTH_CLIENT_SECRET", base.google.client_secret),
            redirect_uri=(
                f"{values['DASHBOARD_BASE_URL'].rstrip('/')}/api/v1/auth/google/callback"
                if values["DASHBOARD_BASE_URL"]
                else base.google.redirect_uri
            ),
        ),
    )


def main(argv: list[str] | None = None) -> int:
    import os

    import uvicorn

    parser = argparse.ArgumentParser(description="The local fake marketplace (127.0.0.1 only).")
    parser.add_argument("--port", type=int, default=4020)
    args = parser.parse_args(argv)
    config = config_from_env(os.environ, Path.cwd() / ".env")
    # ADR-0020: the fake Google's issuer is its own origin (the local API sets GOOGLE_ISSUER to it)
    google = replace(config.google, issuer=f"http://127.0.0.1:{args.port}/google")
    config = replace(config, google=google)
    uvicorn.run(build_fake(config), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


# ---- v2-6 W3CA-21: getCatalogItem and getCompetitivePricing ----

CATALOG_ITEM_ROUTE: Final = "/catalog/2022-04-01/items/{asin}"
COMPETITIVE_PRICE_ROUTE: Final = "/products/pricing/v0/competitivePrice"
ITEM_OFFERS_ROUTE: Final = "/products/pricing/v0/items/{asin}/offers"
MARKET_OPS: Final = frozenset(
    {
        "catalog_facts_search",
        "catalog_item_get",
        "pricing_competitive_get",
        "pricing_item_offers_get",
    }
)
MARKET_FAULTS: Final = frozenset({"403", "429", "500", "client_error", "non_inr", "oversize"})
OVERSIZE_PAGE: Final = 4 * 1024 * 1024 + 1
ITEM_CONDITIONS: Final = frozenset({"New", "Used", "Collectible", "Refurbished", "Club"})
FAKE_PRICE_SELLER: Final = "A3FAKEPRICESELLER"
_FAKE_ASIN: Final = re.compile(r"[A-Z0-9]{10}", re.ASCII)
# a JSON number's text (the fake writes amounts raw, so `499.50` reaches the client as is)
_JSON_NUMBER: Final = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?", re.ASCII)


def _market_control(state: FakeState, body: dict[str, Any]) -> None:
    items = body.get("spapi_catalog_item")
    if isinstance(items, dict):
        state.spapi_catalog_item.update(
            {str(k): dict(v) for k, v in items.items() if isinstance(v, dict)}
        )
    pricing = body.get("spapi_pricing")
    if isinstance(pricing, dict):
        for asin, spec in pricing.items():
            if isinstance(spec, dict):
                state.spapi_pricing[str(asin)] = {k: str(v) for k, v in spec.items()}
    offers = body.get("spapi_item_offers")
    if isinstance(offers, dict):
        state.spapi_item_offers.update(
            {str(k): dict(v) for k, v in offers.items() if isinstance(v, dict)}
        )
    fails = body.get("spapi_market_fail")
    if isinstance(fails, dict):
        for op, spec in fails.items():
            mode, times = (
                (spec.get("mode"), spec.get("times")) if isinstance(spec, dict) else (spec, None)
            )
            if op in MARKET_OPS and str(mode) in MARKET_FAULTS:
                state.spapi_market_fail[op] = [str(mode), times if isinstance(times, int) else None]


def _market_fault(state: FakeState, op: str) -> str | None:
    """The scripted fault for `op` on this call (a counted fault is used up)."""
    found = state.spapi_market_fail.get(op)
    if found is None:
        return None
    mode, left = found
    if left is not None:
        if left <= 0:
            del state.spapi_market_fail[op]
            return None
        found[1] = left - 1
    return str(mode)


def _fault_reply(mode: str | None) -> Response | None:
    if mode == "403":
        return _errors("Unauthorized", "Access to requested resource is denied.", 403)
    if mode == "429":
        reply = _errors("QuotaExceeded", "You exceeded your quota for the requested resource.", 429)
        reply.headers["Retry-After"] = "1"
        return reply
    if mode == "500":
        return _errors("InternalFailure", "We encountered an internal error.", 500)
    return None


def _catalog_item_get(state: FakeState, request: Request) -> Response:
    refused = _read_auth(state, request)
    if refused is not None:
        return refused
    mode = _market_fault(state, "catalog_item_get")
    if (fault := _fault_reply(mode)) is not None:
        return fault
    asin = request.path_params.get("asin", "")
    if mode == "client_error" or not _FAKE_ASIN.fullmatch(asin):
        return _errors("InvalidInput", "Invalid ASIN.", 400)
    item = state.spapi_catalog_item.get(asin)
    if item is None:
        return _errors("NotFound", f"Requested item '{asin}' not found.", 404)
    return JSONResponse({"asin": asin, **item})


def _item_offers(state: FakeState, request: Request) -> Response:
    refused = _token_auth(state, request)
    if refused is not None:
        return refused
    mode = _market_fault(state, "pricing_item_offers_get")
    if (fault := _fault_reply(mode)) is not None:
        return fault
    params = request.query_params
    asin = request.path_params.get("asin", "")
    if not params.get("MarketplaceId") or params.get("ItemCondition") not in ITEM_CONDITIONS:
        return _errors("InvalidInput", "MarketplaceId and ItemCondition are required", 400)
    if mode == "client_error" or not _FAKE_ASIN.fullmatch(asin):
        return _errors("InvalidInput", "Invalid ASIN.", 400)
    payload = {
        "marketplaceId": params["MarketplaceId"],
        "ASIN": asin,
        "ItemCondition": params["ItemCondition"],
        "status": "Success",
        "Identifier": {"MarketplaceId": params["MarketplaceId"], "ASIN": asin},
        "Summary": {"TotalOfferCount": 0},
        "Offers": [],
        **state.spapi_item_offers.get(asin, {}),
    }
    return JSONResponse({"payload": payload})


def _price_entry(asin: str, spec: Mapping[str, str] | None, *, mode: str | None) -> dict[str, Any]:
    status = "ClientError" if mode == "client_error" else (spec or {}).get("status", "Success")
    prices: list[dict[str, Any]] = []
    if spec is not None and "amount" in spec:
        currency = "USD" if mode == "non_inr" else spec.get("currency", "INR")
        prices.append(
            {
                "CompetitivePriceId": "1",
                "condition": spec.get("condition", "New"),
                "offerType": "B2C",
                "sellerId": FAKE_PRICE_SELLER,
                "belongsToRequester": False,
                "Price": {"ListingPrice": {"CurrencyCode": currency, "Amount": f"@@{asin}@@"}},
            }
        )
    return {
        "status": status,
        "ASIN": asin,
        "Product": {
            "Identifiers": {"MarketplaceASIN": {"MarketplaceId": "A21TJRUUN4KGV", "ASIN": asin}},
            "CompetitivePricing": {
                "CompetitivePrices": prices,
                "NumberOfOfferListings": [{"condition": "New", "Count": len(prices)}],
            },
        },
    }


def _competitive_price(state: FakeState, request: Request) -> Response:
    refused = _token_auth(state, request)
    if refused is not None:
        return refused
    mode = _market_fault(state, "pricing_competitive_get")
    if (fault := _fault_reply(mode)) is not None:
        return fault
    params = request.query_params
    asins = [a for a in params.get("Asins", "").split(",") if a]
    if not params.get("MarketplaceId") or params.get("ItemType") != "Asin":
        return _errors("InvalidInput", "MarketplaceId and ItemType=Asin are required", 400)
    if not 1 <= len(asins) <= 20 or not all(_FAKE_ASIN.fullmatch(a) for a in asins):
        return _errors("InvalidInput", "1 to 20 ASINs are required", 400)
    if {"Skus", "SellerSKU", "sellerId"} & set(params):
        return _errors("InvalidInput", "the fake reads ASINs only", 400)
    text = json.dumps(
        {"payload": [_price_entry(a, state.spapi_pricing.get(a), mode=mode) for a in asins]}
    )
    for asin in asins:
        amount = (state.spapi_pricing.get(asin) or {}).get("amount", "0")
        if not _JSON_NUMBER.fullmatch(amount):
            return _errors("InternalFailure", "the fake was scripted a non-number amount", 500)
        text = text.replace(f'"@@{asin}@@"', amount)
    return Response(text, media_type="application/json")


if __name__ == "__main__":
    raise SystemExit(main())
