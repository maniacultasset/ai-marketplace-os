"""Week 1 v1.1 item 5 (DOC:302-305, M3-05): the partial-failure report of a bulk draft run, as
app_rw over HTTP.

- `GET /api/v1/batches/{batch_id}` carries the run's rows by state, its outcome (`partial` with a
  failed row) and its AI cost; an older batch with no rows reads `items: null`.
- `GET /batches/{batch_id}/failed-items`: each failed row with its SKU, reason, next step, tries
  and cost, in row order, paged by cursor.
- `GET /batches/{batch_id}/failed-items.csv`: the same rows as a CSV download, formula-safe.
- `POST /batches/{batch_id}/retry-failed`: every failed row back to `queued` and a new per-row
  driver job (the drafted row is untouched); a replay returns the same body; nothing to retry,
  or an older batch, is 409; one live run per tenant is 429.

Another tenant's batch answers exactly as a missing one (404); the switch off is 501."""

from __future__ import annotations

import csv
import io
import uuid
from typing import Any

import httpx
import pytest

from . import factories as f
from .auth_support import PREFIX
from .bulk_draft_support import draft_on, forced, switch
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, bad_token, count, insert_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]
T = "2026-12-08T10:00:00Z"


def base(batch_id: uuid.UUID | str) -> str:
    return f"{PREFIX}/batches/{batch_id}"


def read_headers(jw: JobWorld, email: str = "operator@acme.test") -> dict[str, str]:
    out = headers(jw, email)
    out.pop("Idempotency-Key", None)
    return out


def drivers(jw: JobWorld, batch_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT id, status, payload_json, created_by FROM job_runs "
        "WHERE entity_type = 'import_draft' AND entity_id = %s ORDER BY queued_at, id",
        [batch_id],
    ).fetchall()


def states(jw: JobWorld, batch_id: uuid.UUID) -> list[str]:
    return [
        r[0]
        for r in jw.conn.execute(
            "SELECT state FROM batch_items WHERE batch_id = %s ORDER BY position", [batch_id]
        ).fetchall()
    ]


def run_with_rows(
    jw: JobWorld,
    slug: str = "acme",
    *,
    failed: int = 2,
    drafted: int = 1,
    driver_status: str = "succeeded",
    marker: bool = True,
) -> uuid.UUID:
    """A `generate` batch with its driver and rows: `drafted` drafted rows, then `failed` failed
    ones (the first permanent, the others temporary past their retries)."""
    tenant = jw.tenant(slug)
    batch_id = f.batch(
        jw.conn,
        tenant,
        kind="generate",
        item_count=max(1, failed + drafted),
        created_by_user_id=jw.world.user(f"operator@{slug}.test"),
    )
    payload: dict[str, Any] = {"op": "import_draft", "batch_id": str(batch_id)}
    payload["marketplaces"] = ["amazon"]
    payload["product_ids"] = []
    if marker:
        payload["rows"] = 1
    finished = {"finished_at": T} if driver_status not in ("queued", "running") else {}
    started = {"started_at": T, "attempt": 1} if driver_status != "queued" else {}
    lease = {"lease_expires_at": "2099-01-01T00:00:00Z"} if driver_status == "running" else {}
    insert_job(
        jw.conn, tenant, entity_type="import_draft", entity_id=batch_id, payload_json=payload,
        status=driver_status, created_by=jw.world.user(f"operator@{slug}.test"),
        **finished, **started, **lease,
    )  # fmt: skip
    position = 0
    for _ in range(drafted):
        product = f.product(jw.conn, tenant)
        f.batch_item(
            jw.conn, tenant, batch_id, product, position=position, state="drafted",
            attempts=1, cost_usd="0.005000", finished_at=T,
        )  # fmt: skip
        position += 1
    for n in range(failed):
        sku: dict[str, Any] = {"sku": f"=CMD-{slug}-{n}"} if n == 0 else {}
        product = f.product(jw.conn, tenant, **sku)
        code, retryable, tries = (
            ("GENERATION_FAILED", False, 1) if n == 0 else ("MODEL_UNAVAILABLE", True, 4)
        )
        f.batch_item(
            jw.conn, tenant, batch_id, product, position=position, state="failed",
            error_code=code, retryable=retryable, message="Drafting failed.", attempts=tries,
            cost_usd="0.004100", finished_at=T,
        )  # fmt: skip
        position += 1
    return batch_id


# ---- batches_get: the per-row summary ----


async def test_batches_get_reads_the_rows_outcome_and_cost(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db, failed=2, drafted=1)
    response = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert items["counts"] == {"queued": 0, "drafting": 0, "drafted": 1, "failed": 2, "skipped": 0}
    assert (items["outcome"], items["needs_attention"]) == ("partial", 2)
    assert items["cost_usd"] == "0.013200" and items["cost_usd_per_drafted"] == "0.013200"
    assert items["failed_items_url"] == f"/api/v1/batches/{batch_id}/failed-items"


async def test_batches_get_counts_the_drafted_rows_blocked_now(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """A generation that ends `blocked` still drafted its row. The count reads the listing as it
    is now, leaves out an archived one, and a failed row with a blocked listing is not drafted."""
    conn, tenant = imports_db.conn, imports_db.tenant("acme")
    batch_id = run_with_rows(imports_db, failed=0, drafted=1)
    blocked = {"status": "blocked", "status_reason": "validation_errors"}
    made: list[uuid.UUID] = []
    cases: list[tuple[str, dict[str, Any]]] = [
        ("drafted", blocked), ("drafted", blocked), ("drafted", {"status": "needs_review"}),
        ("drafted", {**blocked, "archived_at": T}), ("failed", blocked),
    ]  # fmt: skip
    for position, (state, columns) in enumerate(cases, start=1):
        product = f.product(conn, tenant)
        made.append(f.listing(conn, tenant, product, **columns))
        error = {"error_code": "GENERATION_FAILED", "retryable": False} if state == "failed" else {}
        f.batch_item(
            conn, tenant, batch_id, product, position=position, state=state, attempts=1,
            listing_id=made[-1], finished_at=T, **error,
        )  # fmt: skip
    response = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert (items["drafted_blocked"], items["counts"]["drafted"]) == (2, 5)
    assert items["needs_attention"] == 1  # the failed row only
    forced(imports_db, "UPDATE listings SET status = 'needs_review', status_reason = NULL"
           " WHERE id = %s", [made[0]])  # fmt: skip
    again = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert again.json()["items"]["drafted_blocked"] == 1


def generate_job(jw: JobWorld, batch_id: uuid.UUID, listing: uuid.UUID, *, ended: bool) -> Any:
    tenant = jw.tenant("acme")
    job = insert_job(
        jw.conn, tenant, kind="listing_generate", entity_type="listing", entity_id=listing,
        listing_id=listing, batch_id=batch_id,
    )  # fmt: skip
    if ended:
        jw.conn.execute(
            "UPDATE job_runs SET status = 'running', attempt = 1, started_at = now(), "
            "lease_expires_at = now() + interval '5 minutes' WHERE id = %s",
            [job],
        )
        jw.conn.execute(
            "UPDATE job_runs SET status = 'succeeded', lease_expires_at = NULL, "
            "finished_at = now() WHERE id = %s",
            [job],
        )
    return job


async def test_batches_get_settles_rows_whose_jobs_ended_without_their_hook(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """DATABASE.md Appendix C "Rollback": rows left `drafting` after their generations ended (a
    failed hook, an older image) are settled from job_runs before the batch is reported."""
    tenant = imports_db.tenant("acme")
    batch_id = run_with_rows(imports_db, failed=1, drafted=0)
    product = f.product(imports_db.conn, tenant)
    listing = f.listing(imports_db.conn, tenant, product)
    job = generate_job(imports_db, batch_id, listing, ended=True)
    f.batch_item(
        imports_db.conn, tenant, batch_id, product, position=1, state="drafting", attempts=1,
        job_run_id=job, listing_id=listing,
    )  # fmt: skip
    # a row whose job was pruned: nothing tells how it ended, so it fails closed
    f.batch_item(
        imports_db.conn, tenant, batch_id, f.product(imports_db.conn, tenant), position=2,
        state="drafting", attempts=1, job_run_id=uuid.uuid4(),
    )  # fmt: skip
    response = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert items["counts"] == {"queued": 0, "drafting": 0, "drafted": 1, "failed": 2, "skipped": 0}
    assert items["outcome"] == "partial"


async def test_batches_get_leaves_rows_alone_while_a_generation_is_live(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    batch_id = run_with_rows(imports_db, failed=0, drafted=1)
    product = f.product(imports_db.conn, tenant)
    listing = f.listing(imports_db.conn, tenant, product)
    generate_job(imports_db, batch_id, listing, ended=False)  # still queued
    f.batch_item(
        imports_db.conn, tenant, batch_id, f.product(imports_db.conn, tenant), position=1,
        state="drafting", attempts=1, job_run_id=uuid.uuid4(),
    )  # fmt: skip
    response = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert (items["counts"]["drafting"], items["outcome"]) == (1, "running")


async def test_an_older_batch_reads_no_rows(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db, failed=0, drafted=0, marker=False)
    response = await api.get(base(batch_id), headers=read_headers(imports_db))
    assert response.status_code == 200, response.text
    assert response.json()["items"] is None


# ---- batches_failed_items: the case matrix ----


@pytest.mark.endpoint("batches_failed_items", case="success")
@pytest.mark.parametrize("role", ["owner", "operator", "reviewer", "admin"])
async def test_batches_failed_items_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    batch_id = run_with_rows(imports_db, failed=2, drafted=1)
    response = await api.get(
        f"{base(batch_id)}/failed-items", headers=read_headers(imports_db, f"{role}@acme.test")
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [r["position"] for r in body["data"]] == [1, 2]
    first, second = body["data"]
    assert (first["error_code"], first["retryable"], first["attempts"]) == (
        "GENERATION_FAILED", False, 1,
    )  # fmt: skip
    assert first["next_step"].startswith("Check the product's facts")
    assert first["reason"] == "Drafting failed." and first["sku"] == "=CMD-acme-0"
    assert (second["retryable"], second["attempts"]) == (True, 4)
    assert body["page"]["has_more"] is False


async def test_failed_items_pages_in_row_order(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db, failed=3, drafted=0)
    url = f"{base(batch_id)}/failed-items"
    first = (await api.get(url, params={"limit": 2}, headers=read_headers(imports_db))).json()
    assert [r["position"] for r in first["data"]] == [0, 1] and first["page"]["has_more"]
    cursor = first["page"]["next_cursor"]
    rest = await api.get(url, params={"cursor": cursor}, headers=read_headers(imports_db))
    assert [r["position"] for r in rest.json()["data"]] == [2]


@pytest.mark.endpoint("batches_failed_items", case="validation")
async def test_batches_failed_items_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    bad = await api.get(f"{base('not-a-uuid')}/failed-items", headers=read_headers(imports_db))
    assert bad.status_code == 422
    batch_id = run_with_rows(imports_db)
    limit = await api.get(
        f"{base(batch_id)}/failed-items", params={"limit": 0}, headers=read_headers(imports_db)
    )
    assert limit.status_code == 422


@pytest.mark.endpoint("batches_failed_items", case="missing_auth")
async def test_batches_failed_items_missing_auth(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    assert (await api.get(f"{base(uuid.uuid4())}/failed-items")).status_code == 401


@pytest.mark.endpoint("batches_failed_items", case="invalid_token", variant="expired")
@pytest.mark.endpoint("batches_failed_items", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("batches_failed_items", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_batches_failed_items_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    url = f"{base(uuid.uuid4())}/failed-items"
    assert (await api.get(url, headers=bad_token(imports_db, variant))).status_code == 401


@pytest.mark.endpoint("batches_failed_items", case="not_found")
async def test_batches_failed_items_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await api.get(f"{base(uuid.uuid4())}/failed-items", headers=read_headers(imports_db))
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("batches_failed_items", case="wrong_tenant")
async def test_batches_failed_items_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db)
    hdrs = read_headers(imports_db, "operator@bharat.test")
    foreign = await api.get(f"{base(batch_id)}/failed-items", headers=hdrs)
    missing = await api.get(f"{base(uuid.uuid4())}/failed-items", headers=hdrs)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


# ---- batches_failed_items_csv: the case matrix ----


@pytest.mark.endpoint("batches_failed_items_csv", case="success")
@pytest.mark.parametrize("role", ["owner", "reviewer"])
async def test_batches_failed_items_csv_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    batch_id = run_with_rows(imports_db, failed=2, drafted=1)
    response = await api.get(
        f"{base(batch_id)}/failed-items.csv",
        headers=read_headers(imports_db, f"{role}@acme.test"),
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][:5] == ["position", "sku", "product_id", "marketplace", "error_code"]
    assert [r[0] for r in rows[1:]] == ["1", "2"]
    assert rows[1][1] == "'=CMD-acme-0"  # a formula-looking SKU is never run by a spreadsheet
    assert rows[1][rows[0].index("retryable")] == "false"


@pytest.mark.endpoint("batches_failed_items_csv", case="validation")
async def test_batches_failed_items_csv_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await api.get(
        f"{base('not-a-uuid')}/failed-items.csv", headers=read_headers(imports_db)
    )
    assert response.status_code == 422


@pytest.mark.endpoint("batches_failed_items_csv", case="missing_auth")
async def test_batches_failed_items_csv_missing_auth(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    assert (await api.get(f"{base(uuid.uuid4())}/failed-items.csv")).status_code == 401


@pytest.mark.endpoint("batches_failed_items_csv", case="invalid_token", variant="expired")
@pytest.mark.endpoint("batches_failed_items_csv", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("batches_failed_items_csv", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_batches_failed_items_csv_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    url = f"{base(uuid.uuid4())}/failed-items.csv"
    assert (await api.get(url, headers=bad_token(imports_db, variant))).status_code == 401


@pytest.mark.endpoint("batches_failed_items_csv", case="not_found")
async def test_batches_failed_items_csv_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await api.get(
        f"{base(uuid.uuid4())}/failed-items.csv", headers=read_headers(imports_db)
    )
    assert response.status_code == 404


@pytest.mark.endpoint("batches_failed_items_csv", case="wrong_tenant")
async def test_batches_failed_items_csv_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db)
    hdrs = read_headers(imports_db, "operator@bharat.test")
    foreign = await api.get(f"{base(batch_id)}/failed-items.csv", headers=hdrs)
    missing = await api.get(f"{base(uuid.uuid4())}/failed-items.csv", headers=hdrs)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


# ---- batches_retry_failed: the case matrix ----


async def retry(
    api: httpx.AsyncClient,
    jw: JobWorld,
    batch_id: uuid.UUID | str,
    email: str = "operator@acme.test",
    key: str | None = None,
) -> httpx.Response:
    return await api.post(f"{base(batch_id)}/retry-failed", headers=headers(jw, email, key))


@pytest.mark.endpoint("batches_retry_failed", case="success")
@pytest.mark.parametrize("role", ["owner", "operator"])
async def test_batches_retry_failed_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    batch_id = run_with_rows(imports_db, failed=2, drafted=1)
    response = await retry(api, imports_db, batch_id, f"{role}@acme.test")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["batch_id"] == str(batch_id) and body["item_count"] == 2
    assert states(imports_db, batch_id) == ["drafted", "queued", "queued"]
    last = drivers(imports_db, batch_id)[-1]
    assert str(last[0]) == body["job_id"] and last[1] == "queued"
    assert last[2]["rows"] == 1 and last[2]["marketplaces"] == ["amazon"]
    assert last[3] == imports_db.world.user(f"{role}@acme.test")


@pytest.mark.endpoint("batches_retry_failed", case="validation")
async def test_batches_retry_failed_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await retry(api, imports_db, "not-a-uuid")
    assert response.status_code in (400, 422)


@pytest.mark.endpoint("batches_retry_failed", case="missing_auth")
async def test_batches_retry_failed_missing_auth(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    response = await api.post(
        f"{base(uuid.uuid4())}/retry-failed", headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    assert response.status_code == 401


@pytest.mark.endpoint("batches_retry_failed", case="invalid_token", variant="expired")
@pytest.mark.endpoint("batches_retry_failed", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("batches_retry_failed", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_batches_retry_failed_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    hdrs = {**bad_token(imports_db, variant), "Idempotency-Key": str(uuid.uuid4())}
    response = await api.post(f"{base(uuid.uuid4())}/retry-failed", headers=hdrs)
    assert response.status_code == 401


@pytest.mark.endpoint("batches_retry_failed", case="wrong_role")
@pytest.mark.parametrize("role", ["reviewer", "admin"])
async def test_batches_retry_failed_wrong_role(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    batch_id = run_with_rows(imports_db)
    response = await retry(api, imports_db, batch_id, f"{role}@acme.test")
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"
    assert states(imports_db, batch_id) == ["drafted", "failed", "failed"]


@pytest.mark.endpoint("batches_retry_failed", case="not_found")
async def test_batches_retry_failed_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    response = await retry(api, imports_db, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("batches_retry_failed", case="wrong_tenant")
async def test_batches_retry_failed_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db)
    foreign = await retry(api, imports_db, batch_id, "operator@bharat.test")
    missing = await retry(api, imports_db, uuid.uuid4(), "operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert states(imports_db, batch_id) == ["drafted", "failed", "failed"]
    assert len(drivers(imports_db, batch_id)) == 1


@pytest.mark.endpoint("batches_retry_failed", case="conflict")
async def test_batches_retry_failed_conflict(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """A replay returns the same body and starts no second driver; with nothing left to retry
    (a new key) the answer is 409 and nothing is written."""
    # the 409 case first: once a retry starts a live driver, the tenant's next bulk request is
    # a 429 (one live run per brand), whatever the batch
    done = run_with_rows(imports_db, failed=0, drafted=2)
    nothing = await retry(api, imports_db, done)
    assert nothing.status_code == 409
    assert nothing.json()["error"]["type"] == "INVALID_STATUS_TRANSITION"
    assert len(drivers(imports_db, done)) == 1
    batch_id = run_with_rows(imports_db)
    key = str(uuid.uuid4())
    first = await retry(api, imports_db, batch_id, key=key)
    again = await retry(api, imports_db, batch_id, key=key)
    assert first.status_code == again.status_code == 202
    assert again.json() == first.json()
    assert len(drivers(imports_db, batch_id)) == 2


# ---- the rest ----


async def test_retry_on_an_older_batch_is_409(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db, failed=0, drafted=0, marker=False)
    response = await retry(api, imports_db, batch_id)
    assert response.status_code == 409


async def test_retry_while_a_run_is_live_is_429(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    batch_id = run_with_rows(imports_db, driver_status="running")
    response = await retry(api, imports_db, batch_id)
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "RATE_LIMITED"
    assert states(imports_db, batch_id) == ["drafted", "failed", "failed"]


async def test_retry_refused_by_the_budget_writes_nothing(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    batch_id = run_with_rows(imports_db)
    imports_db.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0 WHERE id = %s", [tenant])
    response = await retry(api, imports_db, batch_id)
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "BUDGET_EXCEEDED"
    assert states(imports_db, batch_id) == ["drafted", "failed", "failed"]
    assert count(
        imports_db.conn, "SELECT count(*) FROM idempotency_keys WHERE tenant_id = %s", [tenant]
    ) == 0  # fmt: skip


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("GET", "/failed-items"), ("GET", "/failed-items.csv"), ("POST", "/retry-failed")],
)
async def test_off_is_501(
    imports_db: JobWorld,
    api: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    suffix: str,
) -> None:
    batch_id = run_with_rows(imports_db)
    switch(monkeypatch, "off")
    response = await api.request(method, f"{base(batch_id)}{suffix}", headers=headers(imports_db))
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert states(imports_db, batch_id) == ["drafted", "failed", "failed"]
