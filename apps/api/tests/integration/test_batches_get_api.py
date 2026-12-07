"""v2-2 T22 (AC5, AC6; D4): `GET /api/v1/batches/{batch_id}` as app_rw.

The counts match `job_runs` (a waiting generation apart from a queued one), the driver envelope
matches its `result_json`, an `approve` batch reads with no driver, another tenant's batch is the
same 404 as a missing one, every role reads, and the switch off is 501."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb

from . import factories as f
from .auth_support import PREFIX
from .bulk_draft_support import draft_on, switch
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, bad_token, insert_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]


def url(batch_id: uuid.UUID | str) -> str:
    return f"{PREFIX}/batches/{batch_id}"


def hdrs(jw: JobWorld, email: str = "operator@acme.test") -> dict[str, str]:
    out = headers(jw, email)
    out.pop("Idempotency-Key", None)
    return out


def generate_batch(jw: JobWorld, slug: str = "acme") -> uuid.UUID:
    tenant = jw.tenant(slug)
    return f.batch(
        jw.conn,
        tenant,
        kind="generate",
        item_count=4,
        created_by_user_id=jw.world.user(f"operator@{slug}.test"),
    )


def generation(jw: JobWorld, batch_id: uuid.UUID, **columns: Any) -> uuid.UUID:
    tenant = jw.tenant("acme")
    listing = f.listing(jw.conn, tenant)
    return insert_job(
        jw.conn, tenant, kind="listing_generate", entity_type="listing", entity_id=listing,
        listing_id=listing, batch_id=batch_id, **columns,
    )  # fmt: skip


# ---- the case matrix ----


@pytest.mark.endpoint("batches_get", case="success")
@pytest.mark.parametrize("role", ["owner", "operator", "reviewer", "admin"])
async def test_batches_get_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    batch_id = generate_batch(imports_db)
    generation(imports_db, batch_id)  # waiting
    generation(imports_db, batch_id, queue_job_id="1")  # queued
    generation(
        imports_db, batch_id, status="running", attempt=1, started_at="2026-12-05T00:00:00Z",
        queue_job_id="2", lease_expires_at="2099-01-01T00:00:00Z",
    )  # fmt: skip
    generation(
        imports_db, batch_id, status="succeeded", attempt=1, started_at="2026-12-05T00:00:00Z",
        finished_at="2026-12-05T00:01:00Z", queue_job_id="3",
    )  # fmt: skip
    driver = insert_job(
        imports_db.conn, imports_db.tenant("acme"), entity_type="import_draft", entity_id=batch_id,
        payload_json={"op": "import_draft", "batch_id": str(batch_id)},
        result_json=Jsonb({"sent": 4, "skipped": {"busy": 1}, "not_sent": 0,
                           "stopped_reason": None}),
    )  # fmt: skip
    response = await api.get(url(batch_id), headers=hdrs(imports_db, f"{role}@acme.test"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts_by_state"] == {
        "waiting": 1, "queued": 1, "running": 1, "succeeded": 1, "partial": 0, "failed": 0,
        "cancelled": 0, "dead_letter": 0,
    }  # fmt: skip
    assert body["driver"]["job_id"] == str(driver)
    assert (body["driver"]["sent"], body["driver"]["skipped"]) == (4, {"busy": 1})
    assert (body["kind"], body["item_count"]) == ("generate", 4)


@pytest.mark.endpoint("batches_get", case="validation")
async def test_batches_get_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await api.get(url("not-a-uuid"), headers=hdrs(imports_db))
    assert response.status_code == 422


@pytest.mark.endpoint("batches_get", case="missing_auth")
async def test_batches_get_missing_auth(imports_db: JobWorld, api: httpx.AsyncClient) -> None:
    assert (await api.get(url(uuid.uuid4()))).status_code == 401


@pytest.mark.endpoint("batches_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("batches_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("batches_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_batches_get_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    response = await api.get(url(uuid.uuid4()), headers=bad_token(imports_db, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("batches_get", case="not_found")
async def test_batches_get_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await api.get(url(uuid.uuid4()), headers=hdrs(imports_db))
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("batches_get", case="wrong_tenant")
async def test_batches_get_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = generate_batch(imports_db)
    foreign = await api.get(url(batch_id), headers=hdrs(imports_db, "operator@bharat.test"))
    missing = await api.get(url(uuid.uuid4()), headers=hdrs(imports_db, "operator@bharat.test"))
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


# ---- the rest of T22 ----


async def test_an_approve_batch_has_no_driver(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = f.batch(
        imports_db.conn,
        imports_db.tenant("acme"),
        created_by_user_id=imports_db.world.user("operator@acme.test"),
    )
    response = await api.get(url(batch_id), headers=hdrs(imports_db))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "approve" and body["driver"] is None
    assert set(body["counts_by_state"].values()) == {0}


async def test_off_is_501(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id = generate_batch(imports_db)
    switch(monkeypatch, "off")
    response = await api.get(url(batch_id), headers=hdrs(imports_db))
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
