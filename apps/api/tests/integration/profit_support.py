"""W4-P3 [DB]: shared helpers for the profit route matrices (PROFIT-09, PROFIT-11, PROFIT-12)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from . import factories as f
from .generation_support import GenWorld

OPERATOR = "operator@acme.test"
ROLES = ["owner@acme.test", OPERATOR, "reviewer@acme.test"]
LIST_URL = "/api/v1/profit/fee-tables"
CALC_URL = "/api/v1/profit/calculate"
# synthetic values that pass the provisional models, not real fees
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
MONEY = (
    "fees",
    "payout_paise",
    "profit_paise",
    "margin_bps",
    "break_even_paise",
    "target_price_paise",
    "fee_table_version",
)
_SLUG = re.compile(r"^[a-z0-9_]{2,64}$")
_MARKETPLACES = ("amazon", "flipkart", "myntra", "meesho", "nykaa")


@pytest.fixture
def profit_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """PROFIT_ENABLED on, alone (Q46): Listing Health is left off on purpose."""
    from app.core.config import get_settings

    monkeypatch.setenv("PROFIT_ENABLED", "on")
    monkeypatch.delenv("LISTING_HEALTH_ENABLED", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def read_headers(world: GenWorld, email: str = OPERATOR) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key")
    return out


def current_pairs(world: GenWorld) -> list[tuple[str, str]]:
    """The (marketplace, category) pairs of the current templates a fee table can hold (Q49)."""
    rows = world.conn.execute(
        "SELECT DISTINCT marketplace, category FROM category_templates WHERE is_current"
    ).fetchall()
    return sorted(
        (str(m), str(c)) for m, c in rows if m in _MARKETPLACES and _SLUG.fullmatch(str(c))
    )


def stored_table(
    world: GenWorld,
    slug: str,
    marketplace: str,
    category: str,
    version: int = 1,
) -> uuid.UUID:
    """A saved fee table with the id the service gives the pair and rules the model accepts."""
    from app.services.market_data.fee_tables import fee_table_id

    tenant = world.tenant(slug)
    owner = world.user(f"owner@{slug}.test")
    return f.fee_table(
        world.conn,
        tenant,
        owner,
        marketplace=marketplace,
        category=category,
        id=fee_table_id(tenant, marketplace, category),
        rules=Jsonb(RULES),
        version=version,
    )


def fee_table_count(world: GenWorld) -> int:
    row = world.conn.execute("SELECT count(*) FROM fee_tables").fetchone()
    assert row is not None
    return int(row[0])


def set_switch(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    from app.core.config import get_settings

    for name in ("PROFIT_ENABLED", "LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
