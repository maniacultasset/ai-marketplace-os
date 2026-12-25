"""Any clothing category, slice 1 [DB]: a product in `other_clothing`, described in the brand's own
words, gets a listing at once, and that listing cannot be approved while Kuinn holds no
marketplace format for it.

End to end as app_rw through the real app, with the stub pipeline and the demo seed's platform
rows: the template with no marketplace fields drafts, the version is saved, the listing says it
waits for the marketplace format, and the approve is refused 422 for that reason alone (the
product has its price, MRP, barcode and audience, so nothing else can be what refuses it).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .factories import ean
from .generation_support import GenWorld, gen_world
from .review_support import (
    OPERATOR,
    REVIEWER,
    Made,
    decisions,
    generated,
    item,
    only_item,
    post_approve,
    run_job,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

CATEGORY = "other_clothing"
WORDS = "tank_tops"


@pytest.fixture(autouse=True)
def _settings_cache() -> Iterator[None]:
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _switch_on(monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("NEW_CATEGORIES_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(tenant))
    monkeypatch.setenv("FLIPKART_ENABLED", "true")
    get_settings.cache_clear()


async def _tank_top(world: GenWorld) -> uuid.UUID:
    from app.services.products import NewProduct, create_product

    view = await create_product(
        world.principal(OPERATOR),
        NewProduct(
            sku=f"OTH-{uuid.uuid4().hex[:10].upper()}",
            title="Ribbed Tank Top",
            category=CATEGORY,
            product_type=WORDS,
            images=(),
            attributes={"color": "black", "fabric_type": "cotton"},
            mrp=Decimal("799.00"),
            selling_price=Decimal("499.00"),
            gender="women",
            product_identifier=("ean", ean()),
        ),
    )
    return view.id


async def _generated(
    api: httpx.AsyncClient, world: GenWorld, product: uuid.UUID, marketplace: str
) -> Made:
    response = await api.post(
        "/api/v1/listings/generate",
        headers=world.headers(OPERATOR),
        json={"product_id": str(product), "marketplace": marketplace},
    )
    assert response.status_code == 202, response.text
    listing_id = world.listing_of(product, marketplace)
    assert listing_id is not None
    job_id = uuid.UUID(
        str(
            world.scalar(
                "SELECT id FROM job_runs WHERE kind = 'listing_generate' AND entity_id = %s",
                [listing_id],
            )
        )
    )
    await run_job(job_id)
    row = world.listing(listing_id)
    assert row["current_version_id"] is not None, (row["status"], row["status_reason"])
    return Made(listing_id, row["current_version_id"], job_id)


async def _detail(api: httpx.AsyncClient, world: GenWorld, made: Made) -> dict[str, Any]:
    response = await api.get(f"/api/v1/listings/{made.listing_id}", headers=world.headers(REVIEWER))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _listed(api: httpx.AsyncClient, world: GenWorld, made: Made) -> dict[str, Any]:
    response = await api.get("/api/v1/listings?limit=100", headers=world.headers(REVIEWER))
    assert response.status_code == 200, response.text
    (row,) = [r for r in response.json()["data"] if r["id"] == str(made.listing_id)]
    found: dict[str, Any] = row
    return found


@pytest.mark.parametrize("marketplace", ["amazon", "flipkart"])
async def test_own_words_draft_saves_waits_and_is_never_approved(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    marketplace: str,
) -> None:
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    product = await _tank_top(gen_world)
    stored = gen_world.conn.execute(
        "SELECT category, product_type, provenance -> 'product_type' ->> 'source' "
        "FROM products WHERE id = %s",
        [product],
    ).fetchone()
    assert stored == (CATEGORY, WORDS, "seller")

    made = await _generated(api, gen_world, product, marketplace)

    # the version is saved, with the brand's own colour and fabric and nothing it did not give
    detail = await _detail(api, gen_world, made)
    assert detail["category"] == CATEGORY
    assert detail["content"]["content"]["title"]
    assert "hsn_code" not in detail["content"]["attributes"]
    # it waits for the marketplace format, and the read's own re-check keeps it there
    assert (detail["status"], detail["status_reason"]) == ("needs_review", None)
    assert detail["publish_state"] == "waiting_for_format"
    assert (await _listed(api, gen_world, made))["publish_state"] == "waiting_for_format"
    blocking = gen_world.conn.execute(
        "SELECT source, field_path, error_code FROM listing_issues "
        "WHERE listing_id = %s AND status = 'open' AND severity = 'error'",
        [made.listing_id],
    ).fetchall()
    assert blocking == [("schema", "listing", "CATEGORY_NOT_MAPPED")]

    # a reviewer who did not make it is refused, for that one reason
    refused = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert refused["http_status"] == 422
    assert refused["error"]["error_code"] == "VALIDATION_FAILED"
    assert [e["error_code"] for e in refused["error"]["errors"] if e["severity"] == "error"] == [
        "CATEGORY_NOT_MAPPED"
    ]
    row = gen_world.listing(made.listing_id)
    assert (row["status"], row["approved_version_id"]) == ("needs_review", None)
    assert decisions(gen_world, made.listing_id) == 0

    # and a publish asked for directly is refused before anything is queued or sent
    response = await api.post(
        "/api/v1/listings/publish",
        headers=gen_world.headers(OPERATOR),
        json={"items": [{"listing_id": str(made.listing_id)}]},
    )
    assert response.status_code == 202, response.text
    (sent,) = response.json()["items"]
    assert (sent["http_status"], sent["job_id"]) == (409, None)
    assert _count(gen_world, "job_runs", made, "AND kind = 'listing_publish'") == 0
    assert _count(gen_world, "listing_submissions", made) == 0


def _count(world: GenWorld, table: str, made: Made, more: str = "") -> int:
    query = f"SELECT count(*) FROM {table} WHERE listing_id = %s {more}"  # noqa: S608 - literals
    return int(world.scalar(query, [made.listing_id]))


def _lift(monkeypatch: pytest.MonkeyPatch, guard: str) -> None:
    """Take one guard away: the template with no marketplace field, or the placeholder type."""
    from types import MappingProxyType

    from app.adapters.amazon import constants
    from app.adapters.amazon import mapping as amazon
    from app.adapters.flipkart import mapping as flipkart

    if guard == "no_field":
        for adapter in (amazon, flipkart):
            monkeypatch.setattr(adapter, "is_mapped", lambda template: template is not None)
    else:
        states = MappingProxyType({**constants.SEND_STATES, "NOT_CONFIRMED": "unguarded"})
        monkeypatch.setattr(constants, "SEND_STATES", states)


@pytest.mark.parametrize(
    ("marketplace", "lifted", "answer"),
    [
        ("amazon", ("placeholder",), 422),  # the template with no field refuses it alone
        ("amazon", ("no_field",), 422),  # the placeholder type refuses it alone
        # the controls: with every guard away the same listing is approved, so nothing else
        # refuses it and the rows above prove the guards
        ("amazon", ("placeholder", "no_field"), 200),
        ("flipkart", ("no_field",), 200),  # Flipkart has the one guard
    ],
)
async def test_the_server_refuses_the_approve_for_each_reason_alone(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    marketplace: str,
    lifted: tuple[str, ...],
    answer: int,
) -> None:
    _switch_on(monkeypatch, gen_world.tenant("acme"))
    made = await _generated(api, gen_world, await _tank_top(gen_world), marketplace)
    for guard in lifted:
        _lift(monkeypatch, guard)
    got = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert got["http_status"] == answer, got
    assert decisions(gen_world, made.listing_id) == (1 if answer == 200 else 0)
    if answer == 422:
        errors = [e["error_code"] for e in got["error"]["errors"] if e["severity"] == "error"]
        assert errors == ["CATEGORY_NOT_MAPPED"]


async def test_a_category_with_a_format_reads_open(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    assert (await _detail(api, gen_world, made))["publish_state"] == "open"
    assert (await _listed(api, gen_world, made))["publish_state"] == "open"


async def test_the_category_is_closed_to_a_brand_outside_the_pilot(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.errors import InputError

    _switch_on(monkeypatch, gen_world.tenant("bharat"))
    with pytest.raises(InputError):
        await _tank_top(gen_world)
