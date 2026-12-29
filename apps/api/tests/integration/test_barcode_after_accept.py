"""A barcode or an exemption changed after the marketplace accepted the listing [DB]: an update
never carries it, so the accepted update says that this change was not sent and where to make it."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved
from .review_support import Made
from .test_first_refusals import _sku
from .test_first_send_existing_sku import SELLER, _outcomes, _send
from .test_publish_identifiers import _family, _new_version, _set_barcode
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]

BARCODE = "externally_assigned_product_identifier"
EXEMPTION = "supplier_declared_has_product_identifier_exemption"
NEW = "8901234567890"


@pytest.fixture(autouse=True)
def _one_store(amz: AmzWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """One item store in the fake, and a status sync that keeps what it reads."""
    import app.workers.status_sync as worker
    from app.core.config import get_settings

    amz.state.spapi_one_store = True
    settings = get_settings().model_copy(update={"listing_health_enabled": "on"})
    monkeypatch.setattr(worker, "get_settings", lambda: settings)


def _words(sku: str) -> str:
    return (
        f"The barcode or barcode exemption of {sku} was changed after Amazon accepted the "
        "listing, so that change was not sent. Change it in Seller Central."
    )


def _exempt(amz: AmzWorld, product_id: Any) -> None:
    _set_barcode(amz.pub, product_id, None)
    amz.pub.conn.execute(
        "UPDATE products SET identifier_status = 'exempt', provenance = provenance || %s "
        "WHERE id = %s",
        [json.dumps({"identifier": f.fact(value=None)}), product_id],
    )


def _told(amz: AmzWorld, made: Made) -> list[tuple[Any, ...]]:
    return amz.pub.rows(
        "SELECT field_path, severity, message FROM listing_issues WHERE listing_id = %s "
        "AND status = 'open' ORDER BY field_path",
        [made.listing_id],
    )


async def _update(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> list[tuple[str, str]]:
    """The next version goes out: accepted, and no barcode in what was sent. The open warnings the
    seller's list of issues shows for the listing."""
    calls = len(amz.state.calls)
    job_id = await _send(api, amz, await _new_version(amz.pub, made))
    sent = [c for c in amz.state.calls[calls:] if c["method"] in ("PUT", "PATCH")]
    assert sent and {c["method"] for c in sent} == {"PATCH"}
    assert BARCODE not in str(sent) and EXEMPTION not in str(sent)
    assert amz.pub.job(job_id)["status"] == "succeeded"
    assert _outcomes(amz, made)[-1][2] == "accepted"
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    read = await api.get(
        "/api/v1/issues",
        params={"listing_id": str(made.listing_id), "status": "open"},
        headers=amz.world.headers("owner@acme.test"),
    )
    assert read.status_code == 200, read.text
    return [
        (i["field_path"], i["message"]) for i in read.json()["data"] if i["severity"] == "warning"
    ]


@pytest.mark.parametrize("change", ["another barcode", "the exemption"])
async def test_a_changed_barcode_is_told_until_amazon_shows_it(
    api: httpx.AsyncClient, amz: AmzWorld, change: str
) -> None:
    made = await approved(amz.pub)
    sku, product = _sku(amz.pub, made), amz.pub.listing(made.listing_id)["product_id"]
    await _send(api, amz, made)
    item = amz.state.spapi_items[(SELLER, sku)]["attributes"]
    first = item[BARCODE]
    if change == "another barcode":
        _set_barcode(amz.pub, product, NEW)
    else:
        _exempt(amz, product)

    for _ in range(2):  # and again: Amazon still has the first one
        shown = await _update(api, amz, made)
        assert item[BARCODE] == first and EXEMPTION not in item
        assert _told(amz, made) == [("facts.identifier", "warning", _words(sku))]
        assert shown == [("facts.identifier", _words(sku))]
    await _sync(amz.pub, made.listing_id)  # a read that shows the first one changes nothing
    assert _told(amz, made) == [("facts.identifier", "warning", _words(sku))]

    # the seller changes it in Seller Central and Kuinn reads it
    if change == "another barcode":
        item[BARCODE] = [{**first[0], "type": "gtin", "value": f"0{NEW}"}]
    else:
        del item[BARCODE]
        item[EXEMPTION] = [{"value": True}]
    await _sync(amz.pub, made.listing_id)
    assert await _update(api, amz, made) == []
    assert _told(amz, made) == []


async def test_an_update_with_the_same_barcode_says_nothing(
    api: httpx.AsyncClient, amz: AmzWorld
) -> None:
    made = await approved(amz.pub)
    await _send(api, amz, made)
    assert await _update(api, amz, made) == []
    assert _told(amz, made) == []


async def test_only_the_size_with_the_changed_barcode_is_told(
    api: httpx.AsyncClient, amz: AmzWorld
) -> None:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    await _send(api, amz, made)
    sku = sorted(kids)[1]
    _set_barcode(amz.pub, kids[sku], NEW)
    shown = await _update(api, amz, made)
    path = f"variants[{sku}].facts.identifier"
    assert _told(amz, made) == [(path, "warning", _words(sku))]
    assert shown == [(path, _words(sku))]


async def test_a_lost_record_of_the_first_send_does_not_stop_an_update(
    api: httpx.AsyncClient, amz: AmzWorld
) -> None:
    from app.adapters.storage import get_storage, submissions_bucket

    made = await approved(amz.pub)
    await _send(api, amz, made)
    key = amz.pub.submissions(made.listing_id)[0]["payload_storage_key"]
    await get_storage().delete(submissions_bucket(), key)
    _set_barcode(amz.pub, amz.pub.listing(made.listing_id)["product_id"], NEW)
    await _update(api, amz, made)
    assert _told(amz, made) == []  # what the first send carried is not known: nothing is claimed
