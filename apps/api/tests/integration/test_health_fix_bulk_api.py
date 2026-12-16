"""v2-5 W2-C T17 (AC14, AC18 bulk; CD8, CD16): bulk "fix selected" over HTTP, as app_rw, on the
pipeline stub [DB].

`POST /listing-health/fixes`: 202 with one answer per item in request order (a fix and its
check job, the listing kept as it is until the check passes, or the item's own refusal code); two scans of one listing -> the second
`LISTING_BUSY`; another tenant's or an unknown scan -> that item `NOT_FOUND`, the others proceed;
more than 200 items 422 `BATCH_TOO_LARGE`, an empty or duplicated list 422 `VALIDATION_FAILED`,
both with nothing written; the admission refusal 429 with nothing written; a replay answers the
stored body, another body under the key 409; `admin` 403; 401 without or with a bad token;
Listing Health off or `pilot` without the tenant 501."""

from __future__ import annotations

import types
import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import enqueue_scan, run_fix, switch
from .jobs_support import bad_token
from .review_support import Made, generated, item, only_item, post_approve, run_job
from .test_health_fix_api import FIX_KEY, _any_scan, _on, _scanned, demo_defs

__all__ = ["_on", "demo_defs", "gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

URL = "/api/v1/listing-health/fixes"
OWNER, REVIEWER, ADMIN = "owner@acme.test", "reviewer@acme.test", "admin@acme.test"


async def _bulk(
    api: httpx.AsyncClient,
    world: GenWorld,
    items: list[dict[str, Any]],
    email: str = OWNER,
    key: str | None = None,
) -> httpx.Response:
    return await api.post(URL, json={"items": items}, headers=world.headers(email, key))


def _count(world: GenWorld, table: str, tenant: str = "acme") -> int:
    return int(
        world.scalar(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608
            [world.tenant(tenant)],
        )
    )


def _fixes_of(world: GenWorld, listing_id: uuid.UUID) -> int:
    return int(
        world.scalar(
            "SELECT count(*) FROM optimization_versions WHERE listing_id = %s", [listing_id]
        )
    )


def _counts(world: GenWorld) -> tuple[int, int]:
    return _count(world, "optimization_versions"), _count(world, "job_runs")


@pytest.mark.endpoint("listing_health_fixes_create", case="success")
async def test_bulk_fix_answers_each_item_in_request_order(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    first, scan_a = await _scanned(gen_world)
    second, scan_b = await _scanned(gen_world)
    was = {m.listing_id: gen_world.listing(m.listing_id)["status"] for m in (first, second)}
    # a second scan of the first listing: the second item on one listing is LISTING_BUSY
    job, scan_a2 = await enqueue_scan(
        gen_world.tenant("acme"), version=first.version_id, listing=first.listing_id
    )
    await run_job(job)
    missing = uuid.uuid4()
    response = await _bulk(
        api,
        gen_world,
        [
            {"scan_id": str(scan_b)},
            {"scan_id": str(missing)},
            {"scan_id": str(scan_a), "issue_keys": [FIX_KEY]},
            {"scan_id": str(scan_a2)},
        ],
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert [d["scan_id"] for d in data] == [str(scan_b), str(missing), str(scan_a), str(scan_a2)]
    fixed = [d for d in data if d["error_code"] is None]
    assert len(fixed) == 2 and all(d["fix_id"] and d["job_id"] for d in fixed)
    assert data[1]["error_code"] == "NOT_FOUND"
    # the run order is by listing id, so either scan of the first listing may be the busy one
    busy = [d for d in (data[2], data[3]) if d["error_code"] == "LISTING_BUSY"]
    assert len(busy) == 1 and busy[0]["fix_id"] is None
    # deferred (tech-lead doc v1.1 2.13): each listing keeps its status until its check job
    # passes; one fix and its check job per listing
    for made in (first, second):
        assert gen_world.listing(made.listing_id)["status"] == was[made.listing_id]
        assert _fixes_of(gen_world, made.listing_id) == 1
    assert _count(gen_world, "optimization_versions") == 2


async def test_one_refused_item_leaves_the_others(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """Partial failure: a stale scan (the listing moved on) refuses alone; the other item's fix
    and job are written (each item in its own savepoint)."""
    stale, stale_scan = await _scanned(gen_world)
    fresh, fresh_scan = await _scanned(gen_world)
    fresh_again = await generated(gen_world)  # unrelated listing, untouched
    was = gen_world.listing(stale.listing_id)["status"]
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE health_scans SET listing_version_id = %s WHERE id = %s",
            [fresh_again.version_id, stale_scan],
        )
    response = await _bulk(
        api, gen_world, [{"scan_id": str(stale_scan)}, {"scan_id": str(fresh_scan)}]
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data[0]["error_code"] == "STALE_VERSION" and data[0]["fix_id"] is None
    assert data[1]["error_code"] is None and data[1]["fix_id"]
    # deferred: the stale item wrote nothing; the fresh one has its fix and check job
    assert gen_world.listing(stale.listing_id)["status"] == was
    assert _fixes_of(gen_world, stale.listing_id) == 0
    assert _fixes_of(gen_world, fresh.listing_id) == 1
    job = gen_world.scalar(
        "SELECT status FROM job_runs WHERE id = %s", [uuid.UUID(data[1]["job_id"])]
    )
    assert job == "queued"


@pytest.mark.endpoint("listing_health_fixes_create", case="validation")
@pytest.mark.parametrize(
    "items",
    [
        [],
        [{"scan_id": "00000000-0000-4000-8000-000000000001"}] * 2,
        [{"scan_id": str(uuid.uuid4()), "issue_keys": []}],
        [{"scan_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4())}],
        [{"scan_id": "not-a-uuid"}],
    ],
)
async def test_bad_items_are_422(
    api: httpx.AsyncClient, gen_world: GenWorld, items: list[dict[str, Any]]
) -> None:
    before = _counts(gen_world)
    response = await _bulk(api, gen_world, items)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    assert _counts(gen_world) == before


async def test_201_items_are_batch_too_large_with_nothing_written(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    before = _counts(gen_world)
    items = [{"scan_id": str(uuid.uuid4())} for _ in range(201)]
    response = await _bulk(api, gen_world, items)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "BATCH_TOO_LARGE"
    assert _counts(gen_world) == before


async def test_200_unknown_items_are_200_not_found_answers(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import budget

    async def admitted(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(budget, "admit", admitted)  # the cap itself is not under test here
    items = [{"scan_id": str(uuid.uuid4())} for _ in range(200)]
    response = await _bulk(api, gen_world, items)
    assert response.status_code == 202, response.text
    assert {d["error_code"] for d in response.json()["data"]} == {"NOT_FOUND"}


async def test_admission_refusal_is_429_with_nothing_written(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import budget

    _made, scan_id = await _scanned(gen_world)
    seen: list[Any] = []

    async def refused(tenant_id: uuid.UUID, now: Any, *, amount: Any = None) -> str:
        seen.append(amount)
        return "tenant"

    monkeypatch.setattr(budget, "admit", refused)
    before = _counts(gen_world)
    response = await _bulk(api, gen_world, [{"scan_id": str(scan_id)}])
    assert response.status_code == 429, response.text
    assert response.json()["error"]["type"] == "BUDGET_EXCEEDED"
    assert _counts(gen_world) == before
    from app.workers.budget import GENERATION_RESERVATION_USD

    assert seen == [GENERATION_RESERVATION_USD]


@pytest.mark.endpoint("listing_health_fixes_create", case="conflict")
async def test_replay_and_key_reuse(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    made, scan_id = await _scanned(gen_world)
    key = f"bulk-{uuid.uuid4()}"
    items = [{"scan_id": str(scan_id)}]
    first = await _bulk(api, gen_world, items, key=key)
    again = await _bulk(api, gen_world, items, key=key)
    assert first.status_code == again.status_code == 202, first.text
    assert again.json() == first.json()
    assert _count(gen_world, "optimization_versions") == 1
    reused = await _bulk(
        api, gen_world, [{"scan_id": str(scan_id), "issue_keys": [FIX_KEY]}], key=key
    )
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    assert made.listing_id


@pytest.mark.endpoint("listing_health_fixes_create", case="wrong_role")
async def test_admin_cannot_bulk_fix(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await _bulk(api, gen_world, [{"scan_id": str(uuid.uuid4())}], email=ADMIN)
    assert response.status_code == 403


async def test_a_reviewer_may_bulk_fix(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    """CD16: `listing:regenerate`, as V1 regenerate (the reviewer then cannot approve what it
    asked for: maker-checker, proved for the single fix in `test_health_fix_api.py`)."""
    response = await _bulk(api, gen_world, [{"scan_id": str(uuid.uuid4())}], email=REVIEWER)
    assert response.status_code == 202, response.text


async def test_a_reviewer_cannot_approve_the_versions_its_bulk_fix_drafted(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """CD16 (T17): the reviewer who asked for the bulk fix is the drafted version's maker, so its
    own approve is `MAKER_CHECKER_VIOLATION` (the drafted fix stays `validated`); another member
    approves."""
    made, scan_id = await _scanned(gen_world)
    response = await _bulk(
        api, gen_world, [{"scan_id": str(scan_id), "issue_keys": [FIX_KEY]}], email=REVIEWER
    )
    assert response.status_code == 202, response.text
    (answer,) = response.json()["data"]
    assert answer["error_code"] is None and answer["job_id"], answer
    # the check job hands the deferred fix to its apply job, which drafts the version
    assert await run_fix(gen_world, uuid.UUID(answer["job_id"])) is not None
    state, after, maker = gen_world.conn.execute(
        "SELECT o.state, o.after_version_id, v.generated_by_user_id FROM optimization_versions o"
        " JOIN listing_versions v ON v.id = o.after_version_id WHERE o.id = %s",
        [answer["fix_id"]],
    ).fetchone() or (None, None, None)
    assert state == "validated" and after is not None
    assert maker == gen_world.user(REVIEWER)
    assert gen_world.listing(made.listing_id)["status"] == "needs_review"
    drafted = Made(made.listing_id, after, made.job_id)
    own = only_item(await post_approve(api, gen_world, REVIEWER, [item(drafted)]))
    assert own["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"
    assert (
        gen_world.scalar(
            "SELECT state FROM optimization_versions WHERE id = %s", [answer["fix_id"]]
        )
        == "validated"
    )
    other = only_item(await post_approve(api, gen_world, OWNER, [item(drafted)]))
    assert other["http_status"] == 200, other


@pytest.mark.endpoint("listing_health_fixes_create", case="wrong_tenant")
async def test_another_tenants_scan_is_that_items_not_found(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    made, scan_id = await _scanned(gen_world)
    before = (
        _count(gen_world, "optimization_versions", "bharat"),
        _count(gen_world, "job_runs", "bharat"),
    )
    response = await _bulk(api, gen_world, [{"scan_id": str(scan_id)}], email="owner@bharat.test")
    assert response.status_code == 202, response.text
    assert response.json()["data"][0]["error_code"] == "NOT_FOUND"
    after = (
        _count(gen_world, "optimization_versions", "bharat"),
        _count(gen_world, "job_runs", "bharat"),
    )
    assert after == before
    assert gen_world.listing(made.listing_id)["status"] != "generating"


@pytest.mark.endpoint("listing_health_fixes_create", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    response = await api.post(
        URL, json={"items": [{"scan_id": str(uuid.uuid4())}]}, headers={"Idempotency-Key": "k-1"}
    )
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_fixes_create", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_fixes_create", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_fixes_create", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    response = await api.post(
        URL,
        json={"items": [{"scan_id": str(uuid.uuid4())}]},
        headers={**headers, "Idempotency-Key": "k-2"},
    )
    assert response.status_code == 401


@pytest.mark.parametrize("value", ["off", "pilot"])
async def test_switch_off_or_pilot_without_the_tenant_is_501(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    switch(monkeypatch, value, pilot=str(uuid.uuid4()) if value == "pilot" else "")
    before = _counts(gen_world)
    response = await _bulk(api, gen_world, [{"scan_id": str(uuid.uuid4())}])
    assert response.status_code == 501, response.text
    assert _counts(gen_world) == before


async def test_no_propose_fix_refuses_the_whole_bulk_and_writes_nothing(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bulk is off whenever the single fix is: a pipeline pin without `propose_fix` answers the
    whole request 409 `NOT_IMPLEMENTED` "Fixes are not available yet." before admission, with no
    fix, job or idempotency key written. Engine-independent: not `stub_only`."""
    import mkos_pipeline
    from app.workers import fix_seam

    made, scan_id = await _any_scan(gen_world)
    before = gen_world.listing(made.listing_id)
    was = (*_counts(gen_world), _count(gen_world, "idempotency_keys"))
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)  # a real pin has none
    fix_seam.propose_fix_available.cache_clear()
    try:
        response = await _bulk(api, gen_world, [{"scan_id": str(scan_id)}])
    finally:
        fix_seam.propose_fix_available.cache_clear()
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."
    assert (*_counts(gen_world), _count(gen_world, "idempotency_keys")) == was
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column


@pytest.mark.parametrize("fixes", ["off", "pilot"])
async def test_fixes_switch_off_refuses_the_whole_bulk_and_writes_nothing(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    fixes: str,
) -> None:
    """`LISTING_HEALTH_FIXES_ENABLED` off, or `pilot` without the caller's tenant: the whole bulk
    is the single fix's 409 "Fixes are not available yet.", nothing written. Engine-independent."""
    made, scan_id = await _any_scan(gen_world)
    switch(monkeypatch, "on", str(uuid.uuid4()), fixes=fixes)
    before = gen_world.listing(made.listing_id)
    was = (*_counts(gen_world), _count(gen_world, "idempotency_keys"))
    response = await _bulk(api, gen_world, [{"scan_id": str(scan_id)}])
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."
    assert (*_counts(gen_world), _count(gen_world, "idempotency_keys")) == was
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column


@pytest.mark.stub_only
async def test_fixes_switch_pilot_with_the_tenant_accepts_the_bulk(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, scan_id = await _scanned(gen_world)
    switch(monkeypatch, "on", str(gen_world.tenant("acme")), fixes="pilot")
    response = await _bulk(api, gen_world, [{"scan_id": str(scan_id), "issue_keys": [FIX_KEY]}])
    assert response.status_code == 202, response.text
    assert _fixes_of(gen_world, made.listing_id) == 1
