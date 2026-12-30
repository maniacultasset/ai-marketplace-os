"""An update of a listing on sale carries what changed in Kuinn since the marketplace last took it
[DB]. What the seller changed at the marketplace stays as it is there.

The real `AmazonAdapter` and client on the fake marketplace. Each test looks at the bodies of the
requests and at the item the marketplace holds after them."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved
from .review_support import Made, edited
from .test_corrected_fact_resend import _approve
from .test_family_stop_points import Line, line
from .test_first_refusals import _sku
from .test_first_send_existing_sku import _outcomes, _send
from .test_publish_identifiers import _stored
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

OFFER = "purchasable_offer"


async def _on_sale(api: httpx.AsyncClient, amz: AmzWorld) -> tuple[Made, str]:
    """One product, sent whole and on sale."""
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    await _send(api, amz, made)
    amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made) == [(1, "create", "live", None)]
    return made, sku


async def _next(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> Made:
    """The seller edits the text and a teammate approves it."""
    newer = await edited(api, amz.world, made)
    assert (await _approve(api, amz, newer))["http_status"] == 200
    return newer


def _carried(line: Line, sku: str) -> dict[str, Any]:
    """The attributes of the newest request of `sku`, by name: a change of the item it has."""
    how, _ = [one for one in line.asked if one[1] == sku][-1]
    assert how == "PATCH"
    return {p["path"].removeprefix("/attributes/"): p for p in line.bodies[sku][-1]["patches"]}


def _amounts(amz: AmzWorld, sku: str) -> tuple[float, float]:
    """(price, MRP) the marketplace holds."""
    offer = _stored(amz, sku)[OFFER][0]
    price, mrp = (
        offer[key][0]["schedule"][0]["value_with_tax"]
        for key in ("our_price", "maximum_retail_price")
    )
    return float(price), float(mrp)


async def test_a_title_update_leaves_the_price(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    _price, mrp = _amounts(amz, sku)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    assert _amounts(amz, sku) == (399.0, mrp)

    newer = await _next(api, amz, made)
    await _send(api, amz, newer)
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)
    carried = _carried(line, sku)
    assert "item_name" in carried
    assert OFFER not in carried
    assert _amounts(amz, sku) == (399.0, mrp)
