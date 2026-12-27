"""Amazon refuses a price, an MRP or a country of origin and the seller corrects it on the product:
the listing gets a new version with the same text, a teammate approves it and it goes out with the
new value, once, with no AI call. With no correction it is still refused."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one, run_job
from .review_support import OPERATOR, OWNER, REVIEWER, Made, item, only_item, post_approve
from .test_first_refusals import OWN_WORDS, _committed_rows, _sku

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]

OFFER = ["purchasable_offer"]
ORIGIN = ["country_of_origin"]


def _refuse(amz: AmzWorld, made: Made, code: str, names: list[str]) -> None:
    sku = _sku(amz.pub, made)
    amz.state.spapi_issues[sku] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": names}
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
) -> Made:
    """One approved listing whose first send Amazon refuses; Amazon accepts every later send."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    _refuse(amz, made, code, names or [])
    await publish_and_run(api, amz.pub, made)
    _accept(amz, made)
    assert amz.pub.listing(made.listing_id)["status"] == "failed"
    return made


async def _correct(
    api: httpx.AsyncClient, amz: AmzWorld, made: Made, email: str = OPERATOR, **patch: Any
) -> Made:
    """`PATCH /products/{id}` as the seller's product page sends it; the listing's version now."""
    product = amz.pub.listing(made.listing_id)["product_id"]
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
