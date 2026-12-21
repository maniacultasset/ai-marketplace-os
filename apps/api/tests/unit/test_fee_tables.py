"""W4-P3 PROFIT-08 and PROFIT-10 (v2-6 T21): the fee-table service without a database.

- `fee_table_id` is a fixed uuid5 (pinned: a stored table carries it), the same for
  `Marketplace.AMAZON` and `"amazon"`, and different per tenant, marketplace and category.
- `fee_table_etag` is `uuid5(id, str(version))`: different per version and per id.
- `list_tables`: the pairs are the current templates (Q49) whose marketplace is a `Marketplace`
  value and whose category is a slug, merged with stored tables (a stored table whose template is
  no longer current stays). An unset pair reads `not_set`, version 0, no rules, with its etag.
  Every entry validates as `FeeTableOut`.
- `resolve_fees` (tier A) always answers no source: with a stored table, and without touching the
  unit of work. Its body is one `return NO_FEES` (no half-built branch).
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.profit import FeeTableListOut, FeeTableOut
from app.repositories.templates import CurrentMapping
from app.services.market_data import fee_tables
from app.services.market_data.fee_tables import (
    FEE_TABLE_NS,
    NO_FEES,
    fee_table_etag,
    fee_table_id,
    known_pairs,
    list_tables,
    resolve_fees,
)
from mkos_schemas.enums import Marketplace

TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000aa")
OTHER = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000bb")
RULES: dict[str, Any] = {
    "referral": [{"up_to_paise": None, "bps": 1}],
    "closing": [{"up_to_paise": None, "paise": 1}],
    "fixed_paise": 0,
    "gst_on_fees_bps": 0,
}


def _mapping(marketplace: str, category: str) -> CurrentMapping:
    return CurrentMapping(marketplace, category, 1, "KURTA", None)


class _Templates:
    def __init__(self, *pairs: tuple[str, str]) -> None:
        self.rows = [_mapping(m, c) for m, c in pairs]

    async def current_mappings(self) -> list[CurrentMapping]:
        return list(self.rows)


class _Tables:
    def __init__(self, *rows: Any) -> None:
        self.rows = list(rows)

    async def list_for_tenant(self) -> list[Any]:
        return list(self.rows)


def _stored(marketplace: str, category: str, version: int = 1) -> Any:
    return SimpleNamespace(
        id=fee_table_id(TENANT, marketplace, category),
        marketplace=marketplace,
        category=category,
        version=version,
        rules=RULES,
    )


def _uow(templates: _Templates, tables: _Tables | None = None) -> Any:
    return SimpleNamespace(templates=templates, fee_tables=tables or _Tables())


# ---- ids and etags ----


def test_the_id_is_pinned() -> None:
    # A stored table's primary key: a changed namespace or key text orphans every saved table.
    assert uuid.UUID("3e9b6f0a-5c1d-4f7e-8a24-6b0d9c2e1f57") == FEE_TABLE_NS
    table = fee_table_id(TENANT, "amazon", "kurta")
    assert table == uuid.UUID("43d2dd6d-bf22-57c7-937e-a04f64d77e06")
    assert table == uuid.uuid5(FEE_TABLE_NS, f"{TENANT}:amazon:kurta")
    assert fee_table_id(TENANT, Marketplace.AMAZON, "kurta") == table


def test_the_id_differs_per_tenant_marketplace_and_category() -> None:
    ids = {
        fee_table_id(TENANT, "amazon", "kurta"),
        fee_table_id(OTHER, "amazon", "kurta"),
        fee_table_id(TENANT, "flipkart", "kurta"),
        fee_table_id(TENANT, "amazon", "saree"),
    }
    assert len(ids) == 4


def test_the_id_refuses_an_unknown_marketplace() -> None:
    with pytest.raises(ValueError):
        fee_table_id(TENANT, "ebay", "kurta")


def test_the_etag_is_pinned_and_differs_per_version_and_id() -> None:
    table = fee_table_id(TENANT, "amazon", "kurta")
    assert fee_table_etag(table, 0) == uuid.UUID("241d3704-8385-5d70-b990-6e0e45da47ba")
    assert fee_table_etag(table, 1) == uuid.UUID("70fd9d39-cef3-52c8-a5f0-9eafebd323a7")
    assert fee_table_etag(table, 0) == uuid.uuid5(table, "0")
    other = fee_table_id(TENANT, "amazon", "saree")
    assert len({fee_table_etag(table, 0), fee_table_etag(table, 1), fee_table_etag(other, 0)}) == 3


# ---- the list ----


async def test_tier_a_every_pair_reads_not_set_with_its_etag() -> None:
    uow = _uow(_Templates(("flipkart", "kurta"), ("amazon", "saree"), ("amazon", "kurta")))
    out = await list_tables(uow, TENANT)
    assert [(e["marketplace"], e["category"]) for e in out] == [
        ("amazon", "kurta"),
        ("amazon", "saree"),
        ("flipkart", "kurta"),
    ]
    for entry in out:
        table = fee_table_id(TENANT, entry["marketplace"], entry["category"])
        assert entry == {
            "id": table,
            "marketplace": entry["marketplace"],
            "category": entry["category"],
            "source": "not_set",
            "version": 0,
            "etag": fee_table_etag(table, 0),
            "rules": None,
        }
    FeeTableListOut.model_validate({"data": out})


async def test_pairs_follow_the_current_templates_only() -> None:
    # Q49: the key is the template category. A marketplace that is not a Marketplace value or a
    # category the 0051 CHECK refuses is no pair; a pair named twice is one.
    uow = _uow(
        _Templates(
            ("amazon", "kurta"),
            ("amazon", "kurta"),
            ("ebay", "kurta"),
            ("amazon", "Bad-Cat"),
            ("amazon", "k"),
            ("myntra", "kurta"),
        )
    )
    assert await known_pairs(uow) == {("amazon", "kurta"), ("myntra", "kurta")}
    out = await list_tables(uow, TENANT)
    assert [(e["marketplace"], e["category"]) for e in out] == [
        ("amazon", "kurta"),
        ("myntra", "kurta"),
    ]


async def test_no_template_and_no_table_is_an_empty_list() -> None:
    assert await list_tables(_uow(_Templates()), TENANT) == []


async def test_a_stored_table_merges_and_never_drops_out() -> None:
    uow = _uow(
        _Templates(("amazon", "kurta"), ("amazon", "saree")),
        _Tables(_stored("amazon", "saree", 3), _stored("flipkart", "dhoti", 1)),
    )
    out = {(e["marketplace"], e["category"]): e for e in await list_tables(uow, TENANT)}
    assert sorted(out) == [("amazon", "kurta"), ("amazon", "saree"), ("flipkart", "dhoti")]
    assert out[("amazon", "kurta")]["source"] == "not_set"
    saree = out[("amazon", "saree")]
    assert saree["source"] == "seller" and saree["version"] == 3 and saree["rules"] == RULES
    assert saree["etag"] == fee_table_etag(saree["id"], 3)
    assert out[("flipkart", "dhoti")]["source"] == "seller"  # its template is gone; it stays
    for entry in out.values():
        FeeTableOut.model_validate(entry)


async def test_the_list_never_writes() -> None:
    class _ReadOnly(_Tables):
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the list called fee_tables.{name}")

    uow = _uow(_Templates(("amazon", "kurta")), _ReadOnly())
    assert len(await list_tables(uow, TENANT)) == 1


# ---- resolve_fees, tier A ----


async def _resolve(uow: Any) -> Any:
    return await resolve_fees(
        uow,
        listing=None,
        marketplace="amazon",
        category="kurta",
        price_paise=49_950,
        now=datetime(2026, 12, 18, tzinfo=UTC),
    )


async def test_resolve_fees_is_none_even_with_a_stored_table() -> None:
    uow = _uow(_Templates(("amazon", "kurta")), _Tables(_stored("amazon", "kurta", 2)))
    found = await _resolve(uow)
    assert found == NO_FEES
    assert found.source == "none" and found.rules is None and found.version is None


async def test_resolve_fees_reads_nothing() -> None:
    class _Untouchable:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"tier A read uow.{name}")

    assert await _resolve(_Untouchable()) is NO_FEES


def test_resolve_fees_has_no_half_built_branch() -> None:
    # PROFIT-10 pin: the body is the docstring and `return NO_FEES`, nothing else. PROFIT-B6 removes
    # this pin when it wires the fee-table branch.
    tree = ast.parse(textwrap.dedent(inspect.getsource(fee_tables.resolve_fees)))
    (func,) = tree.body
    assert isinstance(func, ast.AsyncFunctionDef)
    body = func.body
    assert len(body) == 2
    assert isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
    ret = body[1]
    assert isinstance(ret, ast.Return)
    assert isinstance(ret.value, ast.Name) and ret.value.id == "NO_FEES"
    assert NO_FEES.source == "none"


def test_resolve_fees_keeps_its_one_signature() -> None:
    params = inspect.signature(resolve_fees).parameters
    assert list(params) == ["uow", "listing", "marketplace", "category", "price_paise", "now"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in list(params.values())[1:])
