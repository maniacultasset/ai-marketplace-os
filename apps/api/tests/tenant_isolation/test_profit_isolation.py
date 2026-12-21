"""W4-P3 PROFIT-12 (v2-6) [DB]: the profit services across tenants, as `app_rw` on `mos_iso`.

- The fee-table list of tenant B never shows A's stored table, and B's ids for a pair differ
  from A's.
- The profit check of B with A's listing is "not found", exactly as a missing listing.
- Raw SQL as B sees none of A's fee tables (the table-level cases are
  `test_fee_tables_isolation.py`; the generic sweep is `test_rls_raw_sql.py`).
- The fee-table update across tenants waits on PROFIT-B5: a strict xfail, so it goes red the
  day the update exists and this case must be written for real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg.types.json import Jsonb
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation

RULES: dict[str, Any] = {
    "referral": [{"up_to_paise": None, "bps": 1}],
    "closing": [{"up_to_paise": None, "paise": 1}],
    "fixed_paise": 0,
    "gst_on_fees_bps": 0,
}
INPUTS: dict[str, Any] = {
    "price_paise": 49_950,
    "cost_paise": 20_000,
    "gst_bps": 500,
    "shipping_paise": 0,
    "packaging_paise": 0,
    "return_bps": 0,
    "ad_bps": 0,
}


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, Any]:
    from app.services.market_data.fee_tables import fee_table_id

    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    row = f.fee_table(
        admin_conn,
        a.tenant_id,
        a.user_id,
        category="kurta",
        id=fee_table_id(a.tenant_id, "amazon", "kurta"),
        rules=Jsonb(RULES),
    )
    return a, b, row


async def test_iso_the_list_never_shows_another_tenants_table(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.market_data.fee_tables import fee_table_id, list_tables

    a, b, row = two
    async with tenant_uow(a.tenant_id) as uow:
        mine = {e["id"]: e for e in await list_tables(uow, a.tenant_id)}
    assert mine[row]["source"] == "seller"
    async with tenant_uow(b.tenant_id) as uow:
        theirs = await list_tables(uow, b.tenant_id)
    assert row not in {e["id"] for e in theirs}
    assert all(e["source"] == "not_set" for e in theirs)
    assert fee_table_id(b.tenant_id, "amazon", "kurta") != row


async def test_iso_the_check_never_reads_another_tenants_listing(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    import uuid

    from app.core.errors import NotFoundError
    from app.repositories.uow import tenant_uow
    from app.services.market_data.profit_check import profit_view

    a, b, _ = two
    now = datetime.now(UTC)
    async with tenant_uow(a.tenant_id) as uow:
        own = await profit_view(uow, {**INPUTS, "listing_id": a.listing_id}, now)
    assert own["fee_source"] == "none"
    messages = []
    for listing_id in (a.listing_id, uuid.uuid4()):
        async with tenant_uow(b.tenant_id) as uow:
            with pytest.raises(NotFoundError) as raised:
                await profit_view(uow, {**INPUTS, "listing_id": listing_id}, now)
        messages.append(str(raised.value))
    assert messages[0] == messages[1]


def test_iso_raw_sql_sees_no_other_tenants_table(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn
) -> None:
    _, b, row = two
    app_conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(b.tenant_id),))
    assert app_conn.execute("SELECT count(*) FROM fee_tables").fetchone() == (0,)
    assert app_conn.execute("SELECT id FROM fee_tables WHERE id = %s", (row,)).fetchone() is None


@pytest.mark.xfail(strict=True, reason="PROFIT-B5 builds the fee-table update", raises=ImportError)
async def test_iso_the_update_never_writes_another_tenants_table(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    from app.services.market_data.fee_tables import update_table  # type: ignore[attr-defined]

    assert update_table is not None
