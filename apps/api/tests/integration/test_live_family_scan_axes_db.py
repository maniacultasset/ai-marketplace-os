"""A scan of a live listing of a product with variants, on the real database: the demo kurta family
(two colours, two sizes), its category's own rules and template, and one stored marketplace row for
the main listing and one for a variant."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.repositories.uow import tenant_uow
from app.services.listing_health.inputs import snapshot_scan_inputs
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import demo_defs, live_snapshot

__all__ = ["demo_defs", "gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
MAIN, VARIANT = "KURTA-FAM-01", "KURTA-FAM-01-M-NAVY-BLUE"


def _family(world: GenWorld, category: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """(tenant, account, listing): the family's listing with its marketplace items."""
    conn, acme = world.conn, world.tenant("acme")
    style = world.product("acme", MAIN)
    account = f.marketplace_account(conn, acme)
    listing = world.listing_of(style)  # the demo seed's own
    assert listing is not None and world.listing(listing)["category"] == category
    f.listing_item(conn, acme, listing, style, item_role="parent")
    f.listing_item(conn, acme, listing, world.product("acme", VARIANT), item_role="child")
    return acme, account, listing


async def _missing(tenant: uuid.UUID, snapshot: uuid.UUID) -> tuple[str, str]:
    """A01's status and its evidence, as the scan sends them."""
    async with tenant_uow(tenant) as uow:
        got = await snapshot_scan_inputs(uow, snapshot)
    assert got is not None
    [a01] = [x for x in got.finding_set.findings if x.check_id == "A01"]
    return str(a01.status), " ".join(e.text for e in a01.evidence).lower()


async def test_the_main_row_is_not_missing_a_colour_and_a_variants_own_row_can_be(
    gen_world: GenWorld, demo_defs: str
) -> None:
    acme, account, listing = _family(gen_world, demo_defs)

    def shown(sku: str, listing_id: Any = listing, **attributes: str) -> uuid.UUID:
        raw = {k: [{"value": v}] for k, v in attributes.items()}
        _, snapshot = live_snapshot(
            gen_world.conn,
            acme,
            category=demo_defs,
            listing_id=listing_id,
            account=account,
            seller_sku=sku,
            attributes=Jsonb(raw),
        )
        return snapshot

    _, main = await _missing(acme, shown(MAIN))
    assert "color" not in main and "size" not in main, main
    status, variant = await _missing(acme, shown(VARIANT, size="M"))
    assert status == "fail" and "color" in variant
    _, complete = await _missing(acme, shown(VARIANT, size="M", color="Navy"))
    assert "color" not in complete

    # another brand cannot read the row at all
    async with tenant_uow(gen_world.tenant("bharat")) as uow:
        assert await snapshot_scan_inputs(uow, shown(MAIN)) is None
