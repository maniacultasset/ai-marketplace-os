"""0046 (V2 v1.1) without a database: every closed list in the revision and `sql/0046/` equals its
code or contract twin, the purge order takes the new tables first, each down file restores the
body its up file replaced, and the capability seed is the conservative v1 matrix."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, get_args

from mkos_schemas.agent import AgentRunRecord, RunFeature
from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace
from mkos_schemas.health import ComplianceState, HealthBand
from mkos_schemas.marketplace_config import Capability, CapabilityAccess, SupportLevel

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0046"
SQL_0042 = ALEMBIC / "sql" / "0042"


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / "0046_v2_week1_v11.py"
    spec = importlib.util.spec_from_file_location("rev_0046", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _values(text: str) -> set[str]:
    return set(re.findall(r"'([a-z_]+)'", text))


def _constraint(text: str, name: str) -> str:
    found = re.search(rf"CONSTRAINT {name}\s", text)
    assert found is not None, name
    start = found.start()
    match = re.search(r",\n  (CONSTRAINT |-- )|\n\);", text[start:])
    assert match is not None
    return text[start : start + match.start()]


def _hot(module: Any) -> dict[str, str]:
    return {name: definition for _t, _c, checks in module.HOT for name, definition in checks}


def test_marketplace_lists() -> None:
    module = _module()
    everyone = {m.value for m in Marketplace}
    assert _values(module.MARKETPLACES) == everyone
    hot = _hot(module)
    assert _values(hot["ck_agent_runs_marketplace"]) == everyone
    assert _values(hot["ck_listing_snapshots_marketplace"]) == everyone
    for name in ("ck_evaluation_dimensions_marketplace", "ck_evaluation_checks_marketplace"):
        assert _values(hot[name]) == everyone
    restore = {name: definition for _t, name, definition in module.RESTORE}
    assert set(restore) == {
        "ck_evaluation_dimensions_marketplace",
        "ck_evaluation_checks_marketplace",
        "ck_listing_snapshots_marketplace",
        "ck_optimization_versions_state",
    }
    v1 = {m.value for m in ADAPTER_MARKETPLACES}
    for name, definition in restore.items():
        if name.endswith("_marketplace"):
            assert _values(definition) == v1, name
    text = (SQL / "02_marketplace_capabilities.up.sql").read_text(encoding="utf-8")
    assert _values(_constraint(text, "ck_marketplace_capabilities_marketplace")) == everyone
    items = (SQL / "07_batch_items.up.sql").read_text(encoding="utf-8")
    assert _values(_constraint(items, "ck_batch_items_marketplace")) == {
        m.value for m in ADAPTER_MARKETPLACES
    }


def test_capability_lists_equal_the_contract() -> None:
    text = (SQL / "02_marketplace_capabilities.up.sql").read_text(encoding="utf-8")
    assert _values(_constraint(text, "ck_marketplace_capabilities_capability")) == set(
        get_args(Capability)
    )
    assert _values(_constraint(text, "ck_marketplace_capabilities_access")) == set(
        get_args(CapabilityAccess)
    )
    assert _values(_constraint(text, "ck_marketplace_capabilities_status")) == set(
        get_args(SupportLevel)
    )


def test_fix_states_equal_the_api_and_the_repository() -> None:
    from app.api.v1.schemas.listing_health import HealthFixState
    from app.db.models.listing_health import OPEN_FIX_STATES_WHERE
    from app.repositories.listing_health import FIX_STAMPS, FIX_STATES, OPEN_FIX_STATES

    states = set(get_args(HealthFixState))
    module = _module()
    assert _values(_hot(module)["ck_optimization_versions_state"]) == states
    assert _values(module.FIX_STATES_0042) == states - {"validated"}
    assert set(FIX_STATES) == states
    events = (SQL / "05_fix_events.up.sql").read_text(encoding="utf-8")
    for name in ("ck_fix_events_from_state", "ck_fix_events_to_state"):
        assert _values(_constraint(events, name)) == states, name
    assert _values(module.OPEN_STATES) == set(OPEN_FIX_STATES)
    assert _values(OPEN_FIX_STATES_WHERE) == set(OPEN_FIX_STATES)
    assert FIX_STAMPS["validated"] == "validated_at"


def test_health_scan_lists_equal_the_contract() -> None:
    hot = _hot(_module())
    assert _values(hot["ck_health_scans_content_band"]) == set(get_args(HealthBand))
    # 0049 adds `unknown` (owner, 10 Dec; tests/unit/test_0049_sql_parity.py)
    assert _values(hot["ck_health_scans_compliance_state"]) == set(get_args(ComplianceState)) - {
        "unknown"
    }


def test_run_feature_is_snake_case_and_the_db_checks_only_the_shape() -> None:
    shape = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
    hot = _hot(_module())
    assert hot["ck_agent_runs_feature"] == "feature ~ '^[a-z][a-z0-9_]{0,31}$'"
    assert all(shape.match(feature) for feature in get_args(RunFeature))
    fields = AgentRunRecord.model_fields
    assert {"marketplace", "feature", "sku"} <= set(fields)
    assert all(fields[name].default is None for name in ("marketplace", "feature", "sku"))


def test_purge_order_takes_the_new_tables_first() -> None:
    text = (SQL / "08_purge_order.up.sql").read_text(encoding="utf-8")
    order = re.findall(r"'([a-z_]+)'", text[text.index("ARRAY[") :])
    assert order.index("fix_events") < order.index("optimization_versions")
    for table in ("batches", "listings", "products"):
        assert order.index("batch_items") < order.index(table), table
    parent = (SQL_0042 / "10_purge_order.up.sql").read_text(encoding="utf-8")
    before = re.findall(r"'([a-z_]+)'", parent[parent.index("ARRAY[") :])
    assert [t for t in order if t not in ("fix_events", "batch_items")] == before


def _body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return text[text.index("CREATE OR REPLACE FUNCTION") :]


def test_each_down_file_restores_the_0042_body() -> None:
    for step, parent in (
        ("03_audit_allowlist", "03_platform_guards.up.sql"),
        ("08_purge_order", "10_purge_order.up.sql"),
        ("09_account_purge", "11_account_purge.up.sql"),
    ):
        assert _body(SQL / f"{step}.down.sql") == _body(SQL_0042 / parent), step
    guard = (SQL_0042 / "09_optimization_versions.up.sql").read_text(encoding="utf-8")
    guard = guard[guard.index("CREATE FUNCTION public.optimization_versions_guard") :]
    guard = guard[: guard.index("$$;") + 3].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    assert _body(SQL / "06_fix_guard.down.sql").rstrip() == guard


def test_audit_allowlist_adds_only_the_capability_entry() -> None:
    up = _body(SQL / "03_audit_allowlist.up.sql")
    down = _body(SQL / "03_audit_allowlist.down.sql")
    line = "    WHEN 'marketplace_capabilities' THEN ARRAY['is_current']\n"
    assert up.replace(line, "") == down


def test_every_step_has_a_down_file() -> None:
    module = _module()
    for step in module.STEPS:
        assert (SQL / f"{step}.up.sql").is_file() and (SQL / f"{step}.down.sql").is_file(), step
    assert sorted(p.name for p in SQL.iterdir()) == sorted(
        f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")
    )


def test_capability_seed_is_the_conservative_matrix() -> None:
    from app.db.platform_loads import load_capability_file

    entries = {e.marketplace.value: e for e in load_capability_file()}
    assert set(entries) == {m.value for m in Marketplace}
    for marketplace, entry in entries.items():
        cells = {row.capability: row for row in entry.capabilities}
        assert set(cells) == set(get_args(Capability)), marketplace
        # no cell is live_tested without a cited live-test record (DOC:337)
        assert all(row.status != "live_tested" for row in cells.values()), marketplace
        if marketplace in ("myntra", "meesho", "nykaa"):
            assert all(r.access == "no" and r.status == "unsupported" for r in cells.values())
        if marketplace == "flipkart":
            assert all(r.status == "unsupported" for r in cells.values())
