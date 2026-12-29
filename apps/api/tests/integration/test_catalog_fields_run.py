"""V2 week 2 T01: the catalog fields report (`app.workers.catalog_fields`) as `app_rw` on a real
database, over the in-process fake marketplace: a connected account, its own stored token and the
real limiter. Only GETs leave, the account row does not change, one audit row says the token was
used, and an account that is no longer connected is refused before any call."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from .auth_support import audit_rows
from .conftest import LOCAL_HOSTS
from .marketplace_support import MktWorld, account_rows, as_member, connected_account, mapi, mkt

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["mapi", "mkt"]
SELLER = "A1FIELDSSELLER"
MARKET = "A21TJRUUN4KGV"
WORD = "zanzibar oversized t shirt"
FULL, BARE = "B0FULL0001", "B0BARE0001"
AMOUNT = "1234.56"


def _attribute(value: Any) -> list[dict[str, Any]]:
    return [{"value": value, "marketplace_id": MARKET}]


@pytest.fixture
def report(mkt: MktWorld, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The command over the fake; the worker bound `make_transport` by name, so it is set there."""
    from app.core.config import get_settings
    from app.workers import catalog_fields

    monkeypatch.setenv("AMAZON_SPAPI_ENDPOINT", "https://sandbox.sellingpartnerapi-eu.amazon.com")
    get_settings.cache_clear()
    monkeypatch.setattr(catalog_fields, "make_transport", lambda: httpx.ASGITransport(mkt.fake))

    async def run(account_id: str) -> int:
        argv = ["--tenant-id", str(mkt.tenant("acme")), "--account", account_id, "--confirm"]
        args = catalog_fields.build_parser().parse_args([*argv, "--word", WORD])
        return await catalog_fields._main(args, args.asin, args.sku, args.word)

    yield run
    get_settings.cache_clear()


@pytest.fixture
async def account(mkt: MktWorld, mapi: httpx.AsyncClient, report: Any) -> str:
    body = await connected_account(mapi, mkt, seller=SELLER)
    found = {"item_name": _attribute("Zanzibar Tee")}
    mkt.control.spapi_catalog_keywords[WORD] = [{"asin": FULL}, {"asin": BARE}]
    mkt.control.spapi_catalog_item[FULL] = {
        "attributes": {**found, "list_price": _attribute(float(AMOUNT))}
    }
    mkt.control.spapi_catalog_item[BARE] = {"attributes": found}
    mkt.control.calls.clear()
    mkt.control.token_requests.clear()
    return str(body["id"])


async def test_a_run_reads_only_and_changes_no_account(
    mkt: MktWorld, account: str, report: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    before = account_rows(mkt.conn)
    assert await report(account) == 0
    out = capsys.readouterr().out
    # stdout also carries the structured log lines (JSON), which the entrypoint turns off
    lines = [line.strip() for line in out.splitlines() if "marketplace.call" not in line]
    for line in (
        "search: 1 of 1 answered",
        "products found: 2",
        "attributes.item_name: 2 of 2",
        "maximum_retail_price in the catalogue: 0 of 2",
        "list_price in the catalogue: 1 of 2",
        "ListPrice in the offers: 0 of 2",
        "catalog fields: done, 6 call(s) sent",
    ):
        assert line in lines, line
    for text in (WORD, "Zanzibar", AMOUNT, FULL, BARE, SELLER, account):
        assert text not in "\n".join(lines), text
    assert [call["method"] for call in mkt.control.calls] == ["GET"] * 6
    assert mkt.control.token_requests == []  # the stored token, never a new one
    assert account_rows(mkt.conn) == before
    [audit] = audit_rows(mkt.conn, "marketplace_account.credential_used")
    assert str(audit[5]) == account


async def test_a_refused_token_changes_no_account(
    mkt: MktWorld, account: str, report: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    before = account_rows(mkt.conn)
    mkt.control.access_tokens.clear()  # every read is answered with a 403
    assert await report(account) == 1
    assert "search: 0 of 1 answered, " in capsys.readouterr().out
    assert mkt.control.token_requests == [] and account_rows(mkt.conn) == before


async def test_an_account_no_longer_connected_is_refused(
    mkt: MktWorld,
    mapi: httpx.AsyncClient,
    account: str,
    report: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    done = await mapi.post(
        f"/api/v1/marketplaces/accounts/{account}/revoke",
        headers=as_member(mkt, "owner@acme.test"),
    )
    assert done.status_code == 200, done.text
    mkt.control.calls.clear()
    assert await report(account) == 3
    assert "This brand has no connected Amazon account with that id." in capsys.readouterr().err
    assert mkt.control.calls == []
    assert audit_rows(mkt.conn, "marketplace_account.credential_used") == []
