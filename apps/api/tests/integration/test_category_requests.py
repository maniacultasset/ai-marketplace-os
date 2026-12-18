"""W3C-38 [DB] (v2-7 T25): `POST /api/v1/catalog/category-requests` as app_rw through the real
app: 201 with and without a product; a replay answers the stored 201 with one row; the same key
with another body 409; a new key for the same product replaces the words (still one row);
another tenant's or a deleted product 404; the 101st request of the day without a product 429;
501 while CATEGORY_REQUESTS_ENABLED is off (nothing stored); 401, 403 for a reviewer; 422 for a
bad body; two requests for one product in parallel leave one row; five requests without a
product sent in parallel at 99 leave exactly 100 (one 201, four 429 with Retry-After the
seconds to the next UTC midnight)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .images_support import headers, images_db
from .jobs_support import JobWorld, bad_token, count

__all__ = ["images_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
URL = "/api/v1/catalog/category-requests"
OP = "catalog_category_requests_create"


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("CATEGORY_REQUESTS_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _post(
    api: httpx.AsyncClient,
    jw: JobWorld,
    body: dict[str, Any],
    *,
    email: str = "operator@acme.test",
    key: str | None = None,
) -> httpx.Response:
    return await api.post(URL, json=body, headers=headers(jw, email, key))


def _rows(jw: JobWorld) -> int:
    return count(jw.conn, "SELECT count(*) FROM category_requests")


def _product(jw: JobWorld, slug: str = "acme") -> uuid.UUID:
    return f.product(jw.conn, jw.tenant(slug))


@pytest.mark.endpoint("catalog_category_requests_create", case="success")
async def test_201_with_and_without_a_product(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    product = _product(images_db)
    one = await _post(api, images_db, {"words": "  Nehru jackets ", "product_id": str(product)})
    assert one.status_code == 201, one.text
    assert one.json()["words"] == "Nehru jackets"
    assert one.json()["product_id"] == str(product)
    two = await _post(api, images_db, {"words": "Ghagra"})
    assert two.status_code == 201 and two.json()["product_id"] is None
    assert _rows(images_db) == 2
    key = images_db.conn.execute(
        "SELECT words_key FROM category_requests WHERE id = %s", [one.json()["id"]]
    ).fetchone()
    assert key == ("nehru jackets",)


async def test_replay_and_replace(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    product = _product(images_db)
    key = str(uuid.uuid4())
    body = {"words": "Nehru jackets", "product_id": str(product)}
    first = await _post(api, images_db, body, key=key)
    again = await _post(api, images_db, body, key=key)
    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()
    replaced = await _post(api, images_db, {"words": "Bandhgala", "product_id": str(product)})
    assert replaced.status_code == 201
    assert replaced.json()["id"] == first.json()["id"]
    assert replaced.json()["words"] == "Bandhgala"
    assert _rows(images_db) == 1


async def test_sharp_s_is_never_a_500(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await _post(api, images_db, {"words": "ß" * 120})
    assert response.status_code == 201, response.text


@pytest.mark.endpoint("catalog_category_requests_create", case="conflict")
async def test_key_reused_with_another_body_409(
    images_db: JobWorld, api: httpx.AsyncClient
) -> None:
    key = str(uuid.uuid4())
    assert (await _post(api, images_db, {"words": "Ghagra"}, key=key)).status_code == 201
    reused = await _post(api, images_db, {"words": "Lehenga"}, key=key)
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.endpoint("catalog_category_requests_create", case="not_found")
async def test_missing_product_404(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await _post(api, images_db, {"words": "Ghagra", "product_id": str(uuid.uuid4())})
    assert response.status_code == 404
    assert _rows(images_db) == 0


async def test_deleted_product_404(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    product = _product(images_db)
    with images_db.conn.transaction():
        images_db.conn.execute("SET LOCAL session_replication_role = replica")
        images_db.conn.execute("UPDATE products SET deleted_at = now() WHERE id = %s", [product])
    response = await _post(api, images_db, {"words": "Ghagra", "product_id": str(product)})
    assert response.status_code == 404


@pytest.mark.endpoint("catalog_category_requests_create", case="wrong_tenant")
async def test_another_tenants_product_404(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    theirs = _product(images_db, "bharat")
    response = await _post(api, images_db, {"words": "Ghagra", "product_id": str(theirs)})
    assert response.status_code == 404
    assert _rows(images_db) == 0


def _seed_without_a_product(jw: JobWorld, tenant: Any, member: Any, n: int) -> None:
    jw.conn.execute(
        "INSERT INTO category_requests (tenant_id, words, words_key, created_by) "
        "SELECT %s, 'w' || g, 'w' || g, %s FROM generate_series(1, %s) g",
        [tenant, member, n],
    )


async def test_101st_without_a_product_429(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    tenant = images_db.tenant("acme")
    found = images_db.conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_id = %s LIMIT 1", [tenant]
    ).fetchone()
    assert found is not None
    member = found[0]
    _seed_without_a_product(images_db, tenant, member, 100)
    response = await _post(api, images_db, {"words": "Ghagra"})
    assert response.status_code == 429
    # the cap ends at the next UTC midnight (review finding 2), never the 30 s default
    assert 1 <= int(response.headers["Retry-After"]) <= 86_400
    # with a product the cap is not counted
    product = _product(images_db)
    ok = await _post(api, images_db, {"words": "Ghagra", "product_id": str(product)})
    assert ok.status_code == 201


async def test_off_501_stores_nothing(
    images_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("CATEGORY_REQUESTS_ENABLED", "off")
    get_settings.cache_clear()
    response = await _post(api, images_db, {"words": "Ghagra"})
    assert response.status_code == 501
    assert _rows(images_db) == 0
    assert count(images_db.conn, "SELECT count(*) FROM idempotency_keys") == 0


@pytest.mark.endpoint("catalog_category_requests_create", case="validation")
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"words": ""},
        {"words": "   "},
        {"words": "x" * 121},
        {"words": "a\nb"},
        {"words": "a\tb"},
        {"words": "Ghagra", "extra": 1},
        {"words": "Ghagra", "product_id": "not-a-uuid"},
    ],
)
async def test_bad_body_422(
    images_db: JobWorld, api: httpx.AsyncClient, body: dict[str, Any]
) -> None:
    assert (await _post(api, images_db, body)).status_code == 422
    assert _rows(images_db) == 0


@pytest.mark.endpoint("catalog_category_requests_create", case="wrong_role")
async def test_reviewer_403(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await _post(api, images_db, {"words": "Ghagra"}, email="reviewer@acme.test")
    assert response.status_code == 403
    assert (
        await _post(api, images_db, {"words": "Ghagra"}, email="owner@acme.test")
    ).status_code == 201


@pytest.mark.endpoint("catalog_category_requests_create", case="missing_auth")
async def test_missing_auth(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await api.post(URL, json={"words": "Ghagra"})
    assert response.status_code == 401


@pytest.mark.endpoint("catalog_category_requests_create", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "catalog_category_requests_create", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("catalog_category_requests_create", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(images_db: JobWorld, api: httpx.AsyncClient, variant: str) -> None:
    hdrs = {**bad_token(images_db, variant), "Idempotency-Key": str(uuid.uuid4())}
    assert (await api.post(URL, json={"words": "Ghagra"}, headers=hdrs)).status_code == 401


async def test_two_requests_for_one_product_in_parallel_leave_one_row(
    images_db: JobWorld, api: httpx.AsyncClient
) -> None:
    product = _product(images_db)
    a, b = await asyncio.gather(
        _post(api, images_db, {"words": "Ghagra", "product_id": str(product)}),
        _post(api, images_db, {"words": "Lehenga", "product_id": str(product)}),
    )
    assert {a.status_code, b.status_code} == {201}
    assert _rows(images_db) == 1


async def test_parallel_requests_at_99_leave_exactly_100(
    images_db: JobWorld, api: httpx.AsyncClient
) -> None:
    """Review finding 1: the tenant's daily lock serialises the count and the insert, so five
    requests without a product sent together at 99 cannot all read 99 and all insert."""
    tenant = images_db.tenant("acme")
    found = images_db.conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_id = %s LIMIT 1", [tenant]
    ).fetchone()
    assert found is not None
    _seed_without_a_product(images_db, tenant, found[0], 99)
    answers = await asyncio.gather(
        *(_post(api, images_db, {"words": f"Ghagra {n}"}) for n in range(5))
    )
    assert sorted(a.status_code for a in answers) == [201, 429, 429, 429, 429]
    for refused in (a for a in answers if a.status_code == 429):
        assert 1 <= int(refused.headers["Retry-After"]) <= 86_400
    without = count(
        images_db.conn,
        "SELECT count(*) FROM category_requests WHERE product_id IS NULL",
    )
    assert without == 100
