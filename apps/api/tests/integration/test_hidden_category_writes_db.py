"""W3C-24 [DB]: no write lands a category hidden from the tenant by NEW_CATEGORIES_ENABLED, as
app_rw through the real app, with a fixture registry holding the shipped gated row
(`other_clothing`, its template seeded) and two probe rows (each with a current Amazon template).
Off: recategorise is 422 at `category` and nothing moves. Pilot: the pilot
tenant's recategorise lands; the other tenant's is refused in the same process. Lamps is
unchanged (not a V2-gated row)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .ops_support import category_template
from .review_support import OPERATOR, generated

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]


@pytest.fixture(autouse=True)
def _gated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings
    from app.services import category_gate
    from tests.unit.test_new_categories_switch import REG

    monkeypatch.setattr(category_gate, "registry", lambda: REG)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _switch(monkeypatch: pytest.MonkeyPatch, value: str, pilot: uuid.UUID | None = None) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("NEW_CATEGORIES_ENABLED", value)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", "" if pilot is None else str(pilot))
    get_settings.cache_clear()


async def _product(world: GenWorld) -> uuid.UUID:
    from tests.unit.test_new_categories_switch import GATED

    for slug in [s for s in GATED if s.startswith("probe_")]:
        category_template(
            world.conn, marketplace="amazon", category=slug, product_type="SHIRT", version=1
        )
    made = await generated(world)
    return uuid.UUID(
        str(world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id]))
    )


async def _recategorize(
    api: httpx.AsyncClient, world: GenWorld, product: uuid.UUID, category: str
) -> httpx.Response:
    return await api.post(
        f"/api/v1/products/{product}/recategorize",
        headers=world.headers(OPERATOR),
        json={"category": category},
    )


async def test_off_a_hidden_slug_never_lands(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_new_categories_switch import GATED

    product = await _product(gen_world)
    before = gen_world.scalar("SELECT category FROM products WHERE id = %s", [product])
    _switch(monkeypatch, "off")
    response = await _recategorize(api, gen_world, product, GATED[0])
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    assert gen_world.scalar("SELECT category FROM products WHERE id = %s", [product]) == before


async def test_pilot_lands_only_for_the_pilot_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_new_categories_switch import GATED

    product = await _product(gen_world)
    _switch(monkeypatch, "pilot", pilot=uuid.UUID(int=0xDEAD))  # not this tenant
    assert (await _recategorize(api, gen_world, product, GATED[0])).status_code == 422
    _switch(monkeypatch, "pilot", pilot=gen_world.tenant("acme"))
    response = await _recategorize(api, gen_world, product, GATED[0])
    assert response.status_code == 200, response.text
    assert gen_world.scalar("SELECT category FROM products WHERE id = %s", [product]) == GATED[0]
