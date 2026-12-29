"""An error Amazon exempts the listing from, on the read of a listing that is not for sale: the
listing keeps its state, asks nobody and sends nothing. The same error in force refuses it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run
from .test_first_refusals import _run_queued, _sku
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]
UNTIL = "EXEMPT_UNTIL_EXPIRY_DATE"


@pytest.mark.parametrize(
    ("exemption", "refused"),
    [
        ({"exemption": "EXEMPT"}, False),
        ({"exemption": UNTIL, "expiry_date": "2999-01-01T00:00:00Z"}, False),
        ({"exemption": UNTIL}, False),
        ({"exemption": UNTIL, "expiry_date": "2020-01-01T00:00:00Z"}, True),
        ({"exemption": "NOT_EXEMPT"}, True),
    ],
)
async def test_an_exempt_error_neither_refuses_the_listing_nor_asks_anybody(
    api: httpx.AsyncClient, amz: AmzWorld, exemption: dict[str, Any], refused: bool
) -> None:
    made = await approved(amz.pub)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_enforcement[_sku(amz.pub, made)] = {
        "action": "LISTING_SUPPRESSED",
        **exemption,
    }
    await _sync(amz.pub, made.listing_id)
    await _run_queued(amz.pub, made)
    status = amz.pub.listing(made.listing_id)["status"]
    errors = amz.pub.rows(
        "SELECT field_path, human_task_id FROM listing_issues "
        "WHERE listing_id = %s AND status = 'open' AND severity = 'error'",
        [made.listing_id],
    )
    url = f"/api/v1/listings/{made.listing_id}/resolution"
    read = (await api.get(url, headers=amz.world.headers("owner@acme.test"))).json()
    assert amz.writes() == 1
    if refused:
        assert status != "published" and errors
        return
    assert (status, errors) == ("published", [])
    assert (read["state"], read["next_step"]["kind"]) == ("live", "none")
