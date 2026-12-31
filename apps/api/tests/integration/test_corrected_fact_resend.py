"""Amazon refuses a price, an MRP, a country of origin or a barcode and the seller corrects it on
the product (or gives the GTIN exemption in the place of the barcode): the listing gets a new version with the same text, a teammate approves it and it goes out with the
new value, once, with no AI call. With no correction it is still refused."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection
from typing import Any

import httpx
import pytest
from app.workers.errors import RetryLater

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one, run_job
from .review_support import OPERATOR, OWNER, REVIEWER, Made, edited, item, only_item, post_approve
from .test_failure_injection_jobs import Killed
from .test_first_refusals import OWN_WORDS, _committed_rows, _sku
from .test_publish_identifiers import _family, _set_barcode
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]

OFFER = ["purchasable_offer"]
ORIGIN = ["country_of_origin"]


def _refuse(amz: AmzWorld, made: Made, code: str, names: list[str]) -> None:
    """`code` is a number, or `<number>:<group>` for a number Kuinn has no row for."""
    sku = _sku(amz.pub, made)
    number, _, group = code.partition(":")
    amz.state.spapi_issues[sku] = [
        {
            "code": number,
            "message": OWN_WORDS,
            "severity": "ERROR",
            "attributeNames": names,
            "categories": [group] if group else [],
        }
    ]
    amz.state.spapi_invalid.add(sku)


def _accept(amz: AmzWorld, made: Made) -> None:
    sku = _sku(amz.pub, made)
    amz.state.spapi_issues.pop(sku, None)
    amz.state.spapi_invalid.discard(sku)


async def _refused(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str = "19038",
    names: list[str] | None = None,
    status: str = "failed",
) -> Made:
    """One approved listing whose first send Amazon refuses; Amazon accepts every later send."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    _refuse(amz, made, code, names or [])
    await publish_and_run(api, amz.pub, made)
    _accept(amz, made)
    assert amz.pub.listing(made.listing_id)["status"] == status
    return made


async def _correct(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    made: Made,
    email: str = OPERATOR,
    **patch: Any,
) -> Made:
    """`PATCH /products/{id}` as the seller's product page sends it; the listing's version now;
    `product` names one size of a family instead of the listing's own product."""
    product = patch.pop("product", None) or amz.pub.listing(made.listing_id)["product_id"]
    url = f"/api/v1/products/{product}"
    headers = amz.world.headers(email)
    etag = (await api.get(url, headers=headers)).headers["ETag"]
    response = await api.patch(url, headers={**headers, "If-Match": etag}, json=patch)
    assert response.status_code == 200, response.text
    version = amz.pub.listing(made.listing_id)["current_version_id"]
    return Made(made.listing_id, version, made.job_id)


def _version(amz: AmzWorld, version_id: uuid.UUID) -> dict[str, Any]:
    ((origin, editor, paths, content),) = amz.pub.rows(
        "SELECT origin, edited_by_user_id, changed_paths, content_json FROM listing_versions "
        "WHERE id = %s",
        [version_id],
    )
    text = {k: content[k] for k in ("content", "keywords", "attributes") if k in content}
    return {"origin": origin, "editor": editor, "paths": paths, "text": text}


def _writer_jobs(amz: AmzWorld, made: Made) -> list[tuple[Any, ...]]:
    """Every job of the listing that can call a model: the first generation and nothing else."""
    return amz.pub.rows(
        "SELECT kind, count(*) FROM job_runs WHERE listing_id = %s "
        "AND kind NOT IN ('listing_publish', 'listing_status_sync') GROUP BY kind",
        [made.listing_id],
    )


def _sent(amz: AmzWorld) -> dict[str, Any]:
    """The attributes of the last write the marketplace got."""
    writes = [c for c in amz.state.calls if c["method"] in ("PUT", "PATCH")]
    return json.loads(writes[-1]["body"])["attributes"]  # type: ignore[no-any-return]


async def _approve(
    api: httpx.AsyncClient, amz: AmzWorld, made: Made, email: str = REVIEWER
) -> dict[str, Any]:
    return only_item(await post_approve(api, amz.world, email, [item(made)]))


async def _send(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> None:
    sent = await publish_one(api, amz.pub, made)
    assert sent["http_status"] == 202, sent
    await run_job(uuid.UUID(sent["job_id"]))


@pytest.mark.parametrize(
    ("code", "names", "patch", "paths"),
    [
        ("19038", [], {"selling_price": "899.00"}, ["facts.selling_price"]),
        ("77777:INVALID_PRICE", [], {"selling_price": "899.00"}, ["facts.selling_price"]),
        ("77777:MISSING_PRICE", OFFER, {"mrp": "1999.00"}, ["facts.mrp"]),
        ("90193", OFFER, {"mrp": "1999.00"}, ["facts.mrp"]),
        (
            "90193",
            OFFER,
            {"mrp": "1999.00", "selling_price": "899.00"},
            ["facts.mrp", "facts.selling_price"],
        ),
        ("8105", ORIGIN, {"country_of_origin": "BD"}, ["facts.country_of_origin"]),
    ],
)
async def test_a_corrected_value_goes_out_after_a_teammates_approval(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    patch: dict[str, str],
    paths: list[str],
) -> None:
    made = await _refused(api, amz, monkeypatch, code, names)
    ai_before = _writer_jobs(amz, made)
    first = _version(amz, made.version_id)

    fixed = await _correct(api, amz, made, **patch)
    assert fixed.version_id != made.version_id
    new = _version(amz, fixed.version_id)
    assert new["text"] == first["text"]
    assert (new["origin"], new["paths"]) == ("edit", paths)
    assert new["editor"] == amz.world.user(OPERATOR)

    # it waits for a second person: nothing is sent by itself, and the seller is told what is next
    assert amz.writes() == 1
    assert (await publish_one(api, amz.pub, fixed))["http_status"] == 409
    owner = amz.world.headers(OWNER)
    read = (await api.get(f"/api/v1/listings/{made.listing_id}/resolution", headers=owner)).json()
    assert (read["state"], read["next_step"]["kind"]) == ("fix_ready", "approve")

    assert (await _approve(api, amz, fixed))["http_status"] == 200
    await _send(api, amz, fixed)
    assert amz.writes() == 2
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert [
        (s["listing_version_id"], s["attempt"]) for s in amz.pub.submissions(made.listing_id)
    ] == [(made.version_id, 1), (fixed.version_id, 1)]
    sent = _sent(amz)
    if "country_of_origin" in patch:
        assert sent["country_of_origin"][0]["value"] == "BD"
    else:
        (offer,) = sent["purchasable_offer"]
        now = {"mrp": "1499.00", "selling_price": "999.00", **patch}
        price = offer["our_price"][0]["schedule"][0]["value_with_tax"]
        mrp = offer["maximum_retail_price"][0]["schedule"][0]["value_with_tax"]
        assert (price, mrp) == (float(now["selling_price"]), float(now["mrp"]))
    assert _writer_jobs(amz, made) == ai_before  # no writer and no new score


def _open_errors(amz: AmzWorld, made: Made) -> list[tuple[Any, ...]]:
    return amz.pub.rows(
        "SELECT field_path, error_code FROM listing_issues "
        "WHERE listing_id = %s AND severity = 'error' AND status = 'open'",
        [made.listing_id],
    )


BARCODE = ["externally_assigned_product_identifier"]
EAN: dict[str, Any] = {"product_identifier": {"type": "ean", "value": "8901234567890"}}
EXEMPT: dict[str, Any] = {"product_identifier": None, "identifier_exemption": True}


@pytest.mark.parametrize("patch", [EAN, EXEMPT], ids=["another barcode", "the exemption"])
@pytest.mark.parametrize(
    ("code", "names", "status"),
    [
        ("100980", BARCODE, "failed"),
        ("8560", [], "failed"),
        ("4005007", [], "blocked"),
        ("4005008", [], "blocked"),
        ("4005011", [], "failed"),
    ],
)
async def test_a_corrected_barcode_goes_out_after_a_teammates_approval(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    status: str,
    patch: dict[str, Any],
) -> None:
    made = await _refused(api, amz, monkeypatch, code, names, status)
    ai_before = _writer_jobs(amz, made)
    first = _version(amz, made.version_id)

    fixed = await _correct(api, amz, made, **patch)
    assert fixed.version_id != made.version_id
    new = _version(amz, fixed.version_id)
    assert new["text"] == first["text"]
    assert (new["origin"], new["paths"]) == ("edit", ["facts.identifier"])
    assert new["editor"] == amz.world.user(OPERATOR)

    # it waits for a second person: nothing is sent by itself
    assert amz.writes() == 1
    assert (await publish_one(api, amz.pub, fixed))["http_status"] == 409
    assert await _state(api, amz, fixed) == {"kind": "approve", "can_approve": True}

    assert (await _approve(api, amz, fixed))["http_status"] == 200
    assert (await _state(api, amz, fixed))["kind"] == "none"  # nothing asks for the barcode again
    assert amz.writes() == 1
    await _send(api, amz, fixed)
    assert amz.writes() == 2
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert _open_errors(amz, made) == []  # Amazon took the barcode: its refusal is over
    sent = _sent(amz)
    if patch is EXEMPT:
        assert BARCODE[0] not in sent
        assert sent["supplier_declared_has_product_identifier_exemption"][0]["value"] is True
    else:
        assert sent[BARCODE[0]][0]["value"] == "8901234567890"
    assert _writer_jobs(amz, made) == ai_before


async def test_a_corrected_barcode_found_after_a_lost_answer_ends_its_refusal(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The create with the new barcode is stored, its answer never comes, and the next run finds
    the item there."""
    made = await _refused(api, amz, monkeypatch, "100980", BARCODE)
    fixed = await _correct(api, amz, made, **EAN)
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    amz.state.spapi_drop_after_write.add(_sku(amz.pub, made))
    sent = await publish_one(api, amz.pub, fixed)
    with pytest.raises(RetryLater):
        await run_job(uuid.UUID(sent["job_id"]))
    assert _open_errors(amz, made) != []
    await run_job(uuid.UUID(sent["job_id"]))
    assert amz.writes() == 2
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert _open_errors(amz, made) == []


async def test_a_barcode_changed_after_amazon_took_the_listing_makes_no_version(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update never carries a barcode, so a new version would send nothing of the change."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    await publish_and_run(api, amz.pub, made)
    (key,) = [k for k in amz.state.spapi_items if k[1] == _sku(amz.pub, made)]
    amz.state.spapi_items[key]["issues"] = [
        {"code": "4005008", "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
    ]
    await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["status"] == "blocked"
    same = await _correct(api, amz, made, **EAN)
    assert same.version_id == made.version_id
    assert amz.writes() == 1


async def test_a_barcode_change_leaves_a_listing_refused_for_something_else_alone(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch, "8571", status="blocked")  # a wait, no barcode
    same = await _correct(api, amz, made, **EAN)
    assert same.version_id == made.version_id
    assert amz.writes() == 1


@pytest.mark.parametrize("level", ["style", "size"])
@pytest.mark.parametrize(
    ("code", "names", "status"), [("100980", BARCODE, "failed"), ("4005008", [], "blocked")]
)
async def test_a_barcode_of_one_size_is_corrected_on_the_size_or_exempted_on_the_style(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    status: str,
    level: str,
) -> None:
    """Every item of the family is refused, each size for its barcode."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    for one in (sku, *kids):
        amz.state.spapi_issues[one] = [
            {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": names}
        ]
        amz.state.spapi_invalid.add(one)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_issues.clear()
    amz.state.spapi_invalid.clear()
    writes = amz.writes()
    assert amz.pub.listing(made.listing_id)["status"] == status

    if level == "size":
        fixed = await _correct(api, amz, made, product=kids[sorted(kids)[0]], **EAN)
    else:  # the style's exemption reaches only the sizes that have no barcode
        for kid in kids.values():
            _set_barcode(amz.pub, kid, None)
        fixed = await _correct(api, amz, made, identifier_exemption=True)
    assert fixed.version_id != made.version_id
    assert _version(amz, fixed.version_id)["paths"] == ["facts.identifier"]
    assert amz.writes() == writes
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    await _send(api, amz, fixed)
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert _open_errors(amz, made) == []


async def test_the_one_who_corrected_it_cannot_approve_it(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch)
    fixed = await _correct(api, amz, made, OWNER, selling_price="899.00")
    assert fixed.version_id != made.version_id
    assert (await _approve(api, amz, fixed, OWNER))["http_status"] == 403
    assert (await _approve(api, amz, fixed))["http_status"] == 200


@pytest.mark.parametrize("patch", [{}, {"selling_price": "999.00"}, {"hsn_code": "620442"}])
async def test_without_a_correction_send_again_is_refused_as_before(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    patch: dict[str, str],
) -> None:
    made = await _refused(api, amz, monkeypatch)
    if patch:
        same = await _correct(api, amz, made, **patch)
        assert same.version_id == made.version_id
    again = await publish_one(api, amz.pub, made)
    assert (again["http_status"], again["error"]["error_code"]) == (
        409,
        "DUPLICATE_SUBMISSION_BLOCKED",
    )
    assert amz.writes() == 1


async def test_a_price_refused_twice_can_be_corrected_twice(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch)
    second = await _correct(api, amz, made, selling_price="899.00")
    await _approve(api, amz, second)
    _refuse(amz, made, "19038", [])
    await _send(api, amz, second)
    _accept(amz, made)
    assert amz.pub.listing(made.listing_id)["status"] == "failed"

    third = await _correct(api, amz, made, selling_price="799.00")
    assert third.version_id not in (made.version_id, second.version_id)
    assert (await _approve(api, amz, third))["http_status"] == 200
    await _send(api, amz, third)
    assert amz.writes() == 3
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_second_correction_before_approval_needs_a_check_and_no_new_version(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch)
    fixed = await _correct(api, amz, made, selling_price="899.00")
    again = await _correct(api, amz, made, selling_price="849.00")
    assert again.version_id == fixed.version_id
    # as for any fact changed before approval: the check runs again, then a teammate approves
    assert (await _approve(api, amz, again))["http_status"] == 409
    body = {"listing_id": str(made.listing_id), "listing_version_id": None}
    url = "/api/v1/listings/validate"
    checked = await api.post(url, headers=amz.world.headers(OPERATOR), json=body)
    assert checked.status_code == 200, checked.text
    ok = await _approve(api, amz, again)
    assert ok["http_status"] == 200, ok
    await _send(api, amz, again)
    price = _sent(amz)["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"]
    assert price == 849.0


async def test_a_price_change_leaves_a_listing_refused_for_something_else_alone(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch, "8105", ["color"])
    same = await _correct(api, amz, made, selling_price="899.00")
    assert same.version_id == made.version_id
    assert amz.pub.listing(made.listing_id)["status"] == "failed"


async def _corrected_and_approved(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> Made:
    made = await _refused(api, amz, monkeypatch)
    fixed = await _correct(api, amz, made, selling_price="899.00")
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    return fixed


async def _tolerant(job_id: Any) -> str | None:
    try:
        await run_job(uuid.UUID(str(job_id)))
    except Exception as exc:  # RetryLater between attempts is the wrapper's signal
        assert type(exc).__name__ == "RetryLater", repr(exc)
        return "retry"
    return None


async def _published_once(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> None:
    """The corrected version is on the marketplace, with one write, and cannot be sent again."""
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["published_version_id"]) == ("published", made.version_id)
    assert row["marketplace_state"] == "processing"
    assert amz.writes() == 2
    assert [s["outcome"] for s in amz.pub.submissions(made.listing_id)] == ["rejected", "accepted"]
    states = amz.pub.rows(
        "SELECT marketplace_state FROM listing_items WHERE listing_id = %s", [made.listing_id]
    )
    assert states == [("processing",)]
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409
    assert amz.writes() == 2


async def test_a_corrected_version_whose_answer_is_lost_is_read_back_as_published(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = await _corrected_and_approved(api, amz, monkeypatch)
    amz.state.spapi_drop_after_write.add(_sku(amz.pub, fixed))
    sent = await publish_one(api, amz.pub, fixed)
    assert await _tolerant(sent["job_id"]) == "retry"
    assert await _tolerant(sent["job_id"]) is None
    assert amz.pub.job(sent["job_id"])["status"] == "succeeded"
    await _published_once(api, amz, fixed)


async def test_a_corrected_version_read_back_after_a_dead_worker_is_published(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers.periodic import reap_once
    from tests.support.fault_transport import FaultTransport

    fixed = await _corrected_and_approved(api, amz, monkeypatch)
    asgi = httpx.ASGITransport(amz.app)
    amz.transport = FaultTransport(asgi, after_write=Killed())  # type: ignore[arg-type]
    sent = await publish_one(api, amz.pub, fixed)
    with pytest.raises(Killed):
        await run_job(uuid.UUID(sent["job_id"]))
    amz.transport = None
    amz.pub.conn.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
        [sent["job_id"]],
    )
    assert uuid.UUID(sent["job_id"]) in (await reap_once()).requeued
    assert await _tolerant(sent["job_id"]) is None
    await _published_once(api, amz, fixed)


async def test_send_again_after_a_lost_answer_reads_and_writes_nothing_more(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marketplace cannot be read either, so the job ends; Send again finds the item."""
    fixed = await _corrected_and_approved(api, amz, monkeypatch)
    sku = _sku(amz.pub, fixed)
    amz.state.spapi_drop_after_write.add(sku)
    sent = await publish_one(api, amz.pub, fixed)
    assert await _tolerant(sent["job_id"]) == "retry"
    amz.transport = httpx.MockTransport(lambda _request: httpx.Response(503, json={}))
    while await _tolerant(sent["job_id"]) == "retry":
        pass
    amz.transport = None
    assert amz.pub.job(sent["job_id"])["status"] == "dead_letter"
    assert amz.pub.listing(fixed.listing_id)["status"] == "failed"
    await _send(api, amz, fixed)
    await _published_once(api, amz, fixed)


async def test_a_removed_listing_whose_answer_is_lost_is_read_back_as_published(
    api: httpx.AsyncClient, amz: AmzWorld
) -> None:
    """Its sizes were stored as removed: the edited version, approved again, takes that away."""
    made = await approved(amz.pub)
    await publish_and_run(api, amz.pub, made)
    with amz.pub.conn.transaction():
        amz.pub.conn.execute("SET LOCAL session_replication_role = replica")
        amz.pub.conn.execute(
            "UPDATE listing_items SET marketplace_state = 'removed' WHERE listing_id = %s",
            [made.listing_id],
        )
        amz.pub.conn.execute(
            "UPDATE listings SET status = 'blocked', marketplace_state = 'removed', "
            "status_reason = 'marketplace_action_required' WHERE id = %s",
            [made.listing_id],
        )
    again = await publish_one(api, amz.pub, made)
    assert again["http_status"] == 409, again  # an accepted version never goes out twice
    fresh = await edited(api, amz.world, made, email=OPERATOR)
    assert (await _approve(api, amz, fresh))["http_status"] == 200
    amz.state.spapi_drop_after_write.add(_sku(amz.pub, fresh))
    sent = await publish_one(api, amz.pub, fresh)
    assert sent["http_status"] == 202, sent
    assert await _tolerant(sent["job_id"]) == "retry"
    assert await _tolerant(sent["job_id"]) is None
    assert amz.pub.job(sent["job_id"])["status"] == "succeeded"
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "processing")
    assert amz.writes() == 3  # the same content and key once more, as for every lost update


async def _state(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> dict[str, Any]:
    """The step the listing shows, and whether the teammate's Approve is offered."""
    url = f"/api/v1/listings/{made.listing_id}"
    headers = amz.world.headers(REVIEWER)
    read = (await api.get(f"{url}/resolution", headers=headers)).json()
    detail = (await api.get(url, headers=headers)).json()
    return {"kind": read["next_step"]["kind"], "can_approve": detail["can_approve"]}


def _price(amz: AmzWorld) -> float:
    offer = _sent(amz)["purchasable_offer"][0]
    return float(offer["our_price"][0]["schedule"][0]["value_with_tax"])


async def test_a_price_changed_after_the_approval_gets_its_own_version(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = await _corrected_and_approved(api, amz, monkeypatch)
    ai_before = _writer_jobs(amz, fixed)
    third = await _correct(api, amz, fixed, selling_price="849.00")
    assert third.version_id != fixed.version_id
    assert await _state(api, amz, third) == {"kind": "approve", "can_approve": True}
    assert (await _approve(api, amz, third))["http_status"] == 200
    await _send(api, amz, third)
    assert (amz.writes(), _price(amz)) == (2, 849.0)
    assert amz.pub.listing(third.listing_id)["status"] == "published"
    assert _writer_jobs(amz, third) == ai_before


@pytest.mark.parametrize("way", ["the price again", "the text"])
async def test_a_price_changed_while_the_send_waits_never_offers_a_dead_approve(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    fixed = await _corrected_and_approved(api, amz, monkeypatch)
    ai_before = _writer_jobs(amz, fixed)
    sent = await publish_one(api, amz.pub, fixed)
    same = await _correct(api, amz, fixed, selling_price="849.00")
    assert same.version_id == fixed.version_id
    await run_job(uuid.UUID(sent["job_id"]))
    assert amz.writes() == 1  # the old price is never sent
    assert amz.pub.listing(fixed.listing_id)["status"] == "needs_review"

    # this version was approved once: no approval can take it further, so none is offered
    assert (await _approve(api, amz, fixed))["http_status"] == 409
    assert await _state(api, amz, fixed) == {"kind": "edit_content", "can_approve": False}

    if way == "the text":
        fresh, price = await edited(api, amz.world, fixed, email=OPERATOR), 849.0
    else:
        fresh, price = await _correct(api, amz, fixed, selling_price="829.00"), 829.0
    assert fresh.version_id != fixed.version_id
    assert await _state(api, amz, fresh) == {"kind": "approve", "can_approve": True}
    assert (await _approve(api, amz, fresh))["http_status"] == 200
    await _send(api, amz, fresh)
    assert (amz.writes(), _price(amz)) == (2, price)
    assert amz.pub.listing(fixed.listing_id)["status"] == "published"
    assert _writer_jobs(amz, fixed) == ai_before


async def test_one_size_partly_refused_can_be_corrected(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single item Amazon took without its price: the item exists, so a change reaches it."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    amz.state.spapi_reject["purchasable_offer"] = ("19038", OWN_WORDS)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_reject.clear()
    assert amz.pub.listing(made.listing_id)["status_reason"] == "publish_partial"
    fixed = await _correct(api, amz, made, selling_price="899.00")
    assert fixed.version_id != made.version_id
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    await _send(api, amz, fixed)
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def _one_size_refused(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    status: str = "failed",
) -> tuple[Made, dict[str, uuid.UUID], str]:
    """A family of which Amazon took everything but one size; it takes every later send."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    refused = sorted(kids)[1]
    amz.state.spapi_issues[refused] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": names}
    ]
    amz.state.spapi_invalid.add(refused)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_issues.pop(refused, None)
    amz.state.spapi_invalid.discard(refused)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["published_version_id"]) == (status, None)
    return made, kids, refused


def _writes(amz: AmzWorld, after: int) -> list[tuple[str, str, dict[str, Any]]]:
    """Method, SKU and attributes of every write but the first `after`."""
    out = []
    for call in [c for c in amz.state.calls if c["method"] in ("PUT", "PATCH")][after:]:
        body = json.loads(call["body"])
        values = body.get("attributes") or {
            p["path"].removeprefix("/attributes/"): p["value"] for p in body["patches"]
        }
        out.append((call["method"], call["path"].rsplit("/", 1)[1], values))
    return out


async def _joins(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    fixed: Made,
    refused: str,
    writes: int,
    changed: Collection[str] = (),
) -> dict[str, Any]:
    """The corrected version is approved and sent: the refused size as a new item, and of the other
    ones only `changed`, as a change. What the new item carries."""
    assert await _state(api, amz, fixed) == {"kind": "approve", "can_approve": True}
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    assert amz.writes() == writes  # nothing goes out by itself
    await _send(api, amz, fixed)
    row = amz.pub.listing(fixed.listing_id)
    assert (row["status"], row["published_version_id"]) == ("published", fixed.version_id)
    sent = _writes(amz, writes)
    assert [(how, sku) for how, sku, _ in sent if how == "PUT"] == [("PUT", refused)]
    items = {
        sku for (sku,) in amz.pub.rows(
            "SELECT seller_sku FROM listing_items WHERE listing_id = %s", [fixed.listing_id]
        )
    }  # fmt: skip
    assert sorted(sku for how, sku, _ in sent if how == "PATCH") == sorted(changed)
    assert {key[1] for key in amz.state.spapi_items} >= items
    assert not any(BARCODE[0] in values for how, _, values in sent if how == "PATCH")
    return next(values for how, _, values in sent if how == "PUT")


@pytest.mark.parametrize("level", ["style", "size"])
async def test_a_corrected_size_joins_its_family(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    made, kids, refused = await _one_size_refused(api, amz, monkeypatch, "19038", [])
    writes = amz.writes()
    product = kids[refused] if level == "size" else None
    fixed = await _correct(api, amz, made, product=product, selling_price="450.00")
    assert fixed.version_id != made.version_id
    # a new price of the style is one of every size; the others have what they had
    changed = [] if level == "size" else [size for size in kids if size != refused]
    await _joins(api, amz, fixed, refused, writes, changed)
    assert _open_errors(amz, made) == []


async def test_a_partly_taken_family_says_what_comes_next(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, _kids, _refused_size = await _one_size_refused(api, amz, monkeypatch, "19038", [])
    url = f"/api/v1/listings/{made.listing_id}/resolution"
    read = (await api.get(url, headers=amz.world.headers(OWNER))).json()
    assert read["next_step"] == {
        **read["next_step"],
        "kind": "none",
        "text": "The marketplace accepted only a part of this listing. Correct what it refused, "
        "then approve and send. Kuinn adds the missing sizes and sends changes for the others.",
    }


@pytest.mark.parametrize("level", ["size", "style"])
@pytest.mark.parametrize(
    ("code", "names", "status"), [("100980", BARCODE, "failed"), ("4005008", [], "blocked")]
)
async def test_a_size_refused_for_its_barcode_joins_its_family_with_another_one(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    status: str,
    level: str,
) -> None:
    """The other sizes are on Amazon and keep the barcode they have there."""
    made, kids, refused = await _one_size_refused(api, amz, monkeypatch, code, names, status)
    writes = amz.writes()
    url = f"/api/v1/listings/{made.listing_id}/resolution"
    step = (await api.get(url, headers=amz.world.headers(OWNER))).json()["next_step"]
    assert "Amazon already has the listing" not in step.get("text", "")
    if level == "size":
        fixed = await _correct(api, amz, made, product=kids[refused], **EAN)
    else:  # the style's exemption reaches only the size that has no barcode
        _set_barcode(amz.pub, kids[refused], None)
        fixed = await _correct(api, amz, made, identifier_exemption=True)
    assert fixed.version_id != made.version_id
    assert _version(amz, fixed.version_id)["paths"] == ["facts.identifier"]
    values = await _joins(api, amz, fixed, refused, writes)
    if level == "size":
        assert values[BARCODE[0]][0]["value"] == "8901234567890"
    else:
        assert BARCODE[0] not in values
        assert values["supplier_declared_has_product_identifier_exemption"][0]["value"] is True
    assert _open_errors(amz, made) == []


async def test_a_barcode_refused_on_a_size_amazon_has_stays_open_when_another_joins(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Amazon took one size with an error on its barcode and refused another one for its price. A
    change carries no barcode, so only Seller Central ends the first one."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    has, refused = sorted(kids)[0], sorted(kids)[1]
    for size, code, names in ((has, "100980", BARCODE), (refused, "19038", [])):
        amz.state.spapi_issues[size] = [
            {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": names}
        ]
    amz.state.spapi_invalid.add(refused)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_issues.clear()
    amz.state.spapi_invalid.clear()
    writes = amz.writes()
    same = await _correct(api, amz, made, product=kids[has], **EAN)
    assert same.version_id == made.version_id  # that size keeps the barcode Amazon has
    fixed = await _correct(api, amz, made, product=kids[refused], selling_price="450.00")
    assert fixed.version_id != made.version_id
    await _joins(api, amz, fixed, refused, writes)
    assert _open_errors(amz, made) == [("facts.identifier", _code_of(amz, made))]


@pytest.mark.parametrize(
    ("missing", "read", "in_seller_central"),
    [
        (("90193", OFFER), ("100980", BARCODE), True),
        (("100980", BARCODE), ("8560", []), False),
        (("8560", []), ("100980", BARCODE), False),
    ],
    ids=["its price", "its barcode", "its barcode, no field named"],
)
async def test_a_barcode_error_of_a_read_is_judged_by_the_size_it_is_about(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    missing: tuple[str, list[str]],
    read: tuple[str, list[str]],
    in_seller_central: bool,
) -> None:
    """Amazon never took one size, and a read shows an error on the barcode of a size it has. That
    barcode changes in Seller Central only; Kuinn asks for another one just for the missing size."""
    made, kids, _refused_size = await _one_size_refused(api, amz, monkeypatch, *missing)
    has = sorted(kids)[0]
    (held,) = [key for key in amz.state.spapi_items if key[1] == has]
    amz.state.spapi_items[held]["issues"] = [
        {"code": read[0], "message": OWN_WORDS, "severity": "ERROR", "attributeNames": read[1]}
    ]
    await _sync(amz.pub, made.listing_id)
    url = f"/api/v1/listings/{made.listing_id}/resolution"

    async def text() -> str:
        found = (await api.get(url, headers=amz.world.headers(OWNER))).json()
        assert found["next_step"]["kind"] == "edit_identifier"
        return str(found["next_step"]["text"])

    before = await text()
    assert ("Change the barcode in Seller Central" in before) is in_seller_central
    assert ("Check the barcode on the product" in before) is not in_seller_central
    if in_seller_central:
        same = await _correct(api, amz, made, product=kids[has], **EAN)
        assert same.version_id == made.version_id and await text() == before


def _code_of(amz: AmzWorld, made: Made) -> str:
    return str(
        amz.pub.scalar(
            "SELECT error_code FROM listing_issues WHERE listing_id = %s "
            "AND field_path = 'facts.identifier' ORDER BY created_at LIMIT 1",
            [made.listing_id],
        )
    )
