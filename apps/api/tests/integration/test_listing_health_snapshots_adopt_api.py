"""v2-5 W2-B T12/T13/T42 (AC4, AC5, AC17; CD10, B3, B14) [DB]: Bring into Kuinn over HTTP, as
app_rw, with its case matrix.

`POST /listing-health/snapshots/{snapshot_id}/adopt` answers 501 unless
`LISTING_HEALTH_ADOPT_ENABLED` and `LISTING_HEALTH_ENABLED` are both on for the caller's tenant.
On: a standalone read becomes a Kuinn product, a `published` / `processing` listing whose root
version has origin `import` (unapproved, the adopter its maker), one standalone `processing`
item, one status sync job (reason `refresh`) and one `listing.adopted` audit row (201); the same
SKU on the same account again is 200 with the same ids and nothing new; each refusal writes
nothing. Nothing is sent to the marketplace."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.listing_health.seller_truth import load_seller_truth

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer
from .test_listing_health_catalog_imports_create_api import account

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

OPERATOR = "operator@acme.test"
CONTENT: dict[str, object] = {
    "title": "Navy Cotton T-shirt for Men",
    "bullets": ["100% cotton", "Regular fit"],
    "description": "A navy cotton t-shirt.",
    "backend_terms": "tshirt cotton navy",
}
TABLES = (
    "products",
    "listings",
    "listing_versions",
    "listing_items",
    "job_runs",
    "audit_log",
    "idempotency_keys",
)


def url(snapshot_id: uuid.UUID | str) -> str:
    return f"/api/v1/listing-health/snapshots/{snapshot_id}/adopt"


@pytest.fixture
def adopt_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ADOPT_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def snapshot(world: GenWorld, slug: str = "acme", **columns: Any) -> uuid.UUID:
    """An imported standalone T-shirt read (product type SHIRT maps one category, `tshirts`)."""
    values: dict[str, Any] = {
        "product_type": "SHIRT",
        "origin": "catalog_import",
        "asin": "B0ADOPT001",
        "content": CONTENT,
        "attributes": {},
        **columns,
    }
    return f.listing_snapshot(world.conn, world.tenant(slug), account(world, slug), **values)


def counts(world: GenWorld, slug: str = "acme") -> tuple[int, ...]:
    tenant = world.tenant(slug)
    return tuple(
        int(world.scalar(f"SELECT count(*) FROM {t} WHERE tenant_id = %s", [tenant]))  # noqa: S608
        for t in TABLES
    )


async def post(
    api: httpx.AsyncClient,
    world: GenWorld,
    snapshot_id: uuid.UUID | str,
    *,
    email: str = OPERATOR,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await api.post(url(snapshot_id), headers=headers or world.headers(email, key))


async def _name_sent(world: GenWorld, product_id: str) -> str | None:
    """The product's name as the next health scan sends it."""
    async with tenant_uow(world.tenant("acme")) as uow:
        return (await load_seller_truth(uow, uuid.UUID(product_id))).product_name


# ---- the case matrix ----


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="success")
async def test_success_writes_the_adopted_shape(
    api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None
) -> None:
    sid = snapshot(gen_world)
    sku, fetched, account_id = gen_world.conn.execute(
        "SELECT seller_sku, fetched_at, marketplace_account_id FROM listing_snapshots"
        " WHERE id = %s",
        [sid],
    ).fetchone() or (None, None, None)
    response = await post(api, gen_world, sid)
    assert response.status_code == 201, response.text
    out = response.json()
    assert out["created"] is True
    listing_id, version_id = out["listing_id"], out["listing_version_id"]
    listing = gen_world.listing(uuid.UUID(listing_id))
    assert (listing["status"], listing["marketplace_state"]) == ("published", "processing")
    assert listing["current_version_id"] == listing["published_version_id"] == uuid.UUID(version_id)
    assert listing["approved_version_id"] is None and listing["live_version_id"] is None
    assert listing["first_published_at"] == listing["last_published_at"] == fetched
    assert listing["marketplace_sku"] == sku and listing["external_id"] == "B0ADOPT001"
    assert listing["marketplace_account_id"] == account_id
    assert str(listing["product_id"]) == out["product_id"] and listing["category"] == "tshirts"
    origin, parent, maker, approved, content = (
        gen_world.conn.execute(
            "SELECT origin, parent_version_id, generated_by_user_id, approved_by_user_id,"
            " content_json FROM listing_versions WHERE id = %s",
            [version_id],
        ).fetchone()
        or (None,) * 5
    )
    assert origin == "import" and parent is None and approved is None
    assert maker == gen_world.user(OPERATOR)
    assert content["content"]["title"] == CONTENT["title"] and content["images"] == []
    assert content["keywords"]["search_terms"] == ["tshirt", "cotton", "navy"]
    role, item_sku, state = gen_world.conn.execute(
        "SELECT item_role, seller_sku, marketplace_state FROM listing_items WHERE listing_id = %s",
        [listing_id],
    ).fetchone() or (None, None, None)
    assert (role, item_sku, state) == ("standalone", sku, "processing")
    product_sku, product_category = gen_world.conn.execute(
        "SELECT sku, category FROM products WHERE id = %s", [out["product_id"]]
    ).fetchone() or (None, None)
    assert (product_sku, product_category) == (sku, "tshirts")
    payload = gen_world.scalar(
        "SELECT payload_json FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'",
        [listing_id],
    )
    assert payload["reason"] == "refresh"
    assert gen_world.count("audit_log", "action = 'listing.adopted' AND entity_id = %s",
                           [listing_id]) == 1  # fmt: skip
    # the patch-only rule now holds for this listing (W2-A)
    root = gen_world.count(
        "listing_versions",
        "listing_id = %s AND origin = 'import' AND parent_version_id IS NULL",
        [listing_id],
    )
    assert root == 1
    # the marketplace's title is not the seller's own name for the product, until they change it
    assert await _name_sent(gen_world, out["product_id"]) is None
    gen_world.conn.execute(
        "UPDATE products SET title = 'Our Own Tee' WHERE id = %s", [out["product_id"]]
    )
    assert await _name_sent(gen_world, out["product_id"]) == "Our Own Tee"


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="validation")
async def test_validation(api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None) -> None:
    response = await post(api, gen_world, "not-a-uuid")
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    "columns",
    [
        {"attributes": {"parentage_level": [{"value": "parent"}]}},
        {"attributes": {"child_parent_sku_relationship": [{"parent_sku": "P-1"}]}},
        {"content": {"title": "No bullets", "description": "d"}},
        {"content": {**CONTENT, "title": "x" * 501}},
        {"seller_sku": "SKU WITH SPACE"},
    ],
    ids=["parent", "child", "no_bullets", "title_over_cap", "bad_sku"],
)
async def test_refusals_422_write_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None, columns: dict[str, Any]
) -> None:
    sid = snapshot(gen_world, **columns)
    before = counts(gen_world)
    response = await post(api, gen_world, sid)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    assert counts(gen_world) == before


@pytest.mark.parametrize("product_type", ["PANTS", None, "NOT_A_TYPE"])
async def test_no_single_category_is_422_category_not_mapped(
    api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None, product_type: str | None
) -> None:
    sid = snapshot(gen_world, product_type=product_type)
    before = counts(gen_world)
    response = await post(api, gen_world, sid)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "CATEGORY_NOT_MAPPED"
    assert counts(gen_world) == before


async def test_a_revoked_account_is_422(
    api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None
) -> None:
    sid = snapshot(gen_world)
    gen_world.conn.execute(
        # a revoke crypto-shreds the token (`ck_ma_revoked_shredded`)
        "UPDATE marketplace_accounts SET status = 'revoked', token_enc = NULL,"
        " kms_key_version = NULL WHERE id ="
        " (SELECT marketplace_account_id FROM listing_snapshots WHERE id = %s)",
        [sid],
    )
    before = counts(gen_world)
    response = await post(api, gen_world, sid)
    assert response.status_code == 422, response.text
    assert counts(gen_world) == before


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(url(uuid.uuid4()), headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "listing_health_snapshots_adopt", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("listing_health_snapshots_adopt", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    headers = {**bad_bearer(gen_world, variant), "Idempotency-Key": str(uuid.uuid4())}
    response = await post(api, gen_world, uuid.uuid4(), headers=headers)
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="wrong_role")
async def test_wrong_role(api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None) -> None:
    sid = snapshot(gen_world)
    before = counts(gen_world)
    response = await post(api, gen_world, sid, email="reviewer@acme.test")
    assert response.status_code == 403
    assert counts(gen_world) == before


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="not_found")
async def test_not_found(api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None) -> None:
    response = await post(api, gen_world, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="wrong_tenant")
async def test_wrong_tenant(api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None) -> None:
    sid = snapshot(gen_world, "acme")
    before = counts(gen_world, "acme"), counts(gen_world, "bharat")
    foreign = await post(api, gen_world, sid, email="operator@bharat.test")
    missing = await post(api, gen_world, uuid.uuid4(), email="operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    after = counts(gen_world, "acme"), counts(gen_world, "bharat")
    # bharat's two refused requests keep no idempotency key either (the transaction rolled back)
    assert after == before


@pytest.mark.endpoint("listing_health_snapshots_adopt", case="conflict")
async def test_conflicts(api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None) -> None:
    sid = snapshot(gen_world)
    key = str(uuid.uuid4())
    first = await post(api, gen_world, sid, key=key)
    assert first.status_code == 201, first.text
    # the same key and path answers the stored 201
    again = await post(api, gen_world, sid, key=key)
    assert again.status_code == 201 and again.json() == first.json()
    # the same key on another path is refused
    other = await post(api, gen_world, snapshot(gen_world), key=key)
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    # a new key: the SKU is already in Kuinn on the account -> 200, the same ids, nothing new
    before = counts(gen_world)
    replay = await post(api, gen_world, sid)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**first.json(), "created": False}
    assert counts(gen_world)[:-1] == before[:-1]  # only the new key's row
    # a newer, different read of another SKU's older row: stale
    stale_sku = f"SKU-STALE-{uuid.uuid4().hex[:8]}"
    old = snapshot(gen_world, seller_sku=stale_sku, fetched_at="2026-12-01T10:00:00+05:30")
    snapshot(
        gen_world,
        seller_sku=stale_sku,
        content={**CONTENT, "title": "A newer title"},
        fetched_at="2026-12-07T10:00:00+05:30",
    )
    stale = await post(api, gen_world, old)
    assert stale.status_code == 409 and stale.json()["error"]["type"] == "STALE_VERSION"
    # the SKU held by another product of the tenant (a deleted one too)
    taken_sku = f"SKU-TAKEN-{uuid.uuid4().hex[:8]}"
    f.product(gen_world.conn, gen_world.tenant("acme"), sku=taken_sku)
    taken = await post(api, gen_world, snapshot(gen_world, seller_sku=taken_sku))
    assert taken.status_code == 409 and taken.json()["error"]["type"] == "SKU_CONFLICT"


async def test_two_adopts_of_one_sku_at_once_make_one_listing(
    api: httpx.AsyncClient, gen_world: GenWorld, adopt_on: None
) -> None:
    sid = snapshot(gen_world)
    one, two = await asyncio.gather(post(api, gen_world, sid), post(api, gen_world, sid))
    assert sorted((one.status_code, two.status_code)) == [200, 201], (one.text, two.text)
    assert {k: v for k, v in one.json().items() if k != "created"} == {
        k: v for k, v in two.json().items() if k != "created"
    }
    sku = gen_world.scalar("SELECT seller_sku FROM listing_snapshots WHERE id = %s", [sid])
    assert gen_world.count("products", "sku = %s", [sku]) == 1


async def test_a_failing_write_rolls_back_everything(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    adopt_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial failure: the item insert fails after the product, facts, listing and version
    were written; the transaction rolls back to zero rows and keeps no idempotency key."""
    from app.repositories.submissions import ListingItemRepository

    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("item insert failed")

    monkeypatch.setattr(ListingItemRepository, "add_adopted_standalone", boom)
    sid = snapshot(gen_world)
    before = counts(gen_world)
    try:
        response = await post(api, gen_world, sid)
    except RuntimeError:  # the ASGI transport re-raises an unhandled app error
        pass
    else:
        assert response.status_code == 500
    assert counts(gen_world) == before


# ---- the switches ----


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"LISTING_HEALTH_ENABLED": "on"},  # only Listing Health
        {"LISTING_HEALTH_ADOPT_ENABLED": "on"},  # only the adopt switch
        {"LISTING_HEALTH_ENABLED": "on", "LISTING_HEALTH_ADOPT_ENABLED": "off"},
        {"LISTING_HEALTH_ENABLED": "on", "LISTING_HEALTH_ADOPT_ENABLED": "pilot"},  # not listed
    ],
)
async def test_switch_off_is_501_with_zero_rows(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    for name in ("LISTING_HEALTH_ENABLED", "LISTING_HEALTH_ADOPT_ENABLED", "V2_PILOT_TENANT_IDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        sid = snapshot(gen_world)
        before = counts(gen_world)
        response = await post(api, gen_world, sid)
    finally:
        get_settings.cache_clear()
    assert response.status_code == 501, response.text
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert counts(gen_world) == before
