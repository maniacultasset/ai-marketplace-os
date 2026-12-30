"""v2-1 Week 2 (BE-05; AC10; B4, B9) [DB]: `POST /listing-health/catalog-imports` over HTTP, with
its case matrix.

The route answers 501 unless `CATALOG_IMPORT_ENABLED` and `LISTING_HEALTH_ENABLED` are both on
for the caller's tenant. On: one `bulk_import` job about the `catalog_import` (entity = the
account) under the platform-wide `catalog_import` lock; a live import of the account is returned
as it is; one succeeded import per account per 24 h (429 with `Retry-After`); a failed import,
or one stopped on the switch or the account, does not count. Nothing reads the marketplace here (the job does).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .ops_support import job_run
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

URL = "/api/v1/listing-health/catalog-imports"
OPERATOR = "operator@acme.test"
DAY = timedelta(seconds=86_400)


@pytest.fixture
def import_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def account(
    world: GenWorld, slug: str = "acme", marketplace: str = "amazon", status: str = "active"
) -> uuid.UUID:
    """The tenant's live account on `marketplace` (made when it has none); a `revoked` one is
    always new. The seed keeps the account checks: a `needs_reconnect` row carries
    `needs_reconnect_since` (`ma_reconnect`) and a `revoked` row holds no token
    (`ck_ma_revoked_shredded`)."""
    tenant = world.tenant(slug)
    if status != "revoked":
        row = world.conn.execute(
            "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = %s"
            " AND status <> 'revoked'",
            (tenant, marketplace),
        ).fetchone()
        if row is not None:
            world.conn.execute(
                "UPDATE marketplace_accounts SET status = %s, needs_reconnect_since = CASE"
                " WHEN %s = 'needs_reconnect' THEN coalesce(needs_reconnect_since, now()) END"
                " WHERE id = %s",
                (status, status, row[0]),
            )
            return uuid.UUID(str(row[0]))
    extra: dict[str, Any] = {}
    if status == "revoked":
        extra = {"token_enc": None, "kms_key_version": None}
    elif status == "needs_reconnect":
        extra = {"needs_reconnect_since": datetime.now(UTC)}
    return f.marketplace_account(
        world.conn, tenant, marketplace=marketplace, status=status, **extra
    )


def imports(world: GenWorld, account_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = world.conn.execute(
        "SELECT id, status, payload_json, created_by FROM job_runs WHERE kind = 'bulk_import'"
        " AND entity_type = 'catalog_import' AND entity_id = %s ORDER BY queued_at",
        (account_id,),
    ).fetchall()
    return [{"id": r[0], "status": r[1], "payload": r[2], "created_by": r[3]} for r in rows]


def finished(
    world: GenWorld,
    account_id: uuid.UUID,
    status: str,
    ago: timedelta,
    slug: str = "acme",
    stopped: str | None = None,
    skus_total: int | None = None,
) -> uuid.UUID:
    when = datetime.now(UTC) - ago
    extra: dict[str, Any] = {}
    if stopped is not None:
        extra["result_json"] = {"phase": "content", "stopped": stopped, "partial": True}
    if skus_total is not None:
        extra["result_json"] = {"phase": "done", "stopped": None, "skus_total": skus_total}
    if status in ("failed", "dead_letter"):
        # a failed job carries its report (`ck_job_runs_failure_report`)
        extra["error_report_json"] = {
            "status": "failed",
            "error_code": "MARKETPLACE_UNAVAILABLE",
            "errors": [],
        }
    return job_run(
        world.conn,
        world.tenant(slug),
        entity_type="catalog_import",
        entity_id=account_id,
        payload_json={"op": "catalog_import", "marketplace_account_id": str(account_id)},
        status=status,
        started_at=when - timedelta(minutes=5),
        finished_at=when,
        **extra,
    )


async def post(
    api: httpx.AsyncClient,
    world: GenWorld,
    body: Any,
    *,
    email: str = OPERATOR,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await api.post(URL, json=body, headers=headers or world.headers(email, key))


def body_of(account_id: uuid.UUID | str) -> dict[str, str]:
    return {"marketplace_account_id": str(account_id)}


# ---- the case matrix ----


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR])
async def test_success(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None, email: str
) -> None:
    account_id = account(gen_world)
    response = await post(api, gen_world, body_of(account_id), email=email)
    assert response.status_code == 202, response.text
    out = response.json()
    assert out["status"] == "queued"
    assert out["poll_url"] == f"/api/v1/jobs/{out['job_id']}"
    [job] = imports(gen_world, account_id)
    assert str(job["id"]) == out["job_id"]
    assert job["payload"] == {"op": "catalog_import", "marketplace_account_id": str(account_id)}
    assert job["created_by"] == gen_world.user(email)
    # the one platform-wide lock (D9): one catalog import runs at a time across tenants
    lock = gen_world.scalar(
        "SELECT q.lock FROM job_runs j JOIN procrastinate_jobs q"
        " ON q.id = j.queue_job_id::bigint WHERE j.id = %s",
        [out["job_id"]],
    )
    assert lock == "catalog_import"
    audit = gen_world.count(
        "audit_log", "action = 'catalog_import.requested' AND entity_id = %s", [account_id]
    )
    assert audit == 1


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="validation")
@pytest.mark.parametrize(
    "body",
    [{}, {"marketplace_account_id": "not-a-uuid"}, {"marketplace_account_id": None},
     {"marketplace_account_id": str(uuid.uuid4()), "extra": 1}],
)  # fmt: skip
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None, body: Any
) -> None:
    response = await post(api, gen_world, body)
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


async def test_flipkart_account_is_422(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world, marketplace="flipkart")
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["type"] == "VALIDATION_FAILED"
    assert error["details"][0]["loc"] == ["body", "marketplace_account_id"]
    assert imports(gen_world, account_id) == []


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(
        URL, json=body_of(uuid.uuid4()), headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    assert response.status_code == 401


@pytest.mark.endpoint(
    "listing_health_catalog_imports_create", case="invalid_token", variant="expired"
)
@pytest.mark.endpoint(
    "listing_health_catalog_imports_create", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint(
    "listing_health_catalog_imports_create", case="invalid_token", variant="wrong_typ"
)
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    headers = {**bad_bearer(gen_world, variant), "Idempotency-Key": str(uuid.uuid4())}
    response = await post(api, gen_world, body_of(uuid.uuid4()), headers=headers)
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="wrong_role")
async def test_wrong_role(api: httpx.AsyncClient, gen_world: GenWorld, import_on: None) -> None:
    account_id = account(gen_world)
    response = await post(api, gen_world, body_of(account_id), email="reviewer@acme.test")
    assert response.status_code == 403
    assert imports(gen_world, account_id) == []


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="not_found")
async def test_not_found(api: httpx.AsyncClient, gen_world: GenWorld, import_on: None) -> None:
    response = await post(api, gen_world, body_of(uuid.uuid4()))
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="wrong_tenant")
async def test_wrong_tenant(api: httpx.AsyncClient, gen_world: GenWorld, import_on: None) -> None:
    account_id = account(gen_world, "acme")
    foreign = await post(api, gen_world, body_of(account_id), email="operator@bharat.test")
    missing = await post(api, gen_world, body_of(uuid.uuid4()), email="operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert imports(gen_world, account_id) == []


@pytest.mark.endpoint("listing_health_catalog_imports_create", case="conflict")
async def test_conflicts(api: httpx.AsyncClient, gen_world: GenWorld, import_on: None) -> None:
    account_id = account(gen_world)
    key = str(uuid.uuid4())
    first = await post(api, gen_world, body_of(account_id), key=key)
    assert first.status_code == 202
    # a replay of the key and body answers the stored body
    again = await post(api, gen_world, body_of(account_id), key=key)
    assert again.status_code == 202 and again.json() == first.json()
    # the same key with another body is refused
    other = await post(api, gen_world, body_of(uuid.uuid4()), key=key)
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    # an account that must reconnect
    revoked = account(gen_world, "bharat", status="needs_reconnect")
    response = await post(api, gen_world, body_of(revoked), email="operator@bharat.test")
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "AUTH_EXPIRED"
    assert imports(gen_world, revoked) == []


# ---- the switches ----


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"LISTING_HEALTH_ENABLED": "on"},  # only Listing Health
        {"CATALOG_IMPORT_ENABLED": "on"},  # only the catalog import
        {"LISTING_HEALTH_ENABLED": "on", "CATALOG_IMPORT_ENABLED": "off"},
    ],
)
async def test_switch_off_is_501_with_no_job_and_no_audit(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    for name in ("LISTING_HEALTH_ENABLED", "CATALOG_IMPORT_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    account_id = account(gen_world)
    response = await post(api, gen_world, body_of(account_id))
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert imports(gen_world, account_id) == []
    assert gen_world.count("audit_log", "action = 'catalog_import.requested'") == 0


async def test_revoked_account_is_409(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    revoked = account(gen_world, status="revoked")
    response = await post(api, gen_world, body_of(revoked))
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "AUTH_EXPIRED"


# ---- one live import per account (B4) ----


async def test_a_new_key_while_one_is_live_returns_the_live_job(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world)
    first = await post(api, gen_world, body_of(account_id))
    second = await post(api, gen_world, body_of(account_id))
    assert first.status_code == second.status_code == 202
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(imports(gen_world, account_id)) == 1


async def test_two_requests_at_once_make_one_job(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    """Guard-must-fail: drop the advisory lock and both find no live job, so two are queued."""
    account_id = account(gen_world)
    a, b = await asyncio.gather(
        post(api, gen_world, body_of(account_id)), post(api, gen_world, body_of(account_id))
    )
    assert a.status_code == b.status_code == 202
    assert a.json()["job_id"] == b.json()["job_id"]
    assert len(imports(gen_world, account_id)) == 1


# ---- the cooldown (B9) ----


async def test_within_24h_of_a_succeeded_import_is_429(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    """Guard-must-fail: drop the cooldown check and this is a 202."""
    account_id = account(gen_world)
    finished(gen_world, account_id, "succeeded", timedelta(hours=1))
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "RATE_LIMITED"
    retry_after = int(response.headers["Retry-After"])
    assert 22 * 3600 < retry_after <= 23 * 3600 + 1
    assert len(imports(gen_world, account_id)) == 1  # only the finished one


async def test_after_a_failed_import_is_202(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world)
    finished(gen_world, account_id, "failed", timedelta(hours=1))
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 202


@pytest.mark.parametrize("stopped", ["switch_off", "account_inactive"])
async def test_an_import_stopped_on_the_switch_or_the_account_never_cools(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None, stopped: str
) -> None:
    """A stopped import ends `succeeded` and never resumes: a seller who reconnects (or an
    operator who turns the switch back on) can import again at once."""
    account_id = account(gen_world)
    finished(gen_world, account_id, "succeeded", timedelta(hours=1), stopped=stopped)
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 202


async def test_an_import_that_found_no_listings_never_cools(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    """Amazon had nothing to give (an empty report, or a cancelled one): nothing was read, so a
    seller who has listings by now reads them at once."""
    account_id = account(gen_world)
    finished(gen_world, account_id, "succeeded", timedelta(hours=1), skus_total=0)
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 202


async def test_an_import_stopped_on_its_time_budget_still_cools(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world)
    finished(gen_world, account_id, "succeeded", timedelta(hours=1), stopped="budget")
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 429


async def test_a_day_after_a_succeeded_import_is_202(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world)
    finished(gen_world, account_id, "succeeded", DAY + timedelta(seconds=1))
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 202


async def test_another_accounts_import_never_cools_this_one(
    api: httpx.AsyncClient, gen_world: GenWorld, import_on: None
) -> None:
    account_id = account(gen_world)
    finished(gen_world, uuid.uuid4(), "succeeded", timedelta(hours=1))
    response = await post(api, gen_world, body_of(account_id))
    assert response.status_code == 202
