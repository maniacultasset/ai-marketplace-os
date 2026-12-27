"""Client feedback 11 Nov 2026, item 18 (ADR-0032 light path): `GET /home/brands` over HTTP, and
the Home bucket filters of `GET /listings?bucket=` and `GET /products?listing=` (item 6), which
must hold exactly what each Home count counts."""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .home_support import BUCKET_DELTA, connected, scenario
from .jobs_support import bad_token

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
BRANDS = "/api/v1/home/brands"
HOME = "/api/v1/home/summary"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """As the summary tests: Amazon publishing off, no re-check on read (the list's re-check of
    its first page too), so the scenario's listings keep the states it wrote."""
    from app.core.config import get_settings
    from app.services import listing_display, listing_reads

    async def no_recheck(*_: Any) -> None:
        return None

    async def same_rows(_uow: Any, _principal: Any, rows: Any, **_: Any) -> Any:
        return list(rows)

    monkeypatch.setenv("AMAZON_PUBLISH_ENABLED", "false")
    monkeypatch.setattr(listing_display, "recheck_queue", no_recheck)
    monkeypatch.setattr(listing_reads, "recheck_page", same_rows)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _hdrs(world: GenWorld, email: str) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


async def _json(
    api: httpx.AsyncClient, world: GenWorld, url: str, email: str, **params: Any
) -> dict[str, Any]:
    response = await api.get(url, headers=_hdrs(world, email), params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _join(world: GenWorld, email: str, slug: str, role: str, **columns: Any) -> None:
    """Give `email` a membership in `slug` with `role`."""
    f.insert(
        world.conn,
        "tenant_memberships",
        tenant_id=world.tenant(slug),
        user_id=world.user(email),
        role=role,
        **columns,
    )
    world.conn.commit()


@pytest.mark.endpoint("home_brands", case="success")
async def test_each_brand_counts_inside_itself(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    connected(gen_world, "bharat")
    _join(gen_world, "owner@acme.test", "bharat", "reviewer")
    scenario(gen_world, "bharat")

    body = await _json(api, gen_world, BRANDS, "owner@acme.test")
    assert body["more"] is False
    rows = {r["tenant_id"]: r for r in body["brands"]}
    assert set(rows) == {str(gen_world.tenant("acme")), str(gen_world.tenant("bharat"))}
    names = [r["name"] for r in body["brands"]]
    assert names == sorted(names, key=str.casefold)

    acme = rows[str(gen_world.tenant("acme"))]
    assert acme["current"] is True and acme["role"] == "owner"
    acme_home = await _json(api, gen_world, HOME, "owner@acme.test")
    assert acme["listings"] == acme_home["listings"]
    assert acme["products"] == acme_home["products"]
    assert acme["needs_you"] == acme_home["needs_you"]["total"]

    # bharat as the reviewer the caller is there: the same counts its own reviewer sees
    bharat = rows[str(gen_world.tenant("bharat"))]
    assert bharat["current"] is False and bharat["role"] == "reviewer"
    bharat_home = await _json(api, gen_world, HOME, "reviewer@bharat.test")
    assert bharat["listings"] == bharat_home["listings"]
    assert bharat["products"] == bharat_home["products"]
    assert bharat["needs_you"] == bharat_home["needs_you"]["total"]
    assert bharat["listings"]["total"] >= BUCKET_DELTA["total"]


@pytest.mark.endpoint("home_brands", case="wrong_tenant")
async def test_only_the_callers_live_memberships(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """Another tenant's brand never shows, nor one the caller left, nor a suspended one."""
    conn = gen_world.conn
    _join(
        gen_world, "owner@acme.test", "bharat", "operator",
        is_active=False, deactivated_at=datetime.now(UTC),
    )  # fmt: skip
    suspended = f.tenant(conn, status="suspended")
    f.insert(
        conn, "tenant_memberships", tenant_id=suspended,
        user_id=gen_world.user("owner@acme.test"), role="owner",
    )  # fmt: skip
    conn.commit()
    scenario(gen_world, "bharat")
    body = await _json(api, gen_world, BRANDS, "owner@acme.test")
    assert [r["tenant_id"] for r in body["brands"]] == [str(gen_world.tenant("acme"))]
    assert body["brands"][0]["current"] is True


@pytest.mark.endpoint("home_brands", case="missing_auth")
async def test_brands_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(BRANDS)).status_code == 401


@pytest.mark.endpoint("home_brands", case="invalid_token", variant="expired")
@pytest.mark.endpoint("home_brands", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("home_brands", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_brands_invalid_token(
    api: httpx.AsyncClient, gen_world: GenWorld, variant: str
) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    assert (await api.get(BRANDS, headers=headers)).status_code == 401


async def _walk(
    api: httpx.AsyncClient, world: GenWorld, url: str, email: str, **params: Any
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = {**params, "limit": 2, **({"cursor": cursor} if cursor else {})}
        page = await _json(api, world, url, email, **query)
        rows += page["data"]
        if not page["page"]["has_more"]:
            return rows
        cursor = page["page"]["next_cursor"]


FILTERS = {
    "live": ("live",),
    "partly_live": ("partly_live",),
    "any_live": ("live", "partly_live"),
    "in_progress": ("in_progress",),
    "problem": ("problem",),
    "ready_to_approve": ("ready_to_approve",),
    "ready_to_publish": ("ready_to_publish",),
    "draft": ("draft",),
    "inactive": ("inactive",),
}


async def test_bucket_filters_hold_what_home_counts(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """Every bucket filter, over keyset pages of 2, lists exactly the listings the summary
    counts in that bucket (per marketplace too), and the products list exactly their owners."""
    connected(gen_world, "bharat")
    scenario(gen_world, "bharat")
    email = "owner@bharat.test"
    home = await _json(api, gen_world, HOME, email)
    per = {m["marketplace"]: m for m in home["by_marketplace"]}
    seen: set[str] = set()
    for name, buckets in FILTERS.items():
        listings = await _walk(api, gen_world, "/api/v1/listings", email, bucket=name)
        assert len(listings) == sum(home["listings"][b] for b in buckets), name
        ids = {row["id"] for row in listings}
        assert len(ids) == len(listings), name
        seen |= ids
        owners = {row["product_id"] for row in listings}
        products = await _walk(api, gen_world, "/api/v1/products", email, listing=name)
        assert {p["id"] for p in products} == owners, name
        if name in ("live", "problem", "in_progress", "ready_to_approve", "ready_to_publish"):
            amazon = await _walk(
                api, gen_world, "/api/v1/listings", email, bucket=name, marketplace="amazon"
            )
            assert all(row["marketplace"] == "amazon" for row in amazon)
            assert len(amazon) == per["amazon"][name], name
            on_amazon = {row["product_id"] for row in amazon}
            scoped = await _walk(
                api, gen_world, "/api/v1/products", email, listing=name, marketplace="amazon"
            )
            assert {p["id"] for p in scoped} == on_amazon, name
    # the single buckets cover every listing that is not archived exactly once
    assert len(seen) == home["listings"]["total"]


def _not_sold(world: GenWorld, tenant: uuid.UUID, state: str = "inactive") -> uuid.UUID:
    """A published listing the marketplace reads as `state`, as the status sync leaves it."""
    conn = world.conn
    listing = f.listing(conn, tenant)
    version = f.version(conn, tenant, listing)
    conn.execute(
        "UPDATE listings SET status = 'published', marketplace_state = %s, current_version_id = %s,"
        " published_version_id = %s, first_published_at = now(), last_published_at = now(),"
        " last_synced_at = now() WHERE id = %s",
        [state, version, version, listing],
    )
    return listing


async def test_a_listing_not_sold_for_a_field_error_is_a_problem_everywhere(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """Published and `inactive` with an open blocking issue: Home's count, the list the tile
    opens, the caller's work and its items all name it. Without one (no offer or stock), or with
    an advisory row only, it stays `inactive`; one that waits on an answer is the question's."""
    email = "owner@bharat.test"
    conn, tenant = gen_world.conn, gen_world.tenant("bharat")
    connected(gen_world, "bharat")
    before = await _json(api, gen_world, HOME, email)
    conn.execute("SET session_replication_role = replica")
    try:
        broken = _not_sold(gen_world, tenant)
        # as the sync writes it: the marketplace's own source, on no version
        f.listing_issue(conn, tenant, broken, source="amazon_adapter", message="Bad title.")
        asked = _not_sold(gen_world, tenant)
        product = gen_world.scalar("SELECT product_id FROM listings WHERE id = %s", [asked])
        question = f.human_task(conn, tenant, product_id=product)
        f.listing_issue(conn, tenant, asked, source="amazon_adapter", human_task_id=question)
        no_offer = _not_sold(gen_world, tenant)
        advisory = _not_sold(gen_world, tenant)
        f.listing_issue(conn, tenant, advisory, source="monitor")
        waiting = _not_sold(gen_world, tenant, "processing")
        f.listing_issue(conn, tenant, waiting, source="amazon_adapter")
    finally:
        conn.execute("SET session_replication_role = DEFAULT")
    conn.commit()
    home = await _json(api, gen_world, HOME, email)
    grew = {k: v - before["listings"][k] for k, v in home["listings"].items()}
    assert (grew["problem"], grew["inactive"], grew["in_progress"], grew["total"]) == (2, 2, 1, 5)
    listed = {
        name: {
            row["id"] for row in await _walk(api, gen_world, "/api/v1/listings", email, bucket=name)
        }
        for name in ("problem", "inactive", "in_progress")
    }
    for name, ids in listed.items():
        assert len(ids) == home["listings"][name], name
    assert {str(broken), str(asked)} <= listed["problem"]
    assert {str(no_offer), str(advisory)} <= listed["inactive"]
    assert str(waiting) in listed["in_progress"]
    # the list's own words for the same listings
    rows = {
        row["id"]: (row["display_state"], row["needs_you_count"])
        for row in await _walk(api, gen_world, "/api/v1/listings", email)
    }
    assert [rows[str(i)] for i in (broken, asked, no_offer, advisory, waiting)] == [
        ("needs_you", 1),
        ("needs_you", 1),
        ("published", 0),
        ("published", 0),
        ("published", 1),
    ]
    # the caller's work: one fix and one answer, and the fix is among the things to do
    needs = {k: home["needs_you"][k] - before["needs_you"][k] for k in ("blocked", "questions")}
    assert needs == {"blocked": 1, "questions": 1}
    assert (
        home["needs_you"]["blocked_without_issue"] == before["needs_you"]["blocked_without_issue"]
    )
    fixes = {i["listing_id"]: i for i in home["needs_you_items"] if i["kind"] == "blocked"}
    assert fixes[str(broken)]["issue"] == "Bad title."
    assert not {str(asked), str(no_offer), str(advisory), str(waiting)} & set(fixes)


async def test_bucket_filter_stays_in_the_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    s = scenario(gen_world, "bharat")
    rows = await _walk(api, gen_world, "/api/v1/listings", "owner@acme.test", bucket="problem")
    assert str(s.blocked) not in {r["id"] for r in rows}
    products = await _walk(api, gen_world, "/api/v1/products", "owner@acme.test", listing="problem")
    assert str(s.blocked_product) not in {p["id"] for p in products}


async def test_unknown_bucket_is_a_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    for url, key in (("/api/v1/listings", "bucket"), ("/api/v1/products", "listing")):
        response = await api.get(
            url, headers=_hdrs(gen_world, "owner@acme.test"), params={key: "everything"}
        )
        assert response.status_code == 422, url
