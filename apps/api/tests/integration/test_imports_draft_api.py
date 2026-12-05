"""v2-2 T16 (AC1, AC6; D2, D3, D4, B6): `POST /api/v1/imports/{import_id}/draft` as app_rw.

One call writes one `generate` batch and one driver job (`bulk_import` on `import_draft`) in one
transaction; a replay returns the same body; one live run per tenant; nothing to draft is 409
with nothing written (no batch, no job, no stored key); 501 while the switch is off."""

from __future__ import annotations

import uuid

import httpx
import pytest

from .bulk_draft_support import (
    batch_row,
    draft_on,
    draft_url,
    driver_row,
    imported,
    switch,
    written,
)
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, bad_token, count

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]
BODY = {"marketplaces": ["amazon"]}


async def draft(
    api: httpx.AsyncClient,
    jw: JobWorld,
    import_id: uuid.UUID | str,
    email: str = "operator@acme.test",
    key: str | None = None,
    body: dict[str, object] | None = None,
) -> httpx.Response:
    return await api.post(draft_url(import_id), headers=headers(jw, email, key), json=body or BODY)


def keys(jw: JobWorld, tenant: uuid.UUID) -> int:
    return count(jw.conn, "SELECT count(*) FROM idempotency_keys WHERE tenant_id = %s", [tenant])


# ---- the case matrix ----


@pytest.mark.endpoint("imports_draft", case="success")
@pytest.mark.parametrize("role", ["owner", "operator"])
async def test_imports_draft_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    import_id = await imported(imports_db, api, n=3)
    response = await draft(
        api,
        imports_db,
        import_id,
        f"{role}@acme.test",
        body={"marketplaces": ["amazon", "flipkart"]},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    batch_id, job_id = uuid.UUID(body["batch_id"]), uuid.UUID(body["job_id"])
    assert body["item_count"] == 6
    assert body["poll_url"] == f"/api/v1/jobs/{job_id}"
    assert body["batch_url"] == f"/api/v1/batches/{batch_id}"
    batch = batch_row(imports_db, batch_id)
    assert (batch["kind"], batch["import_id"], batch["item_count"]) == ("generate", import_id, 6)
    job = driver_row(imports_db, job_id)
    assert (job["kind"], job["entity_type"], job["entity_id"], job["status"]) == (
        "bulk_import", "import_draft", batch_id, "queued",
    )  # fmt: skip
    assert job["payload_json"]["op"] == "import_draft"
    assert set(job["payload_json"]) == {"op", "batch_id", "marketplaces", "import_id"}


@pytest.mark.endpoint("imports_draft", case="validation")
@pytest.mark.parametrize("case", ["no_key", "no_marketplace", "three", "bad_uuid", "extra"])
async def test_imports_draft_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, case: str
) -> None:
    import_id = await imported(imports_db, api, n=1)
    hdrs = headers(imports_db)
    url, body = draft_url(import_id), dict(BODY)
    if case == "no_key":
        hdrs.pop("Idempotency-Key")
    elif case == "no_marketplace":
        body = {"marketplaces": []}
    elif case == "three":
        body = {"marketplaces": ["amazon", "flipkart", "amazon"]}
    elif case == "bad_uuid":
        url = draft_url("not-a-uuid")
    else:
        body = {**BODY, "product_ids": []}
    response = await api.post(url, headers=hdrs, json=body)
    assert response.status_code in (400, 422), response.text
    assert written(imports_db, imports_db.tenant("acme")) == (0, 0)


@pytest.mark.endpoint("imports_draft", case="missing_auth")
async def test_imports_draft_missing_auth(imports_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await api.post(draft_url(uuid.uuid4()), json=BODY)
    assert response.status_code == 401


@pytest.mark.endpoint("imports_draft", case="invalid_token", variant="expired")
@pytest.mark.endpoint("imports_draft", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("imports_draft", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_imports_draft_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    hdrs = {**bad_token(imports_db, variant), "Idempotency-Key": str(uuid.uuid4())}
    assert (await api.post(draft_url(uuid.uuid4()), headers=hdrs, json=BODY)).status_code == 401


@pytest.mark.endpoint("imports_draft", case="wrong_role")
@pytest.mark.parametrize("role", ["reviewer", "admin"])
async def test_imports_draft_wrong_role(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    import_id = await imported(imports_db, api, n=1)
    response = await draft(api, imports_db, import_id, f"{role}@acme.test")
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"
    assert written(imports_db, imports_db.tenant("acme")) == (0, 0)


@pytest.mark.endpoint("imports_draft", case="not_found")
async def test_imports_draft_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await draft(api, imports_db, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("imports_draft", case="wrong_tenant")
async def test_imports_draft_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """Another tenant's import answers exactly as a missing one, and nothing is written."""
    import_id = await imported(imports_db, api, n=1)
    foreign = await draft(api, imports_db, import_id, "operator@bharat.test")
    missing = await draft(api, imports_db, uuid.uuid4(), "operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    for slug in ("acme", "bharat"):
        assert written(imports_db, imports_db.tenant(slug)) == (0, 0)


@pytest.mark.endpoint("imports_draft", case="conflict")
async def test_imports_draft_conflict(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """Replay: the same body and no second row; the same key with other marketplaces: 409."""
    import_id = await imported(imports_db, api, n=2)
    key = str(uuid.uuid4())
    first = await draft(api, imports_db, import_id, key=key)
    again = await draft(api, imports_db, import_id, key=key)
    assert first.status_code == again.status_code == 202
    assert again.json() == first.json()
    assert written(imports_db, imports_db.tenant("acme")) == (1, 1)
    other = await draft(api, imports_db, import_id, key=key, body={"marketplaces": ["flipkart"]})
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


# ---- the rest of T16 ----


async def test_a_live_import_job_is_409(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=1)
    imports_db.conn.execute(
        "UPDATE job_runs SET status = 'queued', finished_at = NULL "
        "WHERE id = (SELECT job_id FROM imports WHERE id = %s)",
        [import_id],
    )
    response = await draft(api, imports_db, import_id)
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "INVALID_STATUS_TRANSITION"


async def test_one_live_run_per_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=1)
    first = await draft(api, imports_db, import_id)
    assert first.status_code == 202, first.text
    second = await draft(api, imports_db, import_id)
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "RATE_LIMITED"
    imports_db.conn.execute(
        "UPDATE job_runs SET status = 'succeeded', finished_at = now() WHERE id = %s",
        [uuid.UUID(first.json()["job_id"])],
    )
    imports_db.conn.execute("UPDATE listings SET status = 'created'")
    third = await draft(api, imports_db, import_id)
    assert third.status_code in (202, 409), third.text  # 409 when every listing moved on


async def test_budget_refused_writes_nothing(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=1)
    imports_db.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0 WHERE id = %s", [tenant])
    before = keys(imports_db, tenant)
    response = await draft(api, imports_db, import_id)
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "BUDGET_EXCEEDED"
    assert written(imports_db, tenant) == (0, 0) and keys(imports_db, tenant) == before


async def test_nothing_eligible_is_409_and_nothing_written(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=2)
    for product_id in [
        r[0]
        for r in imports_db.conn.execute(
            "SELECT product_id FROM import_rows WHERE import_id = %s", [import_id]
        ).fetchall()
    ]:
        imports_db.conn.execute(
            "INSERT INTO listings (tenant_id, product_id, marketplace, category, status) "
            "SELECT tenant_id, id, 'amazon', category, 'validated' FROM products WHERE id = %s",
            [product_id],
        )
    before = keys(imports_db, tenant)
    response = await draft(api, imports_db, import_id)
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "INVALID_STATUS_TRANSITION"
    assert written(imports_db, tenant) == (0, 0) and keys(imports_db, tenant) == before


async def test_off_is_501_and_writes_nothing(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = imports_db.tenant("acme")
    switch(monkeypatch, "on")
    import_id = await imported(imports_db, api, n=1)
    for value, listed in (("off", ()), ("pilot", (imports_db.tenant("bharat"),))):
        switch(monkeypatch, value, *listed)
        response = await draft(api, imports_db, import_id)
        assert response.status_code == 501
        assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert written(imports_db, tenant) == (0, 0)
