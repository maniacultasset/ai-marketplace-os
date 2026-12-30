"""SI13 T5 (AC4, AC5; P:A3, D13-D14; CP-D6, CP-D13): the catalog and brand-restriction pre-check
inside the marketplace dry-run job, on the in-process adapter. Its items join the preview's
(`|preview` rows), an ERROR blocks approval through SI11's gate, a restriction opens the
`permission_decision` task with Amazon's Seller Central link, and a failed check never blocks."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Severity
from mkos_schemas.errors import ErrorItem

from .conftest import LOCAL_HOSTS
from .preview_support import prev, preview_jobs, preview_rows
from .publish_support import PubWorld
from .review_support import REVIEWER, edited, generated, item, post_approve, run_job
from .test_remote_preview_revert import _set_colour

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["prev"]

LINK = "https://sellercentral.amazon.in/hz/approvalrequest?asin=B0ABCDEF12"
ASIN = "B0ABCDEF12"


def _catalog(code: str, severity: Severity, path: str = "facts.identifier") -> ErrorItem:
    from app.adapters.amazon.mapping import error

    text = {
        "catalog:other_brand": "This barcode belongs to another brand on Amazon.",
        "catalog:same_brand": "Amazon already has this product; your offer will join it.",
        "catalog:similar_brand": "Amazon lists this barcode under a similar brand name.",
    }[code]
    found = error(path, ErrorCode.IDENTIFIER_DUPLICATE, text)
    return found.model_copy(update={"severity": severity, "raw_code": code})


def _restricted(link: str) -> ErrorItem:
    from app.adapters.amazon.precheck import from_restrictions

    reply = {
        "restrictions": [
            {
                "reasons": [
                    {
                        "reasonCode": "APPROVAL_REQUIRED",
                        "message": "You need approval.",
                        "links": [{"resource": link}],
                    }
                ]
            }
        ]
    }
    (found,) = from_restrictions(reply)
    return found


def _script(pw: PubWorld, *items: ErrorItem, **over: Any) -> None:
    from app.adapters.base import PrecheckResult

    pw.fake.precheck_result = PrecheckResult(
        items=items, checked=1, scope=("facts.identifier", "listing"), **over
    )


async def _checked(pw: PubWorld, listing_id: uuid.UUID) -> dict[str, Any]:
    for job in preview_jobs(pw, listing_id):
        if job["status"] == "queued":
            await run_job(job["id"])
    return preview_jobs(pw, listing_id)[0]


def _open(pw: PubWorld, listing_id: uuid.UUID) -> list[dict[str, Any]]:
    return [r for r in preview_rows(pw, listing_id) if r["status"] == "open"]


# ---- AC5: another brand's barcode blocks; the same or a similar brand warns ----


async def test_other_brand_blocks_approval(api: httpx.AsyncClient, prev: PubWorld) -> None:
    _script(prev, _catalog("catalog:other_brand", Severity.ERROR))
    made = await generated(prev.world)
    job = await _checked(prev, made.listing_id)
    (row,) = _open(prev, made.listing_id)
    assert (row["field_path"], row["error_code"], row["severity"]) == (
        "facts.identifier",
        "IDENTIFIER_DUPLICATE",
        "error",
    )
    assert row["marketplace_code"] == "catalog:other_brand"
    assert job["result_json"]["precheck"] == {"checked": 1, "matched": [], "failed": 0}
    assert prev.fake.precheck_calls == [True]  # restrictions on: one switch (cut #3 sets False)
    listing = prev.listing(made.listing_id)
    assert listing["remote_check_status"] == "issues"
    assert (listing["status"], listing["status_reason"]) == ("blocked", "validation_errors")
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] in (409, 422)


@pytest.mark.parametrize("code", ["catalog:same_brand", "catalog:similar_brand"])
async def test_same_or_similar_brand_only_warns(
    api: httpx.AsyncClient, prev: PubWorld, code: str
) -> None:
    matched = (("SKU", ASIN),) if code == "catalog:same_brand" else ()
    _script(prev, _catalog(code, Severity.WARNING), matched=matched)
    made = await generated(prev.world)
    job = await _checked(prev, made.listing_id)
    (row,) = _open(prev, made.listing_id)
    assert (row["severity"], row["marketplace_code"]) == ("warning", code)
    assert job["result_json"]["precheck"]["matched"] == ([ASIN] if matched else [])
    assert prev.listing(made.listing_id)["remote_check_status"] == "clean"
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] == 200


# ---- AC4: a restricted brand opens the Seller Central step with the link ----


async def _permission_task(pw: PubWorld, listing_id: uuid.UUID) -> tuple[Any, ...]:
    (task,) = pw.rows(
        "SELECT t.kind, t.question FROM listing_issues i JOIN human_tasks t "
        "ON t.id = i.human_task_id WHERE i.listing_id = %s AND i.status = 'open' "
        "AND i.error_code = 'ACCOUNT_PERMISSION_DENIED'",
        [listing_id],
    )
    return task


async def test_restricted_brand_task_carries_the_link(prev: PubWorld) -> None:
    _script(prev, _restricted(LINK))
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    kind, question = await _permission_task(prev, made.listing_id)
    assert kind == "permission_decision" and LINK in question


async def test_restricted_brand_bad_link_is_dropped(prev: PubWorld) -> None:
    _script(prev, _restricted(LINK.replace("https://", "http://")))
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    kind, question = await _permission_task(prev, made.listing_id)
    assert kind == "permission_decision" and "http" not in question


# ---- a failed pre-check never blocks ----


async def test_failed_precheck_never_blocks(api: httpx.AsyncClient, prev: PubWorld) -> None:
    from app.adapters.base import PrecheckResult

    prev.fake.precheck_result = PrecheckResult(failed=("SKU",), checked=1)
    made = await generated(prev.world)
    job = await _checked(prev, made.listing_id)
    assert job["status"] == "succeeded"
    assert job["result_json"]["precheck"]["failed"] == 1
    assert _open(prev, made.listing_id) == []
    assert prev.listing(made.listing_id)["remote_check_status"] == "clean"
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] == 200


@pytest.mark.parametrize(
    "reply",
    [{}, {"restrictions": [{"reasons": [{"reasonCode": "SOMETHING_NEW", "message": "Wait."}]}]}],
    ids=["not_read", "unknown_reason"],
)
async def test_a_restriction_warning_never_blocks_or_asks(
    api: httpx.AsyncClient, prev: PubWorld, reply: dict[str, Any]
) -> None:
    """It is shown and nothing more: no question, no second check, and approval stays open."""
    from app.adapters.amazon.precheck import from_restrictions

    _script(prev, *from_restrictions(reply))
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    (row,) = _open(prev, made.listing_id)
    assert (row["severity"], row["field_path"]) == ("warning", "listing")
    assert row["marketplace_code"].startswith("restriction:")
    tasks = "SELECT count(*) FROM human_tasks t JOIN listing_issues i ON i.human_task_id = t.id"
    assert prev.scalar(tasks + " WHERE i.listing_id = %s", [made.listing_id]) == 0
    assert len(preview_jobs(prev, made.listing_id)) == 1
    assert prev.listing(made.listing_id)["remote_check_status"] == "clean"
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] == 200


async def test_a_failed_search_says_not_checked(prev: PubWorld) -> None:
    from app.adapters.amazon.precheck import barcode_of

    seen: list[Any] = []
    real = prev.fake.precheck_catalog

    async def refused(sent: Any, *, restrictions: bool) -> Any:
        from app.adapters.base import PrecheckResult

        await real(sent, restrictions=restrictions)
        seen[:] = [u.seller_sku for u in sent.units() if barcode_of(sent, u) is not None]
        return PrecheckResult(failed=tuple(seen), checked=len(seen))

    prev.fake.precheck_catalog = refused
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    assert seen
    rows = _open(prev, made.listing_id)
    assert [r["marketplace_code"] for r in rows] == ["catalog:not_checked"] * len(seen)
    assert {r["severity"] for r in rows} == {"warning"}
    assert prev.listing(made.listing_id)["remote_check_status"] == "clean"


@pytest.mark.parametrize(
    ("judged", "own_issue"),
    [(True, False), (True, True), (False, False)],
    ids=["facts_judged_before", "own_issue_there", "new_facts"],
)
async def test_a_search_with_no_answer_keeps_the_block(
    api: httpx.AsyncClient, prev: PubWorld, judged: bool, own_issue: bool
) -> None:
    """Only an answer closes what an earlier search found, whatever else the marketplace says
    about that field; the next validate asks again. Facts the rules never judged move the listing
    on their own verdict, and the approve gate still refuses it."""
    from app.adapters.amazon.client import failure
    from app.adapters.amazon.mapping import error
    from app.adapters.base import MarketplaceUnavailable, PrecheckResult

    def codes() -> list[tuple[str, str]]:
        rows = _open(prev, made.listing_id)
        return sorted((r["severity"], r["marketplace_code"]) for r in rows)

    def state() -> tuple[str, str]:
        listing = prev.listing(made.listing_id)
        return listing["status"], listing["status_reason"]

    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    if judged:
        await _set_colour(api, prev, made.listing_id, "red")
    _script(prev, _catalog("catalog:other_brand", Severity.ERROR))
    await _set_colour(api, prev, made.listing_id, "black")
    assert state() == ("blocked", "validation_errors")
    known = ("error", "catalog:other_brand")
    assert codes() == [known]

    prev.fake.precheck_error = MarketplaceUnavailable(
        failure(ErrorCode.MARKETPLACE_UNAVAILABLE, "down")
    )
    if own_issue:
        own = error("facts.identifier", ErrorCode.VALUE_NOT_ALLOWED, "Not a valid barcode.")
        prev.fake.preview_errors = [own.model_copy(update={"raw_code": "99300"})]
    await _set_colour(api, prev, made.listing_id, "red")
    assert state() == (("blocked", "validation_errors") if judged else ("validated", None))
    assert {known, ("warning", "catalog:not_checked")} <= set(codes())
    assert (("error", "99300") in codes()) is own_issue
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] in (409, 422)

    prev.fake.precheck_error, prev.fake.preview_errors = None, []
    prev.fake.precheck_result = PrecheckResult(checked=1, scope=("facts.identifier", "listing"))
    await _set_colour(api, prev, made.listing_id, "black" if own_issue else "red")
    assert codes() == []
    response = await post_approve(api, prev.world, REVIEWER, [item(made)])
    assert response.json()["items"][0]["http_status"] == 200


async def test_precheck_adapter_error_never_fails_the_job(prev: PubWorld) -> None:
    from app.adapters.amazon.client import failure
    from app.adapters.base import MarketplaceUnavailable

    prev.fake.precheck_error = MarketplaceUnavailable(
        failure(ErrorCode.MARKETPLACE_UNAVAILABLE, "down")
    )
    made = await generated(prev.world)
    job = await _checked(prev, made.listing_id)
    assert job["status"] == "succeeded"
    assert job["result_json"]["remote_check"] == "clean"
    assert job["result_json"]["precheck"]["failed"] == 1


# ---- switches, replay and closure ----


async def test_precheck_flag_off_makes_no_call(
    prev: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_CATALOG_PRECHECK_ENABLED", "false")
    get_settings.cache_clear()
    made = await generated(prev.world)
    job = await _checked(prev, made.listing_id)
    assert prev.fake.precheck_calls == [] and "precheck" not in job["result_json"]


async def test_preview_flag_off_runs_no_job(
    prev: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_VALIDATION_PREVIEW_ENABLED", "false")
    get_settings.cache_clear()
    made = await generated(prev.world)
    assert preview_jobs(prev, made.listing_id) == []
    assert prev.fake.precheck_calls == []


async def test_replay_searches_once(prev: PubWorld) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.remote_preview import request_preview

    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    async with tenant_uow(prev.world.tenant("acme")) as uow:
        listing = await uow.listings.get(made.listing_id)
        assert await request_preview(uow, listing, made.version_id) is None
    assert len(preview_jobs(prev, made.listing_id)) == 1
    assert prev.fake.precheck_calls == [True]


async def test_a_fixed_barcode_closes_the_error(api: httpx.AsyncClient, prev: PubWorld) -> None:
    from app.adapters.base import PrecheckResult

    _script(prev, _catalog("catalog:other_brand", Severity.ERROR))
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)
    assert len(_open(prev, made.listing_id)) == 1
    prev.fake.precheck_result = PrecheckResult(checked=1, scope=("facts.identifier",))
    await edited(api, prev.world, made)
    for job in preview_jobs(prev, made.listing_id):
        if job["status"] == "queued":
            await run_job(job["id"])
    assert _open(prev, made.listing_id) == []


async def test_another_tenant_sees_no_row(prev: PubWorld) -> None:
    _script(prev, _catalog("catalog:other_brand", Severity.ERROR))
    made = await generated(prev.world)
    await _checked(prev, made.listing_id)

    def seen(slug: str) -> tuple[Any, ...]:
        conn = prev.conn
        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.tenant_id', %s, true)", [str(prev.world.tenant(slug))]
            )
            conn.execute("SET LOCAL ROLE app_rw")
            issues = conn.execute(
                "SELECT count(*) FROM listing_issues WHERE listing_id = %s", [made.listing_id]
            ).fetchone()
            jobs = conn.execute(
                "SELECT count(*) FROM job_runs WHERE listing_id = %s AND result_json ? 'precheck'",
                [made.listing_id],
            ).fetchone()
        assert issues is not None and jobs is not None
        return issues[0], jobs[0]

    assert seen("acme")[0] >= 1 and seen("acme")[1] == 1  # the owner sees its row and job
    assert seen("bharat") == (0, 0)
