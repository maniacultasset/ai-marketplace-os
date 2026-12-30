"""The whole life of a family [DB]: sent, not shown at first, shown, on sale, its price changed at the
marketplace, its title changed in Kuinn, and a size added. After each step: what the marketplace
has, the writes of each SKU, the listing's status, what the seller reads as the next step, and
whether the marketplace shows what was sent.

A size is added to a family that was sent with the product file (`POST /products/bulk`): one row
with the style in `parent_style_id`. The new size goes out with the next approved version. The size
form does not do it: it takes no style split by colour, and none the marketplace has."""

from __future__ import annotations

import csv
import io
import uuid
from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from psycopg.types.json import Jsonb

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .imports_support import run_job
from .publish_support import publish_one
from .review_support import OPERATOR, Made, edited
from .test_corrected_fact_resend import _approve
from .test_family_stop_points import Family, Line, _new, line
from .test_family_third_send import _press, _step
from .test_first_refusals import OWN_WORDS, _committed_rows
from .test_first_send_existing_sku import _outcomes
from .test_publish_identifiers import _stored
from .test_sent_check_api import _view
from .test_status_sync_gone import _alerts
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

LIVE = ("live", "none", "")
IDLE = ("idle", "none", "")
ROW = {
    "product_name": "Kurta",
    "color_name": "Red",
    "size_name": "XXL",
    "mrp": "1499",
    "selling_price": "999",
    "identifier_exemption": "yes",
}


@pytest.fixture(autouse=True)
def _watched(amz: AmzWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.api.v1.routers.monitoring as routes
    import app.workers.status_sync as worker

    settings = get_settings().model_copy(
        update={"listing_health_enabled": "on", "monitoring_enabled": "on"}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)


async def _add_size(api: httpx.AsyncClient, amz: AmzWorld, one: Family) -> str:
    """The seller's file with one row: a new size of the style. The family's SKUs hold it after."""
    sku = f"{one.parent}-XXL"
    category = amz.pub.scalar("SELECT category FROM products WHERE sku = %s", [one.parent])
    row = {"seller_sku": sku, "parent_style_id": one.parent, "category": category, **ROW}
    out = io.StringIO()
    file = csv.DictWriter(out, list(row))
    file.writeheader()
    file.writerow(row)
    got = await api.post(
        "/api/v1/products/bulk",
        headers=amz.world.headers(OPERATOR),
        files={"file": ("sizes.csv", out.getvalue().encode(), "text/csv")},
    )
    assert got.status_code == 202, got.text
    await run_job(uuid.UUID(got.json()["job_id"]))
    rows = amz.pub.rows(
        "SELECT status, sku FROM import_rows WHERE import_id = %s", [got.json()["import_id"]]
    )
    assert rows == [("imported", sku)]
    one.sizes.append(sku)
    one.skus.append(sku)
    return sku


def _refuses(amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, sku: str) -> None:
    """The marketplace refuses the price of `sku` by the code it has for it."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    amz.state.spapi_issues[sku] = [
        {"code": "19038", "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
    ]
    amz.state.spapi_invalid.add(sku)


def _takes_all(amz: AmzWorld) -> None:
    amz.state.spapi_issues.clear()
    amz.state.spapi_invalid.clear()


async def _next(api: httpx.AsyncClient, amz: AmzWorld, one: Family) -> None:
    """The seller edits the text and a teammate approves it."""
    one.made = await edited(api, amz.world, one.made)
    done = await _approve(api, amz, one.made)
    assert (done["http_status"], done["listing_status"]) == (200, "approved")


async def _by_form(api: httpx.AsyncClient, amz: AmzWorld, one: Family) -> tuple[int, str]:
    got = await api.post(
        f"/api/v1/products/{amz.pub.listing(one.made.listing_id)['product_id']}/size-run",
        headers=amz.world.headers(OPERATOR),
        json={"sizes": ["XXL"]},
    )
    assert got.status_code >= 400, got.text
    return got.status_code, got.json()["error"]["type"]


def _shown(amz: AmzWorld, one: Family, mode: str, units: int) -> None:
    for sku in one.sizes:
        amz.state.spapi_get[sku] = mode
        amz.state.spapi_stock[sku] = [units]


def _at_the_marketplace(amz: AmzWorld, one: Family) -> set[str]:
    return {sku for _seller, sku in amz.state.spapi_items if sku.startswith(one.parent)}


def _is(amz: AmzWorld, made: Made) -> tuple[str, str | None, str | None]:
    row = amz.pub.listing(made.listing_id)
    return row["status"], row["status_reason"], row["marketplace_state"]


def _price(amz: AmzWorld, sku: str) -> Any:
    offer = _stored(amz, sku)["purchasable_offer"][0]
    return offer["our_price"][0]["schedule"][0]


async def _against(api: httpx.AsyncClient, amz: AmzWorld, one: Family) -> dict[str, dict[str, str]]:
    """What the marketplace shows beside what was sent, by SKU: the fields that differ."""
    view = await _view(api, amz.pub, one.made.listing_id)
    assert view["state"] == "compared", view
    return {
        item["seller_sku"]: {
            f["field"]: f["result"]
            for f in item["fields"]
            if f["result"] in ("different", "missing_on_amazon")
        }
        for item in view["items"]
    }


async def test_the_whole_life_of_a_family(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    listing = one.made.listing_id

    # sent
    await _press(api, amz, one.made)
    assert line.count() == one.once() and line.count("PATCH") == {}
    assert _at_the_marketplace(amz, one) == set(one.skus)
    assert _is(amz, one.made) == ("published", None, "processing")

    # not shown for two reads: no alarm, nothing is sent again
    _shown(amz, one, "gone", 0)
    for _ in range(2):
        await _sync(amz.pub, listing)
        assert _is(amz, one.made) == ("published", None, "processing")
        assert (await _step(api, amz, one.made))[1:] == ("none", "")
    assert _alerts(amz.pub, listing) == []

    # shown with no stock, then with stock
    _shown(amz, one, "discoverable", 0)
    await _sync(amz.pub, listing)
    assert _is(amz, one.made) == ("published", None, "inactive")
    _shown(amz, one, "buyable", 5)
    await _sync(amz.pub, listing)
    assert _is(amz, one.made) == ("published", None, "live")
    assert await _step(api, amz, one.made) == LIVE
    assert await _against(api, amz, one) == {sku: {} for sku in one.sizes}
    assert line.count() == one.once() and line.count("PATCH") == {}

    # the price of one size is changed at the marketplace
    changed = one.sizes[0]
    _price(amz, changed)["value_with_tax"] = 555.0
    await _sync(amz.pub, listing)
    assert _is(amz, one.made) == ("published", None, "live")
    price = {"facts.selling_price": "different"}
    assert await _against(api, amz, one) == {
        sku: price if sku == changed else {} for sku in one.sizes
    }

    # a new title: a change of every item, and none is made again
    line.asked.clear()
    await _next(api, amz, one)
    await _press(api, amz, one.made)
    assert line.count("PATCH") == one.once() and line.count() == {}
    assert _outcomes(amz, one.made)[-1] == (1, "update", "accepted", None)
    assert _is(amz, one.made)[0] == "published"
    # an update carries what changed in Kuinn, so the price set at the marketplace stays
    assert _price(amz, changed)["value_with_tax"] == 555.0
    await _sync(amz.pub, listing)
    kept = {sku: price if sku == changed else {} for sku in one.sizes}
    assert await _against(api, amz, one) == kept

    # a size is added: made once, beside a change of the others
    line.asked.clear()
    added = await _add_size(api, amz, one)
    assert _is(amz, one.made) == ("published", None, "live") and line.asked == []
    # nothing on the listing says so yet: the version on sale is not sent again, a new one goes
    assert await _step(api, amz, one.made) == LIVE
    again = await publish_one(api, amz.pub, one.made)
    assert (again["http_status"], again["error"]["error_code"]) == (
        409,
        "INVALID_STATUS_TRANSITION",
    )
    await _next(api, amz, one)
    await _press(api, amz, one.made)
    assert line.count() == {added: 1} and line.count("PATCH") == one.once(added)
    assert _outcomes(amz, one.made)[-1] == (1, "patch", "accepted", None)
    assert _at_the_marketplace(amz, one) == set(one.skus)
    assert _stored(amz, added)["child_parent_sku_relationship"][0]["parent_sku"] == one.parent
    assert _is(amz, one.made)[0] == "published"
    _shown(amz, one, "buyable", 5)
    await _sync(amz.pub, listing)
    assert _is(amz, one.made) == ("published", None, "live")
    assert await _step(api, amz, one.made) == LIVE
    assert _price(amz, changed)["value_with_tax"] == 555.0
    assert await _against(api, amz, one) == {**kept, added: {}}
    assert _alerts(amz.pub, listing) == []


async def test_a_family_that_starts_with_a_refused_size(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused size and one the seller adds later are both made by the same next version."""
    one = await _new(amz)
    listing, refused = one.made.listing_id, one.sizes[1]
    _refuses(amz, monkeypatch, refused)
    await _press(api, amz, one.made)
    assert line.count() == one.once()
    assert _at_the_marketplace(amz, one) == set(one.skus) - {refused}
    assert _is(amz, one.made)[:2] == ("failed", "publish_partial")
    assert "Kuinn adds the missing sizes" in (await _step(api, amz, one.made))[2]
    again = await publish_one(api, amz.pub, one.made)
    assert again["http_status"] == 409  # the same content would be refused again

    _shown(amz, one, "buyable", 5)
    await _sync(amz.pub, listing)
    assert _is(amz, one.made)[:2] == ("failed", "publish_partial")
    assert "Kuinn adds the missing sizes" in (await _step(api, amz, one.made))[2]

    _takes_all(amz)
    added = await _add_size(api, amz, one)
    line.asked.clear()
    await _next(api, amz, one)
    await _press(api, amz, one.made)
    assert line.count() == {refused: 1, added: 1}
    assert line.count("PATCH") == one.once(refused, added)
    assert _at_the_marketplace(amz, one) == set(one.skus)
    assert _is(amz, one.made)[0] == "published"
    _shown(amz, one, "buyable", 5)
    await _sync(amz.pub, listing)
    assert _is(amz, one.made) == ("published", None, "live")
    assert await _step(api, amz, one.made) == LIVE
    assert await _against(api, amz, one) == {sku: {} for sku in one.sizes}


@pytest.mark.parametrize("sent", [False, True], ids=["not sent", "sent"])
async def test_the_size_form_takes_no_style_split_by_colour(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, sent: bool
) -> None:
    """Its sizes come with the product file, also before the first send."""
    one = await _new(amz)
    if sent:
        await _press(api, amz, one.made)
    got = await _by_form(api, amz, one)
    assert got == (422, "VARIATION_INVALID")


async def test_the_size_form_is_closed_once_the_marketplace_has_the_family(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """A style of sizes alone: the form is for it, and stops at the listing."""
    one = await _new(amz)
    await _press(api, amz, one.made)
    assert _is(amz, one.made)[0] == "published"
    chart = {"unit": "cm", "rows": [{"size": "XXL", "chest": 120}]}
    fact = {
        "value": "XXL",
        "normalized": chart,
        "source": "seller",
        "captured_via": "form",
        "updated_at": "2026-10-05T00:00:00Z",
    }
    with amz.pub.conn.transaction():
        amz.pub.conn.execute("SET LOCAL session_replication_role = replica")
        amz.pub.conn.execute(
            "UPDATE products SET variation_theme = 'size', attributes = attributes || %s "
            "WHERE sku = %s",
            [Jsonb({"size_measurements": fact}), one.parent],
        )
    got = await _by_form(api, amz, one)
    assert got == (409, "INVALID_STATUS_TRANSITION")
