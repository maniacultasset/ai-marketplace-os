"""The catalog fields report (V2 week 2 T01): which fields the marketplace fills in its catalogue,
offer, price and listing answers for the products a few search words find, or for given products,
so research relies only on what is there. `python -m app.workers.catalog_fields --tenant-id T
--account ID (--word W | --asin A | --sku S) ... --confirm` runs it; the staff CLI's
`ops catalog-fields --tenant-slug S ...` hands over to it (a worker process, as
`ops amazon-check`: the CLI never imports the decrypt path).

The reads, each through the shared SP-API client and the account's own limiter buckets (`RATES`):
- for each `--word`: one page of searchCatalogItems; its first `PER_WORD` products are read as if
  given with `--asin`, a product two words find only once;
- for each `--asin`: getCatalogItem with attributes, images and the family, and getItemOffers;
- for all of them: getCompetitivePricing, at most 20 products a call;
- for each `--sku` (the account's own listing): getListingsItem as a listing snapshot asks it.

Guards:
- It does not start without `--tenant-id`, `--account` (the account's id, never a default),
  1 to `MAX_PRODUCTS` products (a word counts as `PER_WORD`) and `--confirm`. The account must
  be an active Amazon account of the tenant.
- Reads only: `CappedGets` refuses every method but GET before it is sent.
- The hard cap is the planned calls (for the most the words can find) plus `EXTRA_TRIES` for
  repeats after a throttle. It is printed before anything is opened, and counted where a request
  leaves, so a repeat counts too.
- A refused or throttled read is not asked again for the next words or products.
- The access token is the stored one, opened in memory. A refused token is an answer: it is never
  refreshed here, so the account row does not change.

It prints counts and field names only: a name is a key of the reply that looks like one
(`FIELD_NAME`), never a value, so no word, title, price, product, SKU or seller id is printed; the
client's log lines are off for the run. Nothing the marketplace answers is stored. Two technical
rows are written, as on every marketplace call: the limiter's counters and one `audit_log` row
that the account's token was used (`marketplace_account.credential_used`).

A field counts as filled when it holds something for this marketplace: a value (0 and false are
values), not an empty text, list or object, and not only a marketplace or language name.

| outcome                              | stream | exit |
|--------------------------------------|--------|------|
| every read answered (a product the marketplace does not know is an answer) | stdout | 0 |
| a read failed, or the cap stopped it | stdout | 1    |
| any other failure                    | stderr | 1    |
| bad arguments, no `--confirm`        | stderr | 2    |
| the account is not an active Amazon account of the tenant | stderr | 3 |
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import httpx

from app.adapters.amazon import constants as c
from app.adapters.amazon.client import (
    ASIN_RE,
    KEYWORD_MAX_LENGTH,
    SpApiClient,
    SpApiResponse,
    validate_sku,
)
from app.adapters.amazon.endpoint import spapi_endpoint_errors
from app.adapters.base import AdapterError, AuthExpired, PermissionDenied, RateLimited
from app.adapters.oauth.http import make_transport
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.request_context import new_request_id, request_context
from app.repositories.uow import tenant_uow
from app.workers.adapters import WorkerTokenSource
from app.workers.amazon_check import FreshToken, GetOnlyTransport
from app.workers.outbound_limiter import PgOutboundLimiter

__all__ = ["CallCapReached", "CappedGets", "FieldsReport", "call_cap", "count_fields", "filled"]

LABEL: Final = "catalog fields"
MAX_PRODUCTS: Final = 20  # ASINs, SKUs and what the words may find, together
PER_WORD: Final = 5  # the first products of one search
EXTRA_TRIES: Final = 10
EXIT_REFUSED: Final = 3
# everything a catalogue read documents but `vendorDetails`, which is for vendors
INCLUDED: Final = ",".join(sorted(c.CATALOG_INCLUDED_DATA - {"vendorDetails"}))
FIELD_NAME: Final = re.compile(r"(?=.*[a-z])[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
MARKET_KEYS: Final = ("marketplaceId", "marketplace_id", "MarketplaceId")
NO_FIELD: Final = frozenset({*MARKET_KEYS, "language_tag"})  # say where a value is for, no value
DEPTH: Final = 3  # `attributes.purchasable_offer.maximum_retail_price`
MAX_DEPTH: Final = 20

Path = tuple[str, ...]


class CallCapReached(RuntimeError):  # noqa: N818 - names the outcome, as `WriteRefused`
    """The run's hard cap on calls. The request was not sent."""


class CappedGets(GetOnlyTransport):
    """`GetOnlyTransport` that also refuses the GET after the `cap`th."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None, *, cap: int) -> None:
        super().__init__(inner)
        self.cap = cap

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method.upper() == "GET" and self.methods["GET"] >= self.cap:
            raise CallCapReached(f"the cap of {self.cap} calls is reached")
        return await super().handle_async_request(request)


def _batches(asins: Sequence[str]) -> list[list[str]]:
    size = c.COMPETITIVE_PRICE_MAX_ASINS
    return [list(asins[i : i + size]) for i in range(0, len(asins), size)]


def _price_calls(products: int) -> int:
    return len(range(0, products, c.COMPETITIVE_PRICE_MAX_ASINS))


def _most(asins: Sequence[str], words: Sequence[str]) -> int:
    """The most products a run may read: the given ones and all the words may find."""
    return len(asins) + PER_WORD * len(words)


def _planned(asins: Sequence[str], skus: Sequence[str], words: Sequence[str] = ()) -> int:
    most = _most(asins, words)
    return len(words) + 2 * most + _price_calls(most) + len(skus)


def call_cap(asins: Sequence[str], skus: Sequence[str], words: Sequence[str] = ()) -> int:
    """The most calls one run may send, repeats included."""
    return _planned(asins, skus, words) + EXTRA_TRIES


def plan_line(asins: Sequence[str], skus: Sequence[str], words: Sequence[str] = ()) -> str:
    most = _most(asins, words)
    search, up_to = (f"{len(words)} search, up to ", "up to ") if words else ("", "")
    return (
        f"{LABEL}: {search}{most} catalogue, {most} offer, {_price_calls(most)} price and "
        f"{len(skus)} listing read(s): {up_to}{_planned(asins, skus, words)} call(s) planned, "
        f"never more than {call_cap(asins, skus, words)}. Reads only, no answer is stored."
    )


# ---- what is filled ----


def _paths(value: Any, marketplace_id: str, depth: int = 0) -> set[Path] | None:
    """The path of every filled field in `value`, or None when it holds nothing."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, dict | list) or depth >= MAX_DEPTH:
        return set()
    found: set[Path] = set()
    held = False
    if isinstance(value, list):
        for row in value:
            inner = _paths(row, marketplace_id, depth + 1)
            if inner is not None:
                held = True
                found |= inner
        return found if held else None
    if any(value.get(key, marketplace_id) != marketplace_id for key in MARKET_KEYS):
        return None  # said for another marketplace
    for name, below in value.items():
        if name in NO_FIELD:
            continue
        inner = _paths(below, marketplace_id, depth + 1)
        if inner is None:
            continue
        held = True
        if isinstance(name, str) and FIELD_NAME.fullmatch(name):
            found.add((name,))
            found |= {(name, *path) for path in inner}
    return found if held else None


def filled(value: Any, marketplace_id: str) -> set[Path]:
    """The path of every field `value` holds something in, each once (lists have no place in
    it). Names only: a key that does not look like a field name is left out."""
    return _paths(value, marketplace_id) or set()


# ---- the report ----


@dataclass
class Answers:
    """What one kind of read came back with."""

    name: str
    asked: int
    depth: int = DEPTH
    answered: int = 0
    fields: Counter[Path] = field(default_factory=Counter)
    problems: Counter[str] = field(default_factory=Counter)

    def add(self, value: Any, marketplace_id: str) -> None:
        self.answered += 1
        self.fields.update(filled(value, marketplace_id))

    def lines(self) -> list[str]:
        why = "".join(f", {what} {n}" for what, n in sorted(self.problems.items()))
        out = [f"{self.name}: {self.answered} of {self.asked} answered{why}"]
        for path, n in sorted(self.fields.items()):
            if len(path) <= self.depth:
                out.append(f"  {'.'.join(path)}: {n} of {self.answered}")
        return out


NOT_FOUND: Final = "not found"


@dataclass
class FieldsReport:
    search: Answers
    catalogue: Answers
    offers: Answers
    price: Answers
    listing: Answers
    # products with each of the three fields that may hold a maximum retail price
    mrp: int = 0
    found: int = 0  # products the words found, each once
    capped: bool = False

    @property
    def kinds(self) -> tuple[Answers, ...]:
        return (self.catalogue, self.offers, self.price, self.listing)

    @property
    def complete(self) -> bool:
        return not self.capped and all(
            kind.answered + kind.problems[NOT_FOUND] == kind.asked
            for kind in (self.search, *self.kinds)
        )

    def render(self, calls: int) -> str:
        lines: list[str] = []
        if self.search.asked:
            none = self.search.answered and not self.found
            lines += self.search.lines()
            lines.append(
                f"products found: {self.found}"
                + (". Nothing to count, try other words." if none else "")
            )
        lines += [line for kind in self.kinds if kind.asked for line in kind.lines()]
        if self.catalogue.asked:
            listed = self.catalogue.fields[("attributes", "list_price")]
            offered = self.offers.fields[("Summary", "ListPrice")]
            lines += [
                "maximum retail price, the three fields apart:",
                f"  maximum_retail_price in the catalogue: {self.mrp} of {self.catalogue.answered}",
                f"  list_price in the catalogue: {listed} of {self.catalogue.answered}",
                f"  ListPrice in the offers: {offered} of {self.offers.answered}",
            ]
        end = "the cap stopped the run" if self.capped else "done"
        lines.append(f"{LABEL}: {end}, {calls} call(s) sent")
        return "".join(f"{line}\n" for line in lines)


# ---- the reads ----

Read = Callable[[], Awaitable[SpApiResponse]]


async def _ask(kind: Answers, read: Read, products: int = 1) -> tuple[bool, SpApiResponse | None]:
    """One read: (go on with this kind, its 200 reply)."""
    try:
        reply = await read()
    except AdapterError as exc:
        code = exc.report.error_code
        name = type(exc).__name__ if code is None else f"{type(exc).__name__} ({code.value})"
        kind.problems[name] += products
        return not isinstance(exc, AuthExpired | PermissionDenied | RateLimited), None
    if reply.status != 200:
        kind.problems[NOT_FOUND if reply.status == 404 else f"status {reply.status}"] += products
        return True, None
    return True, reply


def _part(body: Any, *names: str) -> Any:
    for name in names:
        body = body.get(name) if isinstance(body, Mapping) else None
    return body


async def _search(client: SpApiClient, report: FieldsReport, words: Sequence[str]) -> list[str]:
    """The first products each word finds, each once."""
    found: dict[str, None] = {}
    for word in words:

        async def search(word: str = word) -> SpApiResponse:
            return await client.search_catalog_keywords(
                [word], page_size=PER_WORD, max_pages=1, included="summaries"
            )

        go_on, reply = await _ask(report.search, search)
        if reply is not None:
            report.search.answered += 1
            items = _part(reply.json, "items")
            asins = [_part(row, "asin") for row in items] if isinstance(items, list) else []
            good = [a for a in asins if isinstance(a, str) and ASIN_RE.fullmatch(a)]
            found.update(dict.fromkeys(good[:PER_WORD]))
        if not go_on:
            break
    return list(found)


async def _reads(
    client: SpApiClient, report: FieldsReport, asins: list[str], skus: list[str], market: str
) -> None:
    for asin in asins:

        async def item(asin: str = asin) -> SpApiResponse:
            return await client.get_catalog_item(asin, included=INCLUDED)

        go_on, reply = await _ask(report.catalogue, item)
        if reply is not None and isinstance(reply.json, dict):
            body = {k: v for k, v in reply.json.items() if k != "asin"}
            report.catalogue.add(body, market)
            paths = filled(body.get("attributes"), market)
            report.mrp += any("maximum_retail_price" in path for path in paths)
        if not go_on:
            break
    for asin in asins:

        async def offers(asin: str = asin) -> SpApiResponse:
            return await client.get_item_offers(asin)

        go_on, reply = await _ask(report.offers, offers)
        if reply is not None:
            report.offers.add(_part(reply.json, "payload"), market)
        if not go_on:
            break
    for batch in _batches(asins):

        async def prices(batch: list[str] = batch) -> SpApiResponse:
            return await client.get_competitive_pricing(batch)

        go_on, reply = await _ask(report.price, prices, len(batch))
        rows = _part(reply.json, "payload") if reply is not None else None
        by_asin = (
            {_part(r, "ASIN"): r for r in rows if isinstance(r, dict)}
            if isinstance(rows, list)
            else {}
        )
        for asin in batch if reply is not None else ():
            row = by_asin.get(asin)
            if _part(row, "status") == "Success":
                report.price.add(_part(row, "Product"), market)
            else:
                report.price.problems["no price answer"] += 1
        if not go_on:
            break
    for sku in skus:

        async def listing(sku: str = sku) -> SpApiResponse:
            return await client.get(sku, offers=True)

        go_on, reply = await _ask(report.listing, listing)
        if reply is not None and isinstance(reply.json, dict):
            report.listing.add({k: v for k, v in reply.json.items() if k != "sku"}, market)
        if not go_on:
            break


async def count_fields(
    client: SpApiClient,
    asins: Sequence[str],
    skus: Sequence[str],
    words: Sequence[str] = (),
    *,
    marketplace_id: str,
) -> FieldsReport:
    """Every read of one run, counted. A failed read is counted and never raises."""
    report = FieldsReport(
        Answers("search", len(words)),
        Answers("catalogue", len(asins)),
        Answers("offers", len(asins)),
        Answers("price", len(asins), depth=5),
        Answers("listing", len(skus)),
    )
    try:
        found = await _search(client, report, words)
        report.found = len(found)
        products = list(dict.fromkeys([*asins, *found]))
        for kind in (report.catalogue, report.offers, report.price):
            kind.asked = len(products)
        await _reads(client, report, products, list(skus), marketplace_id)
    except CallCapReached:
        report.capped = True
    return report


# ---- the entrypoint ----


class AccountRefused(Exception):  # noqa: N818 - an outcome of this command
    """The account is not an active Amazon account of the tenant."""


async def open_client(
    tenant_id: uuid.UUID, account_id: uuid.UUID, transport: httpx.AsyncBaseTransport
) -> SpApiClient:
    """The shared SP-API client on the account's own limiter buckets, its stored access token
    opened in memory and never refreshed (`FreshToken`)."""
    settings = get_settings()
    async with tenant_uow(tenant_id) as uow:
        account = await uow.marketplace_accounts.active_by_id(account_id)
    if account is None or account.marketplace != "amazon" or account.status != "active":
        raise AccountRefused
    if spapi_endpoint_errors(
        settings.amazon_spapi_endpoint,
        use_sandbox=settings.amazon_use_sandbox,
        app_env=settings.app_env,
    ):
        raise ValueError("AMAZON_SPAPI_ENDPOINT does not match AMAZON_USE_SANDBOX")
    token = await WorkerTokenSource(tenant_id, account_id).get()
    return SpApiClient(
        endpoint=settings.amazon_spapi_endpoint,
        marketplace_id=settings.amazon_marketplace_id,
        seller_id=account.seller_id,
        tokens=FreshToken(token),
        limiter=PgOutboundLimiter("amazon", account_id, rates=c.RATES),
        transport=transport,
    )


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a UUID") from None


def _asin(value: str) -> str:
    if not ASIN_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("--asin must be 10 of [A-Z0-9]")
    return value


def _sku(value: str) -> str:
    if not validate_sku(value):  # the message never echoes it
        raise argparse.ArgumentTypeError("--sku must be a seller SKU of 1 to 40 characters")
    return value


def _word(value: str) -> str:
    word = value.strip()
    # what the client would refuse, said before anything is opened; the message never echoes it
    if not word or not word.isprintable() or "," in word or len(word) > KEYWORD_MAX_LENGTH:
        raise argparse.ArgumentTypeError(
            f"--word must be 1 to {KEYWORD_MAX_LENGTH} characters with no comma"
        )
    return word


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.workers.catalog_fields")
    parser.add_argument("--tenant-id", type=_uuid, required=True)
    parser.add_argument("--account", type=_uuid, required=True)
    parser.add_argument("--word", type=_word, action="append", default=[])
    parser.add_argument("--asin", type=_asin, action="append", default=[])
    parser.add_argument("--sku", type=_sku, action="append", default=[])
    parser.add_argument("--confirm", action="store_true", required=True)
    return parser


async def _main(
    args: argparse.Namespace, asins: list[str], skus: list[str], words: list[str]
) -> int:
    from app.db.session import dispose_engine

    transport = CappedGets(make_transport(), cap=call_cap(asins, skus, words))
    client: SpApiClient | None = None
    try:
        with request_context(new_request_id()):
            sys.stdout.write(plan_line(asins, skus, words) + "\n")
            sys.stdout.flush()
            client = await open_client(args.tenant_id, args.account, transport)
            report = await count_fields(
                client, asins, skus, words, marketplace_id=get_settings().amazon_marketplace_id
            )
    except AccountRefused:
        sys.stderr.write(
            f"{LABEL}: refused. This brand has no connected Amazon account with that id. "
            "Connect Amazon for the brand, then run again.\n"
        )
        return EXIT_REFUSED
    except Exception as exc:  # the class only, never the message
        sys.stderr.write(f"{LABEL}: failed ({type(exc).__name__})\n")
        return 1
    finally:
        if client is not None:
            await client.aclose()
        await transport.close()
        await dispose_engine()
    sys.stdout.write(report.render(transport.methods["GET"]))
    return 0 if report.complete else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    asins, skus = list(dict.fromkeys(args.asin)), list(dict.fromkeys(args.sku))
    words = list(dict.fromkeys(args.word))
    if not 1 <= _most(asins, words) + len(skus) <= MAX_PRODUCTS:
        parser.error(
            f"give 1 to {MAX_PRODUCTS} products (--asin and --sku together, "
            f"{PER_WORD} for each --word)"
        )
    configure_logging(get_settings())
    logging.getLogger("app").setLevel(logging.WARNING)  # the output is counts and names only
    return asyncio.run(_main(args, asins, skus, words))


if __name__ == "__main__":
    raise SystemExit(main())
