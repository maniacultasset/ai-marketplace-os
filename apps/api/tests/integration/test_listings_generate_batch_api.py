"""v2-2 T17 (AC1, AC6; D4): `POST /api/v1/listings/generate/batch` as app_rw.

The T16 matrix without the import checks: one `generate` batch (no `import_id`) and one driver
job per call; any product id that is not the tenant's is 404 with nothing written; 200 ids on two
marketplaces is a 400-item batch; variants draft their style once; the route is not shadowed by
`/listings/{listing_id}`."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from . import factories as f
from .bulk_draft_support import (
    BATCH_URL,
    batch_row,
    draft_on,
    driver_row,
    imported,
    product_ids,
    switch,
    written,
)
from .conftest import LOCAL_HOSTS
from .family_support import family
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, bad_token

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]


async def post(
    api: httpx.AsyncClient,
    jw: JobWorld,
    ids: list[uuid.UUID],
    email: str = "operator@acme.test",
    key: str | None = None,
    markets: list[str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "product_ids": [str(i) for i in ids],
        "marketplaces": markets or ["amazon"],
    }
    return await api.post(BATCH_URL, headers=headers(jw, email, key), json=body)


# ---- the case matrix ----


@pytest.mark.endpoint("listings_generate_batch", case="success")
@pytest.mark.parametrize("role", ["owner", "operator"])
async def test_listings_generate_batch_success(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=3))
    response = await post(api, imports_db, ids, f"{role}@acme.test")
    assert response.status_code == 202, response.text
    body = response.json()
    batch = batch_row(imports_db, uuid.UUID(body["batch_id"]))
    assert (batch["kind"], batch["import_id"], batch["item_count"]) == ("generate", None, 3)
    job = driver_row(imports_db, uuid.UUID(body["job_id"]))
    assert (job["entity_type"], job["entity_id"]) == ("import_draft", batch["id"])
    assert job["payload_json"]["product_ids"] == [str(i) for i in ids]


@pytest.mark.endpoint("listings_generate_batch", case="validation")
@pytest.mark.parametrize("count", [0, 201])
async def test_listings_generate_batch_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, count: int
) -> None:
    response = await post(api, imports_db, [uuid.uuid4() for _ in range(count)])
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.endpoint("listings_generate_batch", case="missing_auth")
async def test_listings_generate_batch_missing_auth(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    body = {"product_ids": [str(uuid.uuid4())], "marketplaces": ["amazon"]}
    assert (await api.post(BATCH_URL, json=body)).status_code == 401


@pytest.mark.endpoint("listings_generate_batch", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listings_generate_batch", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listings_generate_batch", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_listings_generate_batch_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    hdrs = {**bad_token(imports_db, variant), "Idempotency-Key": str(uuid.uuid4())}
    body = {"product_ids": [str(uuid.uuid4())], "marketplaces": ["amazon"]}
    assert (await api.post(BATCH_URL, headers=hdrs, json=body)).status_code == 401


@pytest.mark.endpoint("listings_generate_batch", case="wrong_role")
@pytest.mark.parametrize("role", ["reviewer", "admin"])
async def test_listings_generate_batch_wrong_role(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, role: str
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=1))
    response = await post(api, imports_db, ids, f"{role}@acme.test")
    assert response.status_code == 403
    assert written(imports_db, imports_db.tenant("acme")) == (0, 0)


@pytest.mark.endpoint("listings_generate_batch", case="not_found")
async def test_listings_generate_batch_not_found(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=2))
    response = await post(api, imports_db, [*ids, uuid.uuid4()])
    assert response.status_code == 404
    assert written(imports_db, imports_db.tenant("acme")) == (0, 0)


@pytest.mark.endpoint("listings_generate_batch", case="wrong_tenant")
async def test_listings_generate_batch_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """One foreign id among three: 404, nothing written in either tenant."""
    ids = product_ids(imports_db, await imported(imports_db, api, n=2))
    foreign = f.product(imports_db.conn, imports_db.tenant("bharat"))
    response = await post(api, imports_db, [*ids, foreign])
    assert response.status_code == 404
    for slug in ("acme", "bharat"):
        assert written(imports_db, imports_db.tenant(slug)) == (0, 0)


@pytest.mark.endpoint("listings_generate_batch", case="conflict")
async def test_listings_generate_batch_conflict(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=1))
    key = str(uuid.uuid4())
    first = await post(api, imports_db, ids, key=key)
    again = await post(api, imports_db, ids, key=key)
    assert first.status_code == again.status_code == 202 and again.json() == first.json()
    other = await post(api, imports_db, ids, key=key, markets=["flipkart"])
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


# ---- the rest of T17 ----


async def test_200_ids_on_two_marketplaces_is_400_items(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    ids = [
        f.product(imports_db.conn, tenant, category="ethnic_wear_kurta_sets") for _ in range(200)
    ]
    response = await post(api, imports_db, ids, markets=["amazon", "flipkart"])
    assert response.status_code == 202, response.text
    assert response.json()["item_count"] == 400


async def test_variants_draft_their_style_once(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    tenant = imports_db.tenant("acme")
    # a complete family (one available matrix cell per child, the style's category), so the
    # 0004 variant guard and the deferred matrix check accept it
    _style, family_children = family(
        imports_db.conn, tenant, f"KURTA-{uuid.uuid4().hex[:6]}", sizes=("s", "m", "l"),
        colours=("maroon",), category="ethnic_wear_kurta_sets",
    )  # fmt: skip
    children = list(family_children.values())
    response = await post(api, imports_db, children)
    assert response.status_code == 202, response.text
    assert response.json()["item_count"] == 1


async def test_route_is_not_shadowed(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the switch off the route's own 501 names it, so no `/listings/{listing_id}` route
    took the request."""
    switch(monkeypatch, "off")
    response = await post(api, imports_db, [uuid.uuid4()])
    assert response.status_code == 501
    assert "listings_generate_batch" in response.json()["error"]["message"]


async def test_one_live_run_per_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=2))
    first = await post(api, imports_db, ids[:1])
    second = await post(api, imports_db, ids[1:])
    assert first.status_code == 202, first.text
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "RATE_LIMITED"
