"""An update of a listing on sale carries what changed in Kuinn since the marketplace last took it
[DB]. What the seller changed at the marketplace stays as it is there.

The real `AmazonAdapter` and client on the fake marketplace. Each test looks at the bodies of the
requests and at the item the marketplace holds after them."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.adapters.amazon.held import (
    MRP_BELOW_MESSAGE,
    PRICE_ABOVE_MESSAGE,
    PRICE_UNREAD_MESSAGE,
)
from app.adapters.error_map import adapter_source
from app.adapters.storage import ObjectStorage, StorageUnavailable, get_storage, submissions_bucket
from app.repositories.uow import tenant_uow
from app.workers.publish_update import GONE_MESSAGE, NOTHING_NEW_MESSAGE

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import RETRYABLE_CODE, AmzWorld, amz
from .publish_support import approved, publish_one, retry
from .review_support import OPERATOR, OWNER, Made, edited, open_issue
from .test_corrected_fact_resend import ORIGIN, _approve, _correct
from .test_family_stop_points import Family, Line, _new, line
from .test_first_refusals import OWN_WORDS, _committed_rows, _sku
from .test_first_send_existing_sku import _outcomes, _run, _said, _send, _start
from .test_late_refusal_correction import APPROVAL, _refused_later
from .test_publish_identifiers import _new_version, _stored
from .test_sent_check_api import _on, _read, _view
from .test_sent_keep_api import keep
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["_on", "amz", "line"]

OFFER = "purchasable_offer"
PHOTO = "product_image_locator"


async def _on_sale(api: httpx.AsyncClient, amz: AmzWorld) -> tuple[Made, str]:
    """One product, sent whole and on sale."""
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    await _send(api, amz, made)
    amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made) == [(1, "create", "live", None)]
    return made, sku


async def _write(api: httpx.AsyncClient, amz: AmzWorld, made: Made, **content: Any) -> Made:
    """The seller changes only the named texts and a teammate approves it."""
    text = amz.pub.scalar(
        "SELECT content_json->'content' FROM listing_versions WHERE id = %s", [made.version_id]
    )
    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**amz.world.headers(OWNER), "If-Match": f'"{made.version_id}"'},
        json={"content": {**text, **content}},
    )
    assert response.status_code == 200, response.text
    version = uuid.UUID(response.json()["current_version_id"])
    newer = Made(made.listing_id, version, made.job_id)
    assert (await _approve(api, amz, newer))["http_status"] == 200
    return newer


async def _file(amz: AmzWorld, made: Made) -> dict[str, Any]:
    """The private file of the listing's newest send."""
    key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
    found: dict[str, Any] = json.loads(await get_storage().get(submissions_bucket(), key))
    return found


def _file_is_the_request(file: dict[str, Any], line: Line, skus: list[str]) -> None:
    """`sent` holds exactly what the last request of each item carried, and names no other item."""
    items = file["sent"]["items"]
    assert sorted(items) == sorted(skus)
    for sku in skus:
        carried = _carried(line, sku)
        photos = sorted(name for name in carried if PHOTO in name)
        texts = {name: one["value"] for name, one in carried.items() if name not in photos}
        assert (items[sku]["attributes"], sorted(items[sku]["images"])) == (texts, photos)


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
    assert not [name for name in carried if PHOTO in name]


async def test_a_second_update_still_leaves_it(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    for _ in range(3):
        made = await _next(api, amz, made)
        await _send(api, amz, made)
        assert OFFER not in _carried(line, sku)
        file = await _file(amz, made)
        assert file["left_out"][sku]["price"]["value"] and OFFER not in str(file["sent"])
    assert _amounts(amz, sku)[0] == 399.0


@pytest.mark.parametrize("change", ["the price", "the MRP"])
async def test_one_half_goes_beside_the_other_as_it_is_there(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, change: str
) -> None:
    made, sku = await _on_sale(api, amz)
    price, mrp = _amounts(amz, sku)
    theirs = {"mrp": mrp + 100} if change == "the price" else {"our_price": price - 100}
    await amz.control(spapi_price={sku: {k: str(v) for k, v in theirs.items()}})
    ours = {"selling_price": price - 50} if change == "the price" else {"mrp": mrp + 50}
    await _correct(api, amz, made, **{k: f"{v:.2f}" for k, v in ours.items()})
    await _send(api, amz, await _next(api, amz, made))
    assert OFFER in _carried(line, sku)
    expected = (price - 50, mrp + 100) if change == "the price" else (price - 100, mrp + 50)
    assert _amounts(amz, sku) == expected
    left = (await _file(amz, made))["left_out"][sku]
    kept = "mrp" if change == "the price" else "price"
    assert float(left[kept]["value"]) == (mrp if kept == "mrp" else price)
    assert {"price", "mrp"} & set(left) == {kept}

    _file_is_the_request(await _file(amz, made), line, [sku])
    # and the next update knows both: none of them goes
    await _send(api, amz, await _next(api, amz, await _now(amz, made)))
    assert OFFER not in _carried(line, sku) and _amounts(amz, sku) == expected


async def _now(amz: AmzWorld, made: Made) -> Made:
    return Made(
        made.listing_id, amz.pub.listing(made.listing_id)["current_version_id"], made.job_id
    )


async def test_a_title_from_outside_stays_when_another_text_changes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_edit={sku: {"item_name": "Their own title"}})
    await _send(api, amz, await _write(api, amz, made, description="Other words for it."))
    assert set(_carried(line, sku)) == {"product_description"}
    assert _stored(amz, sku)["item_name"][0]["value"] == "Their own title"


async def test_a_version_with_nothing_new_sends_one_text_as_it_is(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    title = _stored(amz, sku)["item_name"]
    again = await _new_version(amz.pub, made)
    await _send(api, amz, again)
    assert set(_carried(line, sku)) == {"item_name"}
    assert _stored(amz, sku)["item_name"] == title
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)


async def test_with_no_text_as_it_was_nothing_is_sent(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    names = ("item_name", "product_description", "bullet_point", "generic_keyword")
    await amz.control(spapi_edit={sku: dict.fromkeys(names, "Theirs")})
    before, writes = _stored(amz, sku), len(line.asked)
    job_id = await _send(api, amz, await _new_version(amz.pub, made))
    words = NOTHING_NEW_MESSAGE.format(name="Amazon")
    assert _said(amz, job_id) == ("failed", "DUPLICATE_SUBMISSION_BLOCKED", words)
    assert len(line.asked) == writes and _stored(amz, sku) == before
    assert len(_outcomes(amz, made)) == 1


# ---- what is not sent is not told as taken ----


def _taken(amz: AmzWorld, made: Made) -> set[str]:
    """The fields of this version told as taken."""
    rows = amz.pub.rows(
        "SELECT DISTINCT r.field FROM publish_field_results r JOIN listing_submissions s "
        "ON s.id = r.submission_id WHERE s.listing_version_id = %s AND r.status = 'succeeded'",
        [made.version_id],
    )
    return {row[0] for row in rows}


async def test_a_left_out_path_has_no_taken_row(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    newer = await _next(api, amz, made)
    await _send(api, amz, newer)
    fields = _taken(amz, newer)
    assert "content.title" in fields
    left = {p for one in (await _file(amz, made))["left_out"][sku].values() for p in one["paths"]}
    assert {"facts.selling_price", "facts.mrp"} <= left and not fields & left


async def test_an_open_price_problem_stays_open_when_no_price_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, _ = await _on_sale(api, amz)
    source = adapter_source("amazon").value
    price = await open_issue(amz.world, made, source=source, field_path="facts.selling_price")
    title = await open_issue(amz.world, made, source=source, field_path="content.title")
    await _send(api, amz, await _next(api, amz, made))
    states = dict(
        amz.pub.rows("SELECT id, status FROM listing_issues WHERE id = ANY(%s)", [[price, title]])
    )
    assert states == {price: "open", title: "resolved"}


async def test_a_fact_refused_on_a_later_read_goes_without_the_price(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused_later(api, amz, monkeypatch, ("8105", ORIGIN), buyable=True)
    sku = _sku(amz.pub, made)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    await _correct(api, amz, made, country_of_origin="BD")
    await _send(api, amz, await _next(api, amz, made))
    carried = _carried(line, sku)
    assert "BD" in str(carried["country_of_origin"]) and OFFER not in carried
    assert _amounts(amz, sku)[0] == 399.0


async def test_a_price_refused_on_a_later_read_goes_once_it_is_corrected(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = ("90193", ["purchasable_offer"])
    made = await _refused_later(api, amz, monkeypatch, refused, buyable=True)
    sku = _sku(amz.pub, made)
    mrp = _amounts(amz, sku)[1]
    await _correct(api, amz, made, selling_price="450.00")
    await _send(api, amz, await _next(api, amz, made))
    assert OFFER in _carried(line, sku) and _amounts(amz, sku) == (450.0, mrp)


async def test_keep_holds_after_an_update_that_left_the_field_out(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.workers.status_sync as worker
    from app.core.config import get_settings

    on = get_settings().model_copy(update={"listing_health_enabled": "on"})
    monkeypatch.setattr(worker, "get_settings", lambda: on)
    made, sku = await _on_sale(api, amz)
    await amz.control(
        spapi_edit={sku: {"item_name": "Their own title"}}, spapi_price={sku: {"our_price": "399"}}
    )
    await _sync(amz.pub, made.listing_id)

    async def rows() -> dict[str, Any]:
        view = await _view(api, amz.pub, made.listing_id)
        assert view["state"] == "compared", view
        return {f["field"]: f for f in view["items"][0]["fields"]}

    title = (await rows())["content.title"]
    assert title["result"] == "different" and title["can_resend"]
    kept = await keep(api, amz.pub, made.listing_id, [title["difference_id"]])
    assert kept.status_code == 200, kept.text

    await _send(api, amz, await _write(api, amz, made, description="Other words for it."))
    await _sync(amz.pub, made.listing_id)
    after = await rows()
    assert after["content.title"]["result"] == "different"
    assert after["content.title"]["kept_at"] is not None and after["content.title"]["can_resend"]
    assert after["content.description"]["result"] == "same"
    price = after["facts.selling_price"]
    assert (price["result"], price["amazon"]["texts"]) == ("different", ["399"]), price
    # each value is told with the day it went out, not with the day of the last update
    first, last = (s["responded_at"] for s in amz.pub.submissions(made.listing_id))
    dates = {
        name: datetime.fromisoformat(after[name]["sent"]["read_at"])
        for name in ("facts.selling_price", "content.title", "content.description")
    }
    assert dates == {
        "facts.selling_price": first,
        "content.title": first,
        "content.description": last,
    }
    assert after["facts.mrp"]["result"] == "same"


@pytest.mark.parametrize("known", [True, False])
async def test_the_alert_after_72_hours_tells_what_was_left_out(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, known: bool
) -> None:
    """A title from outside is told as before; a value with no record of it is no difference."""
    from app.services.sent_alerts import check_account

    made, sku = await _on_sale(api, amz)
    pub = amz.pub
    if not known:
        key = pub.submissions(made.listing_id)[-1]["payload_storage_key"]
        await get_storage().delete(submissions_bucket(), key)
    await amz.control(spapi_edit={sku: {"item_name": "Their own title"}})
    await _send(api, amz, await _write(api, amz, made, description="Other words for it."))
    assert "product_description" in _carried(line, sku)
    await _sync(pub, made.listing_id)

    # 100 hours later, with one read 40 hours after the send and one now
    pub.conn.execute("DELETE FROM listing_snapshots WHERE listing_id = %s", [made.listing_id])
    pub.conn.execute("SET session_replication_role = replica")
    pub.conn.execute(
        "UPDATE listing_submissions SET created_at = created_at - interval '100 hours', "
        "sent_at = sent_at - interval '100 hours', responded_at = responded_at - interval "
        "'100 hours' WHERE listing_id = %s",
        [made.listing_id],
    )
    pub.conn.execute("SET session_replication_role = origin")
    shown = {k: v for k, v in _stored(amz, sku).items() if known or k != "material"}
    for hours in (60, 1):
        at = datetime.now(UTC) - timedelta(hours=hours)
        content = {"title": "Their own title"}
        statuses = ["BUYABLE", "DISCOVERABLE"]
        times = {"created_at": at, "fetched_at": at}
        _read(pub, made.listing_id, shown, content=content, statuses=statuses, **times)
    out = await check_account(
        lambda: tenant_uow(pub.world.tenant("acme")),
        account_id=pub.accounts["acme"],
        marketplace="amazon",
        job_id=made.job_id,
    )
    assert (out["sent_opened"], out["sent_closed"]) == ((1, 0) if known else (0, 0))


# ---- a value a later read refused ----


def _refuse(amz: AmzWorld, sku: str, *names: str) -> None:
    """The next read of `sku` shows a refusal that ends its send and names these attributes; it
    keeps what it was sent."""
    amz.state.spapi_get.pop(sku, None)
    (key,) = [k for k in amz.state.spapi_items if k[1] == sku]
    amz.state.spapi_items[key]["issues"] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": about}
        for code, about in (APPROVAL, *(("90193", [name]) for name in names))
    ]


async def _refused_price(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[Made, str, float]:
    """(a listing on sale whose new price a later read refused, its SKU, the price before)."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made, sku = await _on_sale(api, amz)
    price, _mrp = _amounts(amz, sku)
    await _correct(api, amz, made, selling_price=f"{price - 50:.2f}")
    newer = await _next(api, amz, made)
    await _send(api, amz, newer)
    _refuse(amz, sku, OFFER)
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1][:3] == (1, "update", "rejected")
    assert _amounts(amz, sku)[0] == price - 50
    return newer, sku, price


async def _put_back(
    api: httpx.AsyncClient, amz: AmzWorld, made: Made, price: float, **product: Any
) -> Made:
    """The seller sets the price in Kuinn to what it was, and a teammate approves it."""
    fixed = await _correct(api, amz, made, selling_price=f"{price:.2f}", **product)
    assert fixed.version_id != made.version_id
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    return fixed


async def test_a_price_put_back_after_a_later_refusal_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, sku, price = await _refused_price(api, amz, monkeypatch)
    fixed = await _put_back(api, amz, made, price)
    await _send(api, amz, fixed)
    assert OFFER in _carried(line, sku) and _amounts(amz, sku)[0] == price
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)
    # it is known now: the next update leaves what the seller sets there
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    await _send(api, amz, await _next(api, amz, fixed))
    assert OFFER not in _carried(line, sku) and _amounts(amz, sku)[0] == 399.0


async def test_a_title_put_back_after_a_later_refusal_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made, sku = await _on_sale(api, amz)
    title = _stored(amz, sku)["item_name"][0]["value"]
    newer = await _write(api, amz, made, title="Another title of the seller")
    await _send(api, amz, newer)
    _refuse(amz, sku, "item_name")
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1][:3] == (1, "update", "rejected")
    await _send(api, amz, await _write(api, amz, newer, title=title))
    assert set(_carried(line, sku)) == {"item_name"}
    assert _stored(amz, sku)["item_name"][0]["value"] == title


@pytest.mark.parametrize("back", [False, True], ids=["as it was refused", "put back"])
async def test_a_price_the_seller_set_there_after_a_later_refusal_stays(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    back: bool,
) -> None:
    made, sku, price = await _refused_price(api, amz, monkeypatch)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    made = (
        await _put_back(api, amz, made, price)
        if back
        else await _write(api, amz, made, title="Only a new title")
    )
    for _ in range(2):
        await _send(api, amz, made)
        assert OFFER not in _carried(line, sku) and _amounts(amz, sku)[0] == 399.0
        # the file keeps the value of this version, with the day it went out
        kept = (await _file(amz, made))["left_out"][sku]["price"]
        sent = amz.pub.submissions(made.listing_id)[0 if back else 1]["responded_at"]
        ours = price if back else price - 50
        assert (float(kept["value"]), datetime.fromisoformat(kept["since"])) == (ours, sent)
        made = await _next(api, amz, made)


async def test_a_price_of_one_size_put_back_after_a_later_refusal_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    one = await _family_on_sale(api, amz)
    small, medium, *_rest = one.sizes
    price, _mrp = _amounts(amz, medium)
    product = amz.pub.scalar("SELECT id FROM products WHERE sku = %s", [medium])
    await _correct(api, amz, one.made, product=product, selling_price=f"{price - 50:.2f}")
    newer = await _next(api, amz, one.made)
    await _start_and_end(api, amz, newer)
    for sku in one.sizes:
        _refuse(amz, sku, *([OFFER] if sku == medium else []))
    await _sync(amz.pub, one.made.listing_id)
    assert _outcomes(amz, newer)[-1][:3] == (1, "update", "rejected")
    await amz.control(spapi_price={small: {"our_price": "398"}})

    fixed = await _put_back(api, amz, newer, price, product=product)
    await _start_and_end(api, amz, fixed)
    assert OFFER in _carried(line, medium) and _amounts(amz, medium)[0] == price
    assert OFFER not in _carried(line, small) and _amounts(amz, small)[0] == 398.0
    # then a new title: no price of any size goes
    await amz.control(spapi_price={medium: {"our_price": "399"}})
    await _start_and_end(api, amz, await _next(api, amz, fixed))
    assert not [sku for sku in one.sizes if OFFER in _carried(line, sku)]
    assert (_amounts(amz, small)[0], _amounts(amz, medium)[0]) == (398.0, 399.0)


# ---- the stops, and the step each one names ----


@pytest.mark.parametrize("half", ["price", "mrp"])
async def test_a_pair_that_does_not_fit_stops_until_one_side_moves(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, half: str
) -> None:
    made, sku = await _on_sale(api, amz)
    price, mrp = _amounts(amz, sku)
    if half == "price":  # a new price in Kuinn, and a lower MRP at the marketplace
        await _correct(api, amz, made, selling_price=f"{price - 10:.2f}")
        await amz.control(spapi_price={sku: {"mrp": str(price - 20)}})
        words = PRICE_ABOVE_MESSAGE.format(amount=f"{price - 20:.0f}")
        step: dict[str, Any] = {"mrp": str(mrp)}
        then = (price - 10, mrp)
    else:
        await _correct(api, amz, made, mrp=f"{price + 10:.2f}")
        await amz.control(spapi_price={sku: {"our_price": str(price + 20)}})
        words = MRP_BELOW_MESSAGE.format(amount=f"{price + 20:.0f}")
        step = {"our_price": str(price + 5)}
        then = (price + 5, price + 10)
    writes, before = len(line.asked), _amounts(amz, sku)
    newer = await _next(api, amz, made)
    job_id = await _send(api, amz, newer)
    assert _said(amz, job_id) == ("failed", "PRICE_ABOVE_MRP", words)
    assert len(line.asked) == writes and _amounts(amz, sku) == before
    assert len(_outcomes(amz, made)) == 1
    assert amz.pub.listing(made.listing_id)["status"] == "failed"

    await amz.control(spapi_price={sku: step})  # as the sentence says, in Seller Central
    await _send(api, amz, newer)
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)
    assert _amounts(amz, sku) == then


@pytest.mark.parametrize("too_early", [False, True], ids=["in order", "published too early"])
@pytest.mark.parametrize("half", ["price", "mrp"])
async def test_the_step_in_kuinn_after_a_pair_that_does_not_fit(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, half: str, too_early: bool
) -> None:
    """The other way the sentence names, done in its order: the value, the text, the approval."""
    made, sku = await _on_sale(api, amz)
    price, _mrp = _amounts(amz, sku)
    if half == "price":
        await _correct(api, amz, made, selling_price=f"{price - 10:.2f}")
        await amz.control(spapi_price={sku: {"mrp": str(price - 20)}})
        fix, then = {"selling_price": f"{price - 30:.2f}"}, (price - 30, price - 20)
    else:
        await _correct(api, amz, made, mrp=f"{price + 10:.2f}")
        await amz.control(spapi_price={sku: {"our_price": str(price + 20)}})
        fix, then = {"mrp": f"{price + 40:.2f}"}, (price + 20, price + 40)
    stopped = await _next(api, amz, made)
    _status, code, words = _said(amz, await _send(api, amz, stopped))
    step = "lower the price" if half == "price" else "raise the MRP"
    assert code == "PRICE_ABOVE_MRP"
    assert (
        f"Or {step} in Kuinn, change at least one word of the text, save it, get it approved and "
        "publish." in words
    )

    same = await _correct(api, amz, stopped, **fix)
    assert same.version_id == stopped.version_id
    if too_early:  # the value alone is not enough: the approval was for the old one
        again = await publish_one(api, amz.pub, same)
        await _run(again["job_id"])
        assert amz.pub.job(again["job_id"])["error_code"] == "FACTS_CHANGED_SINCE_APPROVAL"
        assert (await _approve(api, amz, same))["http_status"] == 409

    text = amz.pub.scalar(
        "SELECT content_json->'content'->>'title' FROM listing_versions WHERE id = %s",
        [same.version_id],
    )
    await _send(api, amz, await _write(api, amz, same, title=f"{text} New"))
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)
    assert _amounts(amz, sku) == then


async def test_a_price_that_cannot_be_read_stops_a_new_price_and_no_new_text(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    price, _mrp = _amounts(amz, sku)
    offer = _stored(amz, sku).pop(OFFER)
    amz.state.spapi_offer[sku] = str(price)  # only the list of offers has it
    await _send(api, amz, await _next(api, amz, made))
    assert OFFER not in _carried(line, sku)

    writes = len(line.asked)
    await _correct(api, amz, made, selling_price=f"{price - 10:.2f}")
    newer = await _next(api, amz, await _now(amz, made))
    job_id = await _send(api, amz, newer)
    assert _said(amz, job_id) == ("failed", "VALIDATION_FAILED", PRICE_UNREAD_MESSAGE)
    assert len(line.asked) == writes
    # the seller sets the price at the marketplace, and it can be read again
    _stored(amz, sku)[OFFER] = offer
    await _send(api, amz, newer)
    assert _amounts(amz, sku)[0] == price - 10


async def test_an_item_the_marketplace_no_longer_shows_is_not_updated(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_deleted=[sku])
    writes = len(line.asked)
    job_id = await _send(api, amz, await _next(api, amz, made))
    words = GONE_MESSAGE.format(name="Amazon", sku=sku)
    assert _said(amz, job_id) == ("failed", "SUBMISSION_NOT_APPLIED", words)
    assert len(line.asked) == writes and len(_outcomes(amz, made)) == 1


# ---- when it cannot be judged ----


def _store_is_down(patch: pytest.MonkeyPatch) -> None:
    """No file of a send can be read."""
    real = ObjectStorage.get

    async def get(self: Any, bucket: str, key: str, **kw: Any) -> bytes:
        if key.endswith("/payload.json"):
            raise StorageUnavailable("down")
        return await real(self, bucket, key, **kw)

    patch.setattr(ObjectStorage, "get", get)


@pytest.mark.parametrize("down", ["the store", "the marketplace", "one answer that cannot be read"])
async def test_nothing_is_sent_while_it_cannot_be_judged(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    down: str,
) -> None:
    from app.adapters.amazon.adapter import AmazonAdapter

    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    newer = await _next(api, amz, made)
    writes = len(line.asked)
    job_id = await _start(api, amz, newer)
    with monkeypatch.context() as patch:
        if down == "the store":
            _store_is_down(patch)
        elif down == "the marketplace":
            line.fault = lambda r: httpx.Response(500, json={}) if r.method == "GET" else None
        else:
            patch.setattr(AmazonAdapter, "_snapshot", lambda *_a: None)
        assert await _run(job_id) == "retry"
        line.fault = lambda _request: None
    assert len(line.asked) == writes and len(_outcomes(amz, made)) == 1
    assert await _run(job_id) == "ended"  # later: the title goes, and the price stays
    assert OFFER not in _carried(line, sku) and _amounts(amz, sku)[0] == 399.0


async def test_with_no_record_left_only_the_new_text_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
    await get_storage().delete(submissions_bucket(), key)
    await amz.control(spapi_price={sku: {"our_price": "398"}})
    await _send(api, amz, await _write(api, amz, made, title="A new title of the seller"))
    texts = {name for name in _carried(line, sku) if PHOTO not in name}
    assert texts == {"item_name"} and _amounts(amz, sku)[0] == 398.0
    left = (await _file(amz, made))["left_out"][sku]
    assert left["price"]["unknown"] is True


# ---- a send that is taken up again, and a retry ----


@pytest.mark.parametrize("record", ["there", "gone"])
async def test_a_send_with_no_answer_goes_again_as_it_was(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, record: str
) -> None:
    made, sku = await _on_sale(api, amz)
    price, mrp = _amounts(amz, sku)
    await amz.control(spapi_price={sku: {"mrp": str(mrp + 100)}})
    await _correct(api, amz, made, selling_price=f"{price - 50:.2f}")
    newer = await _next(api, amz, made)
    await amz.control(spapi_drop_after_write=[sku])
    job_id = await _start(api, amz, newer)
    assert await _run(job_id) == "retry"
    assert _outcomes(amz, made)[-1] == (1, "update", "pending", None)
    # meanwhile the seller moves the MRP once more, and the title
    if record == "gone":
        key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
        await get_storage().delete(submissions_bucket(), key)
        await amz.control(spapi_price={sku: {"mrp": str(mrp + 200)}})
    assert await _run(job_id) == "ended"
    first, second = line.bodies[sku][-2:]
    if record == "there":
        assert first == second and _amounts(amz, sku) == (price - 50, mrp + 100)
    else:  # judged anew, never everything
        assert _amounts(amz, sku) == (price - 50, mrp + 200)
        assert {p["path"] for p in second["patches"]} == {p["path"] for p in first["patches"]}
    assert _outcomes(amz, made)[-1] == (1, "update", "accepted", None)


async def test_a_send_taken_up_again_waits_for_the_store(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    newer = await _next(api, amz, made)
    await amz.control(spapi_drop_after_write=[sku])
    job_id = await _start(api, amz, newer)
    assert await _run(job_id) == "retry"
    writes = len(line.asked)
    with monkeypatch.context() as patch:
        _store_is_down(patch)
        assert await _run(job_id) == "retry"
    assert len(line.asked) == writes
    assert _outcomes(amz, made)[-1] == (1, "update", "pending", None)
    assert await _run(job_id) == "ended"  # later: the same request on the same row
    first, second = line.bodies[sku][-2:]
    assert first == second and _amounts(amz, sku)[0] == 399.0
    assert _outcomes(amz, made)[1:] == [(1, "update", "accepted", None)]
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_retry_carries_no_more_than_what_changed(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """A refusal that names no field asks for the whole item again."""
    made, sku = await _on_sale(api, amz)
    await amz.control(spapi_price={sku: {"our_price": "399"}})
    newer = await _next(api, amz, made)
    amz.state.spapi_issues[sku] = [
        {"code": RETRYABLE_CODE, "message": "Slow down.", "severity": "ERROR", "attributeNames": []}
    ]
    amz.state.spapi_invalid.add(sku)
    writes = len(line.bodies[sku])
    await _start_and_end(api, amz, newer)
    assert _outcomes(amz, made)[-1][2] == "rejected"
    amz.state.spapi_issues.clear()
    amz.state.spapi_invalid.clear()
    again = await retry(api, amz.pub, newer)
    assert again.status_code == 202, again.text
    while await _run(again.json()["job_id"]) == "retry":
        pass
    sent = line.bodies[sku][writes:]
    assert len(sent) > 1
    for body in sent:
        assert "/attributes/item_name" in str(body) and OFFER not in str(body)
    assert _outcomes(amz, made)[-1][2] == "accepted"
    taken = _taken(amz, newer)
    assert "content.title" in taken and not {"facts.selling_price", "facts.mrp"} & taken
    assert _amounts(amz, sku)[0] == 399.0


async def _start_and_end(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> str:
    job_id = await _start(api, amz, made)
    while await _run(job_id) == "retry":
        pass
    return job_id


@pytest.mark.parametrize("after_an_update", [False, True])
async def test_send_again_is_never_held(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    after_an_update: bool,
) -> None:
    """The seller asks for one field: its value is the one Kuinn sent before, and it goes; also
    when an update left it out in between."""
    import app.workers.status_sync as worker
    from app.core.config import get_settings

    from .auth_support import PREFIX

    on = get_settings().model_copy(update={"listing_health_enabled": "on"})
    monkeypatch.setattr(worker, "get_settings", lambda: on)
    made, sku = await _on_sale(api, amz)
    title = _stored(amz, sku)["item_name"][0]["value"]
    await amz.control(
        spapi_edit={sku: {"item_name": "Their own title"}}, spapi_price={sku: {"our_price": "399"}}
    )
    if after_an_update:
        made = await _write(api, amz, made, description="Other words for it.")
        await _send(api, amz, made)
        assert _stored(amz, sku)["item_name"][0]["value"] == "Their own title"
    await _sync(amz.pub, made.listing_id)
    view = await _view(api, amz.pub, made.listing_id)
    (asked,) = [f for f in view["items"][0]["fields"] if f["field"] == "content.title"]
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{made.listing_id}/sent/resend",
        headers=amz.world.headers(OPERATOR),
        json={
            "listing_version_id": str(made.version_id),
            "difference_ids": [asked["difference_id"]],
        },
    )
    assert got.status_code == 200, got.text
    copy = Made(made.listing_id, uuid.UUID(got.json()["listing_version_id"]), made.job_id)
    assert (await _approve(api, amz, copy))["http_status"] == 200
    calls = len(amz.state.calls)
    await _send(api, amz, copy)
    assert set(_carried(line, sku)) == {"item_name"}
    assert _stored(amz, sku)["item_name"][0]["value"] == title
    assert _amounts(amz, sku)[0] == 399.0
    assert "GET" not in [c["method"] for c in amz.state.calls[calls:]]
    assert "left_out" not in await _file(amz, made)


# ---- a family ----


async def _family_on_sale(api: httpx.AsyncClient, amz: AmzWorld) -> Family:
    one = await _new(amz)
    await _start_and_end(api, amz, one.made)
    for sku in one.sizes:
        amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
    await _sync(amz.pub, one.made.listing_id)
    return one


async def test_one_size_of_three_changes_and_the_others_keep_their_price(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _family_on_sale(api, amz)
    small, medium, *_rest = one.sizes
    price, mrp = _amounts(amz, medium)
    await amz.control(spapi_price={small: {"our_price": "399"}})
    product = amz.pub.scalar("SELECT id FROM products WHERE sku = %s", [medium])
    await _correct(api, amz, one.made, product=product, selling_price=f"{price - 50:.2f}")
    line.asked.clear()
    again = await _new_version(amz.pub, one.made)
    await _start_and_end(api, amz, again)
    assert line.asked == [("PATCH", medium)]  # nothing else changed, so nothing else goes
    assert set(_carried(line, medium)) == {OFFER}
    assert _amounts(amz, medium) == (price - 50, mrp) and _amounts(amz, small)[0] == 399.0
    _file_is_the_request(await _file(amz, again), line, [medium])
    assert _outcomes(amz, again)[-1] == (1, "update", "accepted", None)
    assert set((await _file(amz, again))["left_out"]) == set(one.skus)


async def test_one_size_that_is_gone_is_named_and_not_written(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _family_on_sale(api, amz)
    lost = one.sizes[1]
    await amz.control(spapi_deleted=[lost])
    source = adapter_source("amazon").value
    price = await open_issue(amz.world, one.made, source=source, field_path="facts.selling_price")
    line.asked.clear()
    newer = await _next(api, amz, one.made)
    job_id = await _start_and_end(api, amz, newer)
    assert line.count("PATCH") == one.once(lost) and line.count() == {}
    assert _outcomes(amz, newer)[-1][1:3] == ("update", "partially_accepted")
    _status, _code, words = _said(amz, job_id)
    assert words.startswith(f"Amazon does not find {lost}, so their change was not made."), words
    # no price went for any size, so a problem with a price is not over
    assert amz.pub.scalar("SELECT status FROM listing_issues WHERE id = %s", [price]) == "open"


async def test_a_family_that_is_gone_is_not_updated(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _family_on_sale(api, amz)
    await amz.control(spapi_deleted=one.skus)
    line.asked.clear()
    job_id = await _start_and_end(api, amz, await _next(api, amz, one.made))
    words = GONE_MESSAGE.format(name="Amazon", sku=one.parent)
    assert _said(amz, job_id) == ("failed", "SUBMISSION_NOT_APPLIED", words)
    assert line.asked == [] and len(_outcomes(amz, one.made)) == 1


async def test_a_family_taken_up_again_keeps_the_plan_of_its_file(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _family_on_sale(api, amz)
    small, medium, large = one.sizes[:3]
    price, mrp = _amounts(amz, large)
    await amz.control(
        spapi_price={
            small: {"our_price": "399"},
            medium: {"our_price": "398"},
            large: {"mrp": str(mrp + 100)},
        }
    )
    product = amz.pub.scalar("SELECT id FROM products WHERE sku = %s", [large])
    await _correct(api, amz, one.made, product=product, selling_price=f"{price - 50:.2f}")
    newer = await _next(api, amz, one.made)
    line.drop = {large}
    job_id = await _start(api, amz, newer)
    assert await _run(job_id) == "retry"
    await _until_ended(job_id)
    assert _outcomes(amz, newer)[-1] == (1, "update", "accepted", None)
    for sku in one.skus:
        for body in line.bodies[sku][1:]:
            assert "/attributes/item_name" in str(body)
            assert (OFFER in str(body)) is (sku == large)
    first, second = line.bodies[large][-2:]
    assert first == second
    # its price is new, and the MRP the seller set there stays
    assert _amounts(amz, large) == (price - 50, mrp + 100)
    assert (_amounts(amz, small)[0], _amounts(amz, medium)[0]) == (399.0, 398.0)


async def _until_ended(job_id: str) -> None:
    while await _run(job_id) == "retry":
        pass
