"""W3 SPEND-10: the staff cost page's new tables without a database.

- `rollup.cost_by_feature` and `cost_by_marketplace` group one UTC day's `agent_runs` by the 0046
  cost tag, a run with no tag as `untagged`, over half-open UTC bounds.
- `rollup.cost_by_brand` selects the tenant id and slug only (never the name), joined on the
  run's own tenant.
- `ops/cost.html` renders the feature, marketplace and brand tables, the scan-cost table with "-"
  for a None cell and the gate apart from the total, and "not kept past 90 days" instead of the
  scan table when `scan_cost` answers None. Autoescape stays on.

The page over a real database (seeded numbers, 405 on a write, 403 outside local) is
`tests/integration/test_admin_cost_page.py`."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.workers import rollup
from app.workers.rollup import BrandCost, GroupCost, ScanCost, SkuCost, scan_cost_row
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape
from sqlalchemy.dialects import postgresql

DAY = date(2026, 12, 14)
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
TEMPLATES = Path(__file__).resolve().parents[2] / "app" / "admin" / "templates"
TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000b4a4d")


class _Session:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        rows = self.rows

        class _R:
            def all(self) -> list[tuple[Any, ...]]:
                return rows

        return _R()


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


@pytest.mark.parametrize(
    ("read", "column"),
    [(rollup.cost_by_feature, "feature"), (rollup.cost_by_marketplace, "marketplace")],
)
async def test_tag_reads_group_by_the_tag_untagged_when_none(read: Any, column: str) -> None:
    session = _Session([("creation", Decimal("0.1234567"), 3), ("untagged", Decimal("0"), 1)])
    rows = await read(session, DAY)
    assert rows == [
        GroupCost("creation", Decimal("0.123457"), 3),
        GroupCost("untagged", Decimal("0.000000"), 1),
    ]
    sql, params = _sql(session.executed[0])
    assert f"coalesce(agent_runs.{column}" in sql
    assert "untagged" in params.values()
    assert "agent_runs.started_at >= " in sql and "agent_runs.started_at < " in sql


async def test_brand_read_is_id_and_slug_only() -> None:
    session = _Session([(TENANT, "acme", Decimal("0.5"), 2)])
    rows = await rollup.cost_by_brand(session, DAY)  # type: ignore[arg-type]
    assert rows == [BrandCost(TENANT, "acme", Decimal("0.500000"), 2)]
    sql, _ = _sql(session.executed[0])
    head = sql.split("FROM", 1)[0]
    assert "tenants.id" in head and "tenants.slug" in head
    assert "tenants.name" not in sql
    assert "tenants.id = agent_runs.tenant_id" in sql
    assert "agent_runs.started_at < " in sql


async def test_sku_read_is_per_brand_and_bounded() -> None:
    session = _Session([("acme", "S-1", Decimal("0.5"), 2)])
    rows = await rollup.cost_by_sku(session, DAY)  # type: ignore[arg-type]
    assert rows == [SkuCost("acme", "S-1", Decimal("0.500000"), 2)]
    sql, params = _sql(session.executed[0])
    assert "coalesce(agent_runs.sku" in sql and "untagged" in params.values()
    assert "GROUP BY tenants.id" in sql and "tenants.name" not in sql
    assert "LIMIT" in sql and 50 in params.values()


# ---- the template ----


def _env() -> Environment:
    stubs = DictLoader(
        {
            "sqladmin/layout.html": "{% block content %}{% endblock %}",
            "ops/_nav.html": "",
        }
    )
    env = Environment(
        loader=ChoiceLoader([stubs, FileSystemLoader(TEMPLATES)]),
        autoescape=select_autoescape(default=True),
    )
    env.globals["url_for"] = lambda *_, **kw: f"/listing/{kw.get('listing_id')}"
    return env


def _scans() -> ScanCost:
    rows = [
        scan_cost_row(r, scans=2, reused=1, failed=0, spend=Decimal("0.02"))
        for r in ("manual", "bulk")
    ] + [scan_cost_row(r, scans=0, reused=0, failed=1, spend=Decimal("0")) for r in ("monitor",)]
    total = scan_cost_row(None, scans=4, reused=2, failed=1, spend=Decimal("0.04"))
    gate = scan_cost_row("creation_gate", scans=1, reused=0, failed=0, spend=Decimal("0.003"))
    return ScanCost(rows, gate, total)


def _render(**overrides: Any) -> str:
    context: dict[str, Any] = {
        "days": [],
        "per_listing": {"spend": "0", "published": 0, "per_listing": None},
        "day": DAY,
        "by_model": [],
        "by_trigger": [],
        "by_feature": [GroupCost("creation", Decimal("0.100000"), 3)],
        "by_marketplace": [GroupCost("untagged", Decimal("0.010000"), 1)],
        "by_brand": [BrandCost(TENANT, "<b>acme</b>", Decimal("0.110000"), 4)],
        "by_sku": [SkuCost("acme", "<b>S-1</b>", Decimal("0.110000"), 4)],
        "scans": _scans(),
        "scan_days": rollup.SCAN_COST_DAYS,
        "top": [],
        **overrides,
    }
    return _env().get_template("ops/cost.html").render(**context)


def _table(html: str, name: str) -> str:
    return html.split(f'data-ops="{name}"', 1)[1].split("</table>", 1)[0]


def test_tag_and_brand_tables_render() -> None:
    html = _render()
    assert "<td>creation</td><td>0.100000</td><td>3</td>" in _table(html, "by-feature")
    assert "<td>untagged</td><td>0.010000</td><td>1</td>" in _table(html, "by-marketplace")
    brand = _table(html, "by-brand")
    assert f"<td>{TENANT}</td><td>&lt;b&gt;acme&lt;/b&gt;</td><td>0.110000</td><td>4</td>" in brand
    assert brand.count("<th>") == 4  # id, slug, USD, runs: no name column
    assert "<td>acme</td><td>&lt;b&gt;S-1&lt;/b&gt;</td><td>0.110000</td>" in _table(html, "by-sku")


def test_scan_cost_table_with_dashes_and_the_gate_apart() -> None:
    html = _render()
    scan = _table(html, "scan-cost")
    assert (
        "<td>monitor</td><td>0</td><td>0</td><td>1</td><td>0.000000</td><td>-</td><td>-</td>"
        in (scan)
    )
    assert "<td>total</td><td>4</td><td>2</td><td>1</td><td>0.040000</td>" in scan
    assert "creation_gate" not in scan
    assert "<td>creation_gate</td><td>1</td>" in _table(html, "scan-cost-gate")
    assert 'data-ops="scan-cost-expired"' not in html


def test_no_gate_scan_is_a_dash_line() -> None:
    scans = _scans()
    html = _render(scans=ScanCost(scans.rows, None, scans.total))
    assert '<td>creation_gate</td><td colspan="6">-</td>' in _table(html, "scan-cost-gate")


def test_a_day_past_90_days_shows_the_text_not_the_table() -> None:
    html = _render(scans=None)
    assert "Scan costs are not kept past 90 days." in html
    assert 'data-ops="scan-cost"' not in html and 'data-ops="scan-cost-gate"' not in html
    assert 'data-ops="by-brand"' in html  # the other tables stay


def test_the_view_reads_the_new_rollups_and_stays_get_only() -> None:
    source = (TEMPLATES.parent / "ops_views.py").read_text(encoding="utf-8")
    for name in (
        "cost_by_feature",
        "cost_by_marketplace",
        "cost_by_brand",
        "cost_by_sku",
        "scan_cost",
    ):
        assert f"rollup.{name}(session" in source, name
    assert 'methods=["POST"' not in source and "methods=['POST'" not in source
