"""V2 week 2 T01: the catalog fields report (`app.workers.catalog_fields`, `ops catalog-fields`)
over the in-process fake: what it counts, that it only reads, its hard cap on calls, and that
neither a value nor an id reaches its output. No database: the account and its token are stubs."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app import cli
from app.adapters.amazon import constants as c
from app.core.config import get_settings
from app.workers import catalog_fields as job
from app.workers.amazon_check import WriteRefused
from pydantic import SecretStr
from tests.adapters.amazon_support import CountingLimiter, spapi_client
from tests.support.fake_marketplace import build_fake, issue_token

MARKET = "A21TJRUUN4KGV"
SANDBOX = "https://sandbox.sellingpartnerapi-eu.amazon.com"
TENANT, ACCOUNT = uuid.uuid4(), uuid.uuid4()
SELLER = "A1FIELDSSELLER"
FULL, BARE, GONE = "B0FULL0001", "B0BARE0001", "B0GONE0001"
SKU = "TEE-SECRET-1"
TITLE = "Zanzibar Oversized Tee"
PRICE = "1234.56"
WORD, WORD2 = "zanzibar oversized t shirt", "zanzibar kurta set"
SECRETS = (
    WORD,
    WORD2,
    TITLE,
    "Zanzibar",
    PRICE,
    "1234",
    SELLER,
    "A3OTHERSELLER",
    FULL,
    BARE,
    GONE,
    SKU,
)
# what no output may hold: the run's own ids too
IDS = (*SECRETS, str(TENANT), str(ACCOUNT))


def _here(**values: Any) -> list[dict[str, Any]]:
    return [{"marketplaceId": MARKET, **values}]


def _attribute(value: Any) -> list[dict[str, Any]]:
    return [{"value": value, "language_tag": "en_IN", "marketplace_id": MARKET}]


def _money(amount: str = PRICE) -> dict[str, Any]:
    return {"CurrencyCode": "INR", "Amount": float(amount)}


FULL_ITEM: dict[str, Any] = {
    "summaries": _here(itemName=TITLE, brand="Zanzibar"),
    "images": _here(images=[{"variant": "MAIN", "link": "https://images.example.test/a.jpg"}]),
    "relationships": _here(relationships=[{"type": "VARIATION", "parentAsins": ["B0PARENT01"]}]),
    "attributes": {
        "item_name": _attribute(TITLE),
        "fabric_type": _attribute("Cotton"),
        "list_price": [{"currency": "INR", "value": 1234.56, "marketplace_id": MARKET}],
        "purchasable_offer": [
            {
                "marketplace_id": MARKET,
                "maximum_retail_price": [{"schedule": [{"value_with_tax": 1234.56}]}],
            }
        ],
        "bullet_point": _attribute("  "),
        "color": [{"value": "Red", "marketplace_id": "ATVPDKIKX0DER"}],
        "material": [{"language_tag": "en_IN", "marketplace_id": MARKET}],
    },
}
BARE_ITEM: dict[str, Any] = {
    "summaries": _here(itemName=TITLE),
    "images": _here(images=[]),
    "attributes": {"item_name": _attribute(TITLE)},
}
OFFERS: dict[str, Any] = {
    "Summary": {"TotalOfferCount": 1, "ListPrice": _money(), "BuyBoxPrices": []},
    "Offers": [{"SellerId": "A3OTHERSELLER", "ListingPrice": _money()}],
}


async def _script(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


@pytest.fixture
async def fake() -> Any:
    app = build_fake()
    await _script(
        app,
        spapi_catalog_item={FULL: FULL_ITEM, BARE: BARE_ITEM},
        spapi_item_offers={FULL: OFFERS},
        spapi_pricing={FULL: {"amount": PRICE}},
    )
    app.state.fake.spapi_items[(SELLER, SKU)] = {
        "productType": "SHIRT",
        "attributes": {"item_name": _attribute(TITLE)},
        "issues": [],
    }
    return app


async def _count(
    app: Any, asins: list[str], skus: list[str], cap: int = 99, words: tuple[str, ...] = ()
) -> Any:
    transport = job.CappedGets(httpx.ASGITransport(app), cap=cap)
    client = spapi_client(app, transport=transport, seller_id=SELLER)
    report = await job.count_fields(client, asins, skus, words, marketplace_id=MARKET)
    await client.aclose()
    assert transport.methods["GET"] == len(app.state.fake.calls)
    return report


def _lines(report: Any) -> list[str]:
    return [line.strip() for line in report.render(0).splitlines()]


# ---- what is counted ----


async def test_counts_the_fields_each_answer_fills(fake: Any) -> None:
    report = await _count(fake, [FULL, BARE, GONE], [SKU])
    lines = _lines(report)
    assert "catalogue: 2 of 3 answered, not found 1" in lines
    for line in (
        "attributes.item_name: 2 of 2",
        "attributes.fabric_type: 1 of 2",
        "summaries.brand: 1 of 2",
        "images.images.link: 1 of 2",
        "relationships.relationships.parentAsins: 1 of 2",
        "attributes.purchasable_offer.maximum_retail_price: 1 of 2",
        "offers: 3 of 3 answered",
        "Summary.ListPrice.Amount: 1 of 3",
        "Offers.SellerId: 1 of 3",
        "Summary.TotalOfferCount: 3 of 3",  # 0 is an answer
        "CompetitivePricing.CompetitivePrices.Price.ListingPrice.Amount: 1 of 3",
        "listing: 1 of 1 answered",
    ):
        assert line in lines, line
    text = "\n".join(lines)
    # blank, another marketplace's, or only a language: not filled
    for name in ("bullet_point", "color", "material", "BuyBoxPrices", "language_tag"):
        assert name not in text, name
    assert report.complete


async def test_the_three_mrp_fields_are_counted_apart(fake: Any) -> None:
    listed = {"attributes": {"list_price": FULL_ITEM["attributes"]["list_price"]}}
    await _script(fake, spapi_catalog_item={"B0LISTED01": listed, "B0LISTED02": listed})
    lines = _lines(await _count(fake, [FULL, BARE, "B0LISTED01", "B0LISTED02"], []))
    at = lines.index("maximum retail price, the three fields apart:")
    assert lines[at + 1 : at + 4] == [
        "maximum_retail_price in the catalogue: 1 of 4",
        "list_price in the catalogue: 3 of 4",
        "ListPrice in the offers: 1 of 4",
    ]


async def test_it_asks_for_attributes_images_and_the_family(fake: Any) -> None:
    await _count(fake, [FULL], [SKU])
    item, offers, price, listing = fake.state.fake.calls
    asked = httpx.QueryParams(item["query"])["includedData"].split(",")
    assert {"attributes", "images", "relationships", "salesRanks"} <= set(asked)
    assert "vendorDetails" not in asked
    assert offers["path"] == f"/products/pricing/v0/items/{FULL}/offers"
    assert dict(httpx.QueryParams(offers["query"])) == {
        "MarketplaceId": MARKET,
        "ItemCondition": "New",
    }
    assert price["path"] == c.COMPETITIVE_PRICE_PATH
    assert listing["path"].endswith(SKU)


def _found(*asins: str) -> list[dict[str, Any]]:
    return [{"asin": asin, "summaries": _here(itemName=TITLE)} for asin in asins]


async def test_words_find_the_products_that_are_counted(fake: Any) -> None:
    """A product both words find is read once. A row that is no product number is left out."""
    results = {WORD: _found(FULL, BARE, "not-an-asin"), WORD2: _found(BARE, GONE)}
    await _script(fake, spapi_catalog_keywords=results)
    report = await _count(fake, [], [], words=(WORD, WORD2))
    lines = _lines(report)
    assert lines[:3] == [
        "search: 2 of 2 answered",
        "products found: 3",
        "catalogue: 2 of 3 answered, not found 1",
    ]
    at = lines.index("maximum retail price, the three fields apart:")
    assert lines[at + 1 : at + 4] == [
        "maximum_retail_price in the catalogue: 1 of 2",
        "list_price in the catalogue: 1 of 2",
        "ListPrice in the offers: 1 of 3",
    ]
    searches = [x for x in fake.state.fake.calls if "keywords" in (x["query"] or "")]
    assert [httpx.QueryParams(x["query"])["keywords"] for x in searches] == [WORD, WORD2]
    assert len(fake.state.fake.calls) == 2 + 3 + 3 + 1
    assert report.complete


async def test_only_the_first_products_of_a_word_are_read(fake: Any) -> None:
    many = _found(*(f"B0MANY{n:04d}" for n in range(12)))
    await _script(fake, spapi_catalog_keywords={WORD: many})
    report = await _count(fake, [], [], words=(WORD,))
    assert report.catalogue.asked == job.PER_WORD == 5
    assert len(fake.state.fake.calls) == 1 + 5 + 5 + 1  # one page of the search, no more


async def test_a_word_and_a_given_product_are_counted_together(fake: Any) -> None:
    await _script(fake, spapi_catalog_keywords={WORD: _found(FULL)})
    lines = _lines(await _count(fake, [FULL, BARE], [], words=(WORD,)))
    assert "products found: 1" in lines and "catalogue: 2 of 2 answered" in lines


async def test_no_product_found_says_so(fake: Any) -> None:
    report = await _count(fake, [], [], words=(WORD,))
    assert _lines(report)[:2] == [
        "search: 1 of 1 answered",
        "products found: 0. Nothing to count, try other words.",
    ]
    assert len(fake.state.fake.calls) == 1 and report.complete


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (None, set()),
        ({}, set()),
        ({"a": [], "b": {}, "c": "", "d": [None, {}]}, set()),
        ({"a": 0, "b": False}, {("a",), ("b",)}),
        ({"a": [{"b": 1}, {"c": 2}]}, {("a",), ("a", "b"), ("a", "c")}),
        ({"a": [{"marketplace_id": "ELSEWHERE", "b": 1}]}, set()),
        # a key that does not look like a field name is never a name in the output
        ({"B0FULL0001": 1, "two words": 1, "ok": {"x-y": 1}}, {("ok",)}),
    ],
)
def test_filled(value: Any, want: set[tuple[str, ...]]) -> None:
    assert job.filled(value, MARKET) == want


# ---- the guards ----


async def test_guard_only_gets_leave(fake: Any) -> None:
    """Guard: the reads are GETs, and a write through the same transport is refused unsent."""
    await _script(fake, spapi_catalog_keywords={WORD: _found(FULL)})
    await _count(fake, [FULL, BARE], [SKU], words=(WORD,))
    assert {call["method"] for call in fake.state.fake.calls} == {"GET"}
    fake.state.fake.calls.clear()
    client = spapi_client(fake, transport=job.CappedGets(httpx.ASGITransport(fake), cap=9))
    with pytest.raises(WriteRefused):
        await client.put("SKU-1", {"productType": "SHIRT", "attributes": {}})
    with pytest.raises(WriteRefused):
        await client.create_report(c.MERCHANT_LISTINGS_REPORT)
    assert fake.state.fake.calls == []


async def test_guard_the_cap_counts_every_repeat(fake: Any) -> None:
    """Guard: a throttled call is sent again by the client; each try counts toward the cap."""
    await _script(fake, spapi_market_fail={"catalog_item_get": {"mode": "429", "times": 2}})
    report = await _count(fake, [FULL, BARE], [SKU], cap=4)
    assert len(fake.state.fake.calls) == 4  # 3 tries for the first, 1 for the second, no more
    assert report.capped and not report.complete
    assert report.catalogue.answered == 2 and report.offers.answered == 0
    assert "catalog fields: the cap stopped the run, 4 call(s) sent" in report.render(4)


@pytest.mark.parametrize(
    ("asins", "skus", "planned"), [(1, 0, 3), (10, 2, 23), (20, 0, 41), (0, 20, 20)]
)
def test_the_cap_is_the_plan_and_ten_more(asins: int, skus: int, planned: int) -> None:
    products = ["B0"] * asins, ["S"] * skus
    assert job.call_cap(*products) == planned + 10
    assert f"{planned} call(s) planned, never more than {planned + 10}." in job.plan_line(*products)


@pytest.mark.parametrize(
    ("words", "asins", "planned"), [(1, 0, 12), (2, 0, 23), (4, 0, 45), (2, 3, 29)]
)
def test_the_cap_with_words_is_known_before_the_first_call(
    words: int, asins: int, planned: int
) -> None:
    """The most a search can find is planned for, so the cap never grows during a run."""
    asked: tuple[list[str], list[str], list[str]] = (["B0"] * asins, [], ["w"] * words)
    assert job.call_cap(*asked) == planned + 10
    line = job.plan_line(*asked)
    assert f"{words} search, up to {5 * words + asins} catalogue" in line
    assert f"up to {planned} call(s) planned, never more than {planned + 10}." in line


class _RefusesSearch(httpx.AsyncBaseTransport):
    """The fake, but every catalogue search is answered with a 403."""

    def __init__(self, app: Any) -> None:
        self.inner = httpx.ASGITransport(app)
        self.words: set[str] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == c.CATALOG_PATH:
            self.words.add(request.url.params["keywords"])
            return httpx.Response(
                403, json={"errors": [{"code": "Unauthorized", "message": "denied"}]}
            )
        return await self.inner.handle_async_request(request)


async def test_a_refused_search_is_not_asked_for_the_next_word(fake: Any) -> None:
    refuses = _RefusesSearch(fake)
    client = spapi_client(fake, transport=job.CappedGets(refuses, cap=99), seller_id=SELLER)
    report = await job.count_fields(client, [BARE], [], (WORD, WORD2), marketplace_id=MARKET)
    await client.aclose()
    lines = _lines(report)
    assert lines[0] == "search: 0 of 2 answered, PermissionDenied (ACCOUNT_PERMISSION_DENIED) 1"
    assert refuses.words == {WORD} and not report.complete
    assert "try other words" not in "".join(lines)  # not asked is not "nothing found"
    assert lines[1] == "products found: not known"
    assert "catalogue: 1 of 1 answered" in lines  # the given product is still read


@pytest.mark.parametrize("mode", ["403", "429"])
async def test_a_refused_read_is_not_asked_again_for_the_next_product(fake: Any, mode: str) -> None:
    await _script(fake, spapi_market_fail={"pricing_item_offers_get": mode})
    report = await _count(fake, [FULL, BARE, GONE], [])
    tries = [call for call in fake.state.fake.calls if call["path"].endswith("/offers")]
    assert {call["path"].split("/")[-2] for call in tries} == {FULL}
    assert sum(report.offers.problems.values()) == 1 and report.offers.answered == 0
    assert report.price.answered == 3 and not report.complete


# ---- the command ----


class _Accounts:
    def __init__(self, **over: Any) -> None:
        values = {"marketplace": "amazon", "status": "active", "seller_id": SELLER, **over}
        self.row = None if over.get("gone") else SimpleNamespace(**values)
        self.asked: list[uuid.UUID] = []

    async def active_by_id(self, account_id: uuid.UUID) -> Any:
        self.asked.append(account_id)
        return self.row


@pytest.fixture
def world(fake: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The worker over the fake: a stub account and token, a limiter that never waits."""
    seen = SimpleNamespace(accounts=_Accounts(), limiters=[], tokens=0, opened=0)

    @asynccontextmanager
    async def uow(tenant_id: uuid.UUID) -> AsyncIterator[Any]:
        assert tenant_id == TENANT
        seen.opened += 1
        yield SimpleNamespace(marketplace_accounts=seen.accounts)

    class Tokens:
        def __init__(self, tenant_id: uuid.UUID, account_id: uuid.UUID) -> None:
            assert (tenant_id, account_id) == (TENANT, ACCOUNT)

        async def get(self) -> SecretStr:
            seen.tokens += 1
            return SecretStr(issue_token(fake))

        async def refresh(self) -> SecretStr:
            raise AssertionError("the stored token is never refreshed here")

    def limiter(marketplace: str, account_id: uuid.UUID, *, rates: Any) -> CountingLimiter:
        seen.limiters.append((marketplace, account_id, rates))
        return CountingLimiter()

    monkeypatch.setenv("AMAZON_SPAPI_ENDPOINT", SANDBOX)
    get_settings.cache_clear()
    monkeypatch.setattr(job, "tenant_uow", uow)
    monkeypatch.setattr(job, "WorkerTokenSource", Tokens)
    monkeypatch.setattr(job, "PgOutboundLimiter", limiter)
    monkeypatch.setattr(job, "make_transport", lambda: httpx.ASGITransport(fake))
    monkeypatch.setattr(job, "configure_logging", lambda _settings: None)
    yield seen
    get_settings.cache_clear()


ARGV = ["--tenant-id", str(TENANT), "--account", str(ACCOUNT)]


async def _run(*products: str) -> int:
    args = job.build_parser().parse_args([*ARGV, *products, "--confirm"])
    return await job._main(args, args.asin, args.sku, args.word)


async def test_a_run_prints_the_cap_first_and_no_value_or_id(
    world: Any, fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _run("--asin", FULL, "--asin", BARE, "--asin", GONE, "--sku", SKU) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == (
        "catalog fields: 3 catalogue, 3 offer, 1 price and 1 listing read(s): 8 call(s) planned, "
        "never more than 18. Reads only, no answer is stored."
    )
    assert out.splitlines()[-1] == "catalog fields: done, 8 call(s) sent"
    assert "attributes.item_name: 2 of 2" in out and err == ""
    for text in IDS:
        assert text not in out, text
    # the account's own shared buckets, at the client's own rates
    assert world.limiters == [("amazon", ACCOUNT, c.RATES)]


async def test_a_run_with_words_prints_no_word_value_or_id(
    world: Any, fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    await _script(fake, spapi_catalog_keywords={WORD: _found(FULL, BARE), WORD2: _found(GONE)})
    assert await _run("--word", WORD, "--word", WORD2) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == (
        "catalog fields: 2 search, up to 10 catalogue, 10 offer, 1 price and 0 listing read(s): "
        "up to 23 call(s) planned, never more than 33. Reads only, no answer is stored."
    )
    assert out.splitlines()[-1] == "catalog fields: done, 9 call(s) sent"
    assert "attributes.item_name: 2 of 2" in out and err == ""
    for text in IDS:
        assert text not in out, text


def test_the_entrypoint_turns_the_clients_log_lines_off(
    world: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real logging set-up writes `marketplace.call` lines to stdout: none may be there."""
    import logging

    from app.core.logging import configure_logging

    monkeypatch.setenv("LOG_LEVEL", "INFO")
    get_settings.cache_clear()
    monkeypatch.setattr(job, "configure_logging", configure_logging)
    root, app_logger = logging.getLogger(), logging.getLogger("app")
    before = (list(root.handlers), root.level, app_logger.level)
    try:
        assert job.main([*ARGV, "--asin", FULL, "--sku", SKU, "--confirm"]) == 0
        out = capsys.readouterr().out
    finally:
        root.handlers[:] = before[0]
        root.setLevel(before[1])
        app_logger.setLevel(before[2])
    assert "marketplace.call" not in out
    assert out.startswith("catalog fields: ") and out.endswith("done, 4 call(s) sent\n")


async def test_guard_a_refused_token_is_an_answer(
    world: Any, fake: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the account row never changes. A 403 is counted, with no refresh."""
    await _script(fake, spapi_market_fail={"catalog_item_get": "403"})
    assert await _run("--asin", FULL) == 1
    out = capsys.readouterr().out
    assert "catalogue: 0 of 1 answered, PermissionDenied (ACCOUNT_PERMISSION_DENIED) 1" in out
    assert len([x for x in fake.state.fake.calls if x["path"].endswith(FULL)]) == 1


@pytest.mark.parametrize(
    "over", [{"gone": True}, {"status": "needs_reconnect"}, {"marketplace": "flipkart"}]
)
async def test_guard_only_an_active_amazon_account_is_read(
    world: Any, fake: Any, capsys: pytest.CaptureFixture[str], over: dict[str, Any]
) -> None:
    world.accounts = _Accounts(**over)
    assert await _run("--asin", FULL) == job.EXIT_REFUSED
    out, err = capsys.readouterr()
    assert err == (
        "catalog fields: refused. This brand has no connected Amazon account with that id. "
        "Connect Amazon for the brand, then run again.\n"
    )
    assert str(ACCOUNT) not in out + err
    assert world.accounts.asked == [ACCOUNT]
    assert world.tokens == 0 and fake.state.fake.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        [*ARGV, "--asin", FULL],  # no --confirm
        ["--tenant-id", str(TENANT), "--asin", FULL, "--confirm"],  # no account
        ["--account", str(ACCOUNT), "--asin", FULL, "--confirm"],  # no tenant
        [*ARGV, "--confirm"],  # no product
        [*ARGV, "--confirm", *(f"--asin=B0{n:08d}" for n in range(21))],
        [*ARGV, "--confirm", "--asin", "b0full0001"],
        [*ARGV, "--confirm", "--sku", ".."],
        [*ARGV, "--confirm", "--word", "  "],
        [*ARGV, "--confirm", "--word", "zanzibar, tee"],
        [*ARGV, "--confirm", "--word", "zanzibar\ntee"],
        [*ARGV, "--confirm", "--word", "zanzibar" * 13],  # 104 characters
        [*ARGV, "--confirm", *(f"--word=zanzibar {n}" for n in range(5))],
        [*ARGV, "--confirm", "--word=zanzibar", *(f"--asin=B0{n:08d}" for n in range(16))],
    ],
)
def test_guard_bad_arguments_open_nothing(
    world: Any, fake: Any, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        job.main(argv)
    assert raised.value.code == 2
    assert "zanzibar" not in capsys.readouterr().err
    assert world.opened == 0 and fake.state.fake.calls == []


# ---- the staff CLI's hand-over ----

CLI = ["ops", "catalog-fields", "--tenant-slug", "acme", "--account", str(ACCOUNT)]


@pytest.fixture
def handed(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    async def by_slug(slug: str) -> uuid.UUID | None:
        return TENANT if slug == "acme" else None

    monkeypatch.setattr(cli, "_tenant_by_slug", by_slug)
    monkeypatch.setattr(cli, "EXEC", lambda _path, argv: seen.append(argv))
    return seen


def test_the_cli_hands_over_what_the_worker_reads(
    handed: list[list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    words = ["--word", WORD, "--word=-kurta set"]
    argv = [*CLI, *words, "--asin", FULL, "--sku=-DASH", "--confirm"]
    assert cli.main(argv) == cli.EXIT_OK
    ((_, module, name, *argv),) = handed
    assert (module, name) == ("-m", "app.workers.catalog_fields")
    args = job.build_parser().parse_args(argv)
    assert (args.tenant_id, args.account) == (TENANT, ACCOUNT)
    assert (args.asin, args.sku, args.confirm) == ([FULL], ["-DASH"], True)
    assert args.word == [WORD, "-kurta set"]
    assert str(TENANT) not in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["--account", "--confirm"])
def test_guard_the_cli_needs_an_account_and_confirm(handed: list[list[str]], missing: str) -> None:
    argv = [*CLI, "--asin", FULL, "--confirm"]
    at = argv.index(missing)
    del argv[at : at + (2 if missing == "--account" else 1)]
    with pytest.raises(SystemExit) as raised:
        cli.main(argv)
    assert raised.value.code == 2 and handed == []


def test_an_unknown_tenant_is_not_handed_over(handed: list[list[str]]) -> None:
    argv = [*CLI, "--asin", FULL, "--confirm"]
    argv[argv.index("acme")] = "nobody"
    assert cli.main(argv) == cli.EXIT_NOT_ELIGIBLE and handed == []
