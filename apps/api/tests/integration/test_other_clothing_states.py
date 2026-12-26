"""Any clothing category, slice 1 [DB]: a listing that only waits for a marketplace format reads as a
draft in every place a person looks, and never leaves the building.

- Listing detail, list, list filter, Home counts and the Inbox agree, and the SQL bucket is the
  Python bucket for every listing of the tenant.
- A real problem beside the missing format (no barcode) is still the seller's job.
- Categories with a format read as before; jeans, whose Amazon format is not stored, is a draft.
- The Inbox's background re-check does not spend its scan on waiting listings.
- A listing written for another category and moved here cannot be approved until it is written
  again, whatever asks: a check, an edit, one approve or a bulk one.
- A draft blocked for the missing format is checked again when it is opened, so it stops waiting
  once the format is there.
- An approved listing that becomes, or is moved to, a category with no format cannot be sent:
  the fake marketplace is never called.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .generation_support import GenWorld, gen_world, set_status
from .publish_support import PubWorld, approved, post_publish, pub
from .review_support import OPERATOR, OWNER, REVIEWER, Made, generated, item, post_approve
from .test_other_clothing_e2e import _detail, _generated, _lift, _listed, _switch_on

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "gen_world", "pub"]
CATEGORY = "other_clothing"


@pytest.fixture(autouse=True)
def _settings_cache() -> Iterator[None]:
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _product(
    world: GenWorld, category: str = CATEGORY, *, barcode: bool = True, **attributes: str
) -> uuid.UUID:
    from decimal import Decimal

    from app.services.products import NewProduct, create_product

    from .factories import ean

    view = await create_product(
        world.principal(OPERATOR),
        NewProduct(
            sku=f"OCS-{uuid.uuid4().hex[:10].upper()}",
            title="Ribbed Tank Top",
            category=category,
            product_type="tank_tops",
            images=(),
            attributes={"color": "black", "fabric_type": "cotton", **attributes},
            mrp=Decimal("799.00"),
            selling_price=Decimal("499.00"),
            gender="women",
            product_identifier=("ean", ean()) if barcode else None,
        ),
    )
    return view.id


async def _get(api: httpx.AsyncClient, world: GenWorld, path: str, **params: Any) -> Any:
    headers = world.headers(OWNER)
    headers.pop("Idempotency-Key", None)
    got = await api.get(f"/api/v1{path}", headers=headers, params=params)
    assert got.status_code == 200, got.text
    return got.json()


async def _in_bucket(api: httpx.AsyncClient, world: GenWorld, bucket: str, made: Made) -> bool:
    page = await _get(api, world, "/listings", bucket=bucket, limit=100)
    return str(made.listing_id) in {r["id"] for r in page["data"]}


async def _issue_codes(api: httpx.AsyncClient, world: GenWorld, made: Made) -> list[str]:
    page = await _get(
        api, world, "/issues", status="open", listing_id=str(made.listing_id), limit=100
    )
    return [i["error_code"] for i in page["data"] if i["severity"] == "error"]


async def _agree(world: GenWorld) -> None:
    """For every listing of the tenant: the bucket Home counts in Python, the bucket the list
    filters by in SQL, and the state a screen shows, all from the same rows."""
    from app.db.models.listings import Listing
    from app.repositories.home import (
        HomeListingReads,
        listing_bucket_sql,
        open_errors,
        waiting_only,
    )
    from app.repositories.uow import tenant_uow
    from app.services.home import listing_bucket
    from app.services.listing_display import display_state, needs_you_counts, publish_states, waits

    async with tenant_uow(world.tenant("acme")) as uow:
        stmt = (
            HomeListingReads(uow.session, world.tenant("acme"))
            ._select()
            .where(Listing.archived_at.is_(None))
            .add_columns(listing_bucket_sql(), open_errors(), waiting_only())
        )
        rows = (await uow.session.execute(stmt)).all()
        assert rows
        listings = [r[0] for r in rows]
        counts = await needs_you_counts(uow, listings)
        states = await publish_states(uow, listings)
        for row, bucket, has_error, waiting in rows:
            n, state = counts.get(row.id, 0), states.get(row.id)
            assert bool(has_error) == (n > 0)
            assert bool(waiting) == waits(row, n, state)
            assert bucket == listing_bucket(
                row.status, row.marketplace_state, bool(has_error), bool(waiting)
            )
            if waiting and row.marketplace_state == "not_submitted":
                assert (bucket, display_state(row, n, state)) == ("draft", "draft")


# ---- waiting and nothing else ----


@pytest.mark.parametrize("marketplace", ["amazon", "flipkart"])
async def test_a_waiting_listing_is_a_draft_and_nobodys_work(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, marketplace: str
) -> None:
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    before = await _get(api, gen_world, "/home/summary")
    made = await _generated(api, gen_world, await _product(gen_world), marketplace)

    for body in (await _detail(api, gen_world, made), await _listed(api, gen_world, made)):
        assert (body["display_state"], body["needs_you_count"], body["publish_state"]) == (
            "draft",
            0,
            "waiting_for_format",
        )
    assert await _in_bucket(api, gen_world, "draft", made)
    for bucket in ("ready_to_approve", "problem"):
        assert not await _in_bucket(api, gen_world, bucket, made)
    assert await _issue_codes(api, gen_world, made) == []

    after = await _get(api, gen_world, "/home/summary")
    assert after["listings"]["draft"] - before["listings"]["draft"] == 1
    assert after["listings"]["total"] - before["listings"]["total"] == 1
    for key in ("problem", "ready_to_approve"):
        assert after["listings"][key] == before["listings"][key]
    for key in ("total", "blocked", "blocked_without_issue", "ready_to_approve"):
        assert after["needs_you"][key] == before["needs_you"][key], key
    assert str(made.listing_id) not in {i["listing_id"] for i in after["needs_you_items"]}
    await _agree(gen_world)


async def test_a_missing_barcode_is_still_the_sellers_beside_the_waiting_line(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    made = await _generated(api, gen_world, await _product(gen_world, barcode=False), "amazon")
    body = await _detail(api, gen_world, made)
    assert (body["status"], body["display_state"]) == ("blocked", "needs_you")
    assert body["publish_state"] == "waiting_for_format"
    codes = await _issue_codes(api, gen_world, made)
    assert codes == ["IDENTIFIER_MISSING"] and body["needs_you_count"] == len(codes)
    assert await _in_bucket(api, gen_world, "problem", made)
    assert not await _in_bucket(api, gen_world, "draft", made)
    await _agree(gen_world)


@pytest.mark.parametrize(
    ("reason", "shown", "bucket"),
    [("validation_errors", "draft", "draft"), ("rejected", "blocked", "problem")],
)
async def test_a_listing_blocked_for_the_missing_format_alone_before_reads_as_a_draft(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    shown: str,
    bucket: str,
) -> None:
    """A draft written before this change was blocked for it. A person's rejection stays."""
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    made = await _generated(api, gen_world, await _product(gen_world), "amazon")
    set_status(gen_world, made.listing_id, "blocked", reason)
    assert (await _detail(api, gen_world, made))["display_state"] == shown
    assert await _in_bucket(api, gen_world, bucket, made)
    await _agree(gen_world)


# ---- the categories Kuinn knows ----


async def test_jeans_with_no_stored_format_is_a_draft_not_blocked(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    jeans = await _product(gen_world, "jeans", style="Straight")
    made = await _generated(api, gen_world, jeans, "amazon")
    body = await _detail(api, gen_world, made)
    codes = {
        r[0]
        for r in gen_world.conn.execute(
            "SELECT error_code FROM listing_issues WHERE listing_id = %s AND status = 'open'"
            " AND severity = 'error'",
            [made.listing_id],
        ).fetchall()
    }
    assert codes == {"CATEGORY_NOT_MAPPED"}, codes
    assert (body["status"], body["display_state"]) == ("needs_review", "draft")
    assert body["publish_state"] == "waiting_for_format"


async def test_a_kurta_reads_ready_to_approve_as_before(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    body = await _detail(api, gen_world, made)
    assert (body["status"], body["display_state"], body["publish_state"]) == (
        "validated",
        "ready_to_approve",
        "open",
    )
    assert await _in_bucket(api, gen_world, "ready_to_approve", made)
    await _agree(gen_world)


# ---- the Inbox's background re-check ----


async def test_the_inbox_recheck_leaves_waiting_listings_out_of_its_scan(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories.listings import ListingFilter, ListingRepository
    from app.repositories.uow import tenant_uow
    from app.services import listing_display

    _switch_on(monkeypatch, gen_world.tenant("acme"))
    waiting = await _generated(api, gen_world, await _product(gen_world), "amazon")
    known = await generated(gen_world)
    asked: list[ListingFilter] = []
    real = ListingRepository.page

    async def spy(self: Any, filters: ListingFilter, **kw: Any) -> Any:
        asked.append(filters)
        return await real(self, filters, **kw)

    async def none(uow: Any, principal: Any, rows: Any, *, cap: int | None) -> Any:
        return list(rows)

    principal = gen_world.principal(OWNER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        # each listing alone, so other listings of the tenant cannot push it out of the page
        for made, skipped in ((waiting, []), (known, [known.listing_id])):
            row = gen_world.listing(made.listing_id)
            one = ListingFilter(status=row["status"], product_id=row["product_id"])
            for filters, found in (
                (one, [made.listing_id]),
                (dataclasses.replace(one, skip_waiting=True), skipped),
            ):
                page, _ = await uow.listings.page(filters, after=None, limit=10)
                assert [r.id for r in page] == found
        monkeypatch.setattr(ListingRepository, "page", spy)
        monkeypatch.setattr(listing_display, "recheck_page", none)
        await listing_display.recheck_queue(uow, principal)
    assert asked and all(f.skip_waiting for f in asked)


# ---- edits, moves and the send ----


async def _again(api: httpx.AsyncClient, world: GenWorld, made: Made, how: str) -> Made:
    """A second version of the same listing: an edit of its text, or a rewrite."""
    from .review_support import edited, run_job

    if how == "edit":
        return await edited(api, world, made)
    response = await api.post(
        f"/api/v1/listings/{made.listing_id}/regenerate", headers=world.headers(OPERATOR), json={}
    )
    assert response.status_code == 202, response.text
    job_id = uuid.UUID(response.json()["job_id"])
    await run_job(job_id)
    return Made(made.listing_id, world.listing(made.listing_id)["current_version_id"], job_id)


# Not ("edit", False): in every category an edit that leaves a draft with an open question blocked is
# refused today (409: no `edit` edge from blocked to blocked/validation_errors).
@pytest.mark.parametrize(
    ("how", "barcode"), [("edit", True), ("rewrite", True), ("rewrite", False)]
)
async def test_an_edited_or_rewritten_waiting_draft_reads_as_before(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    barcode: bool,
) -> None:
    """The open rows keep the first version's id. The draft still waits, and a missing barcode is
    still shown as the seller's job, never hidden behind the waiting."""
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    product = await _product(gen_world, barcode=barcode)
    made = await _generated(api, gen_world, product, "amazon")
    again = await _again(api, gen_world, made, how)
    assert again.version_id != made.version_id
    body = await _detail(api, gen_world, again)
    assert body["publish_state"] == "waiting_for_format"
    if barcode:
        assert (body["status"], body["display_state"]) == ("needs_review", "draft")
        refused = await post_approve(api, gen_world, REVIEWER, [item(again)])
        assert refused.json()["items"][0]["http_status"] == 422
    else:
        assert (body["status"], body["display_state"]) == ("blocked", "needs_you")
        assert body["needs_you_count"] == 1
        assert await _in_bucket(api, gen_world, "problem", again)
        home = await _get(api, gen_world, "/home/summary")
        # Home asks for the barcode as the product's question, once
        (mine,) = [i for i in home["needs_you_items"] if i["product_id"] == str(product)]
        assert (mine["kind"], mine["action"]) == ("question", "answer")
    await _agree(gen_world)


async def test_a_waiting_draft_moved_to_a_known_category_no_longer_waits(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    product = await _product(gen_world)
    made = await _generated(api, gen_world, product, "amazon")
    moved = await api.post(
        f"/api/v1/products/{product}/recategorize",
        headers=gen_world.headers(OPERATOR),
        json={"category": "tshirts"},
    )
    assert moved.status_code == 200, moved.text
    assert (moved.json()["id"], moved.json()["category"]) == (str(product), "tshirts")
    body = await _detail(api, gen_world, made)
    # its text was written for the old category: it waits to be written again, not for a format
    assert (body["status"], body["display_state"], body["publish_state"]) == (
        "blocked",
        "blocked",
        "open",
    )


# ---- a version written for another category ----


async def _moved_here(api: httpx.AsyncClient, world: GenWorld, how: str) -> Made:
    """A listing written and validated in a known category, moved here, then asked about again
    without writing it again: `Run checks`, or an edit of its text."""
    from .review_support import edited

    made = await generated(world)
    product = world.listing(made.listing_id)["product_id"]
    moved = await api.post(
        f"/api/v1/products/{product}/recategorize",
        headers=world.headers(OPERATOR),
        json={"category": CATEGORY},
    )
    assert moved.status_code == 200, moved.text
    if how == "edit":
        return await edited(api, world, made)
    checked = await api.post(
        "/api/v1/listings/validate",
        headers=world.headers(OPERATOR),
        json={"listing_id": str(made.listing_id)},
    )
    assert checked.status_code == 200, checked.text
    return made


async def _approvals(api: httpx.AsyncClient, world: GenWorld, *made: Made) -> list[dict[str, Any]]:
    response = await post_approve(api, world, REVIEWER, [item(m) for m in made])
    assert response.status_code == 200, response.text
    found: list[dict[str, Any]] = response.json()["items"]
    return found


@pytest.mark.parametrize("how", ["validate", "edit"])
async def test_a_listing_moved_here_is_never_approved_until_it_is_written_again(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Its version pins the old category's template, which has every marketplace field, so neither
    send guard sees it. The check keeps it blocked, and the approve runs that check itself, also
    on a listing whose stored status says it may be approved; one at a time and in bulk."""
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    made = [await _moved_here(api, gen_world, how) for _ in range(2)]
    for one in made:
        body = await _detail(api, gen_world, one)
        assert (body["status"], body["status_reason"]) == ("blocked", "validation_errors")
        assert (body["display_state"], body["publish_state"]) == ("needs_you", "open")
        assert await _issue_codes(api, gen_world, one) == ["CATEGORY_MISMATCH"]
    assert {i["http_status"] for i in await _approvals(api, gen_world, *made)} == {409}

    for one in made:
        set_status(gen_world, one.listing_id, "validated")
    (alone,) = await _approvals(api, gen_world, made[0])
    for got in (alone, *await _approvals(api, gen_world, *made)):
        assert got["http_status"] == 422, got
        assert [e["error_code"] for e in got["error"]["errors"]] == ["CATEGORY_MISMATCH"]
    for one in made:
        assert gen_world.listing(one.listing_id)["approved_version_id"] is None
    await _agree(gen_world)


@pytest.mark.parametrize("how", ["validate", "edit"])
async def test_without_that_check_the_moved_listing_would_be_approved(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The control: nothing else refuses the two approves of the test above."""
    from app.services import adapter_check

    _switch_on(monkeypatch, gen_world.tenant("acme"))
    monkeypatch.setattr(adapter_check, "written_for_another", lambda source: False)
    made = [await _moved_here(api, gen_world, how) for _ in range(3)]
    for one in made:
        assert gen_world.listing(one.listing_id)["status"] == "validated"
    got = await _approvals(api, gen_world, made[0])
    got += await _approvals(api, gen_world, *made[1:])
    assert [i["http_status"] for i in got] == [200, 200, 200], got


@pytest.mark.parametrize("reason", ["validation_errors", "corrections_exhausted"])
async def test_opening_a_blocked_draft_after_its_format_arrived_stops_the_waiting(
    api: httpx.AsyncClient, gen_world: GenWorld, reason: str
) -> None:
    from app.adapters.amazon import schema_check

    from .ptd_support import store

    schema_check.clear_cache()
    jeans = await _product(gen_world, "jeans", style="Straight")
    made = await _generated(api, gen_world, jeans, "amazon")
    set_status(gen_world, made.listing_id, "blocked", reason)  # as drafts were stored before
    body = await _detail(api, gen_world, made)
    assert (body["status"], body["display_state"]) == ("blocked", "draft")
    assert body["publish_state"] == "waiting_for_format"

    store(gen_world.conn, {"type": "object"}, product_type="PANTS")
    body = await _detail(api, gen_world, made)
    assert body["publish_state"] == "open"
    assert body["status"] in ("validated", "needs_review")
    assert body["display_state"] in ("ready_to_approve", "needs_review")
    assert await _in_bucket(api, gen_world, "ready_to_approve", made)
    await _agree(gen_world)
    schema_check.clear_cache()


def _never_sent(pw: PubWorld, made: Made) -> None:
    assert pw.fake.calls == []
    assert pw.submissions(made.listing_id) == []
    jobs = pw.rows(
        "SELECT id FROM job_runs WHERE kind = 'listing_publish' AND listing_id = %s",
        [made.listing_id],
    )
    assert jobs == []


async def test_a_paused_approved_listing_moved_here_cannot_be_sent(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recategorise leaves a paused listing's approval in place, so the send must refuse it."""
    _switch_on(monkeypatch, pub.world.tenant("acme"))
    made = await approved(pub)
    product = pub.listing(made.listing_id)["product_id"]
    pub.conn.execute("UPDATE listings SET paused_at = now() WHERE id = %s", [made.listing_id])
    moved = await api.post(
        f"/api/v1/products/{product}/recategorize",
        headers=pub.world.headers(OPERATOR),
        json={"category": CATEGORY},
    )
    assert moved.status_code == 200, moved.text
    pub.conn.execute("UPDATE listings SET paused_at = NULL WHERE id = %s", [made.listing_id])
    row = pub.listing(made.listing_id)
    assert (row["category"], row["status"]) == (CATEGORY, "approved")
    assert row["approved_version_id"] is not None
    response = await post_publish(api, pub, OPERATOR, [{"listing_id": str(made.listing_id)}])
    (got,) = response.json()["items"]
    assert (got["http_status"], got["job_id"]) == (409, None), got
    _never_sent(pub, made)


@pytest.mark.parametrize(
    ("back", "sent"),
    [
        ("placeholder", False),  # the placeholder type refuses it alone
        ("no_field", False),  # the template with no field refuses it alone
        (None, True),  # the control: with no guard the same listing reaches the marketplace
    ],
)
async def test_an_approved_listing_is_not_sent_for_each_reason_alone(
    api: httpx.AsyncClient, amz: AmzWorld, back: str | None, sent: bool
) -> None:
    """Through the real Amazon adapter and client, against the fake marketplace server. The
    approval itself is only possible with both guards taken away; one is then put back (`back`)
    before the send, so what refuses the send is that guard and not the approve."""
    from .publish_support import publish_one
    from .review_support import run_job

    pub = amz.pub
    with pytest.MonkeyPatch.context() as whole:
        _switch_on(whole, pub.world.tenant("acme"))
        with pytest.MonkeyPatch.context() as lifted:
            for guard in ("placeholder", "no_field"):
                _lift(lifted, guard)
            made = await _generated(api, pub.world, await _product(pub.world), "amazon")
            ok = await post_approve(api, pub.world, REVIEWER, [item(made)])
            assert ok.json()["items"][0]["http_status"] == 200, ok.text
        for guard in {"placeholder", "no_field"} - {back}:
            _lift(whole, guard)
        got = await publish_one(api, pub, made)
        assert got["job_id"] is not None, got
        await run_job(uuid.UUID(got["job_id"]))
    assert bool(amz.writes()) is sent, (got, amz.state.calls, pub.listing(made.listing_id))
    if not sent:
        assert pub.listing(made.listing_id)["status"] != "published"


async def test_an_approved_listing_whose_format_goes_missing_loses_the_approval(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.listing_validate import validate_listing

    _switch_on(monkeypatch, pub.world.tenant("acme"))
    with pytest.MonkeyPatch.context() as lifted:
        for guard in ("placeholder", "no_field"):
            _lift(lifted, guard)
        made = await _generated(api, pub.world, await _product(pub.world), "amazon")
        ok = await post_approve(api, pub.world, REVIEWER, [item(made)])
        assert ok.json()["items"][0]["http_status"] == 200, ok.text
    assert pub.listing(made.listing_id)["status"] == "approved"
    principal = pub.world.principal(OWNER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        await validate_listing(uow, principal, made.listing_id, None)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["approved_version_id"]) == ("needs_review", None)
    response = await post_publish(api, pub, OPERATOR, [{"listing_id": str(made.listing_id)}])
    assert response.json()["items"][0]["http_status"] == 409
    _never_sent(pub, made)


# ---- the writer ----


async def test_the_writer_gets_the_brands_own_words(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import generation
    from mkos_pipeline import run_listing_pipeline as real

    seen: list[Any] = []

    async def spy(gctx: Any, deps: Any) -> Any:
        seen.append(gctx)
        return await real(gctx, deps)

    _switch_on(monkeypatch, gen_world.tenant("acme"))
    monkeypatch.setattr(generation, "run_listing_pipeline", spy)
    await _generated(api, gen_world, await _product(gen_world), "amazon")
    (gctx,) = seen
    assert "tank_tops" in gctx.model_dump_json()
