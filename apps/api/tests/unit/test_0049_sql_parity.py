"""0049 (owner-approved 3.0.0 values, 10 Dec) without a database: each widened CHECK equals its
contract twin, each down list is the list its parent revision wrote, and the up list is that list
plus exactly the one new value."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any, get_args

from app.api.v1.schemas.listing_health import SnapshotOrigin
from mkos_schemas.health import ComplianceState, HealthBand, OverallBand

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL_0042 = ALEMBIC / "sql" / "0042"


def _module(stem: str) -> Any:
    path = ALEMBIC / "versions" / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(f"rev_{stem[:4]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _values(text: str) -> set[str]:
    return set(re.findall(r"'([a-z_]+)'", text))


def _table_check(text: str, name: str) -> set[str]:
    found = re.search(rf"CONSTRAINT {name}\s+CHECK \(([^)]*)\)", text)
    assert found is not None, name
    return _values(found.group(1))


def test_up_lists_equal_the_contract() -> None:
    module = _module("0049_v2_unknown_scan_refresh")
    assert _values(module.BANDS) == set(get_args(OverallBand))
    assert _values(module.STATES) == set(get_args(ComplianceState))
    assert _values(module.ORIGINS) == set(get_args(SnapshotOrigin))
    assert module.down_revision == "0046_v2_week1_v11"


def test_down_lists_are_the_parents_and_each_up_adds_one_value() -> None:
    module = _module("0049_v2_unknown_scan_refresh")
    scans = (SQL_0042 / "05_health_scans.up.sql").read_text(encoding="utf-8")
    snapshots = (SQL_0042 / "04_listing_snapshots.up.sql").read_text(encoding="utf-8")
    hot = {
        name: definition
        for _t, _c, checks in _module("0046_v2_week1_v11").HOT
        for name, definition in checks
    }
    assert _values(module.BANDS_0042) == _table_check(scans, "ck_health_scans_band")
    assert _values(module.STATES_0046) == _values(hot["ck_health_scans_compliance_state"])
    assert _values(module.ORIGINS_0042) == _table_check(snapshots, "ck_listing_snapshots_origin")
    assert _values(module.BANDS) - _values(module.BANDS_0042) == {"insufficient_data"}
    assert _values(module.STATES) - _values(module.STATES_0046) == {"unknown"}
    assert _values(module.ORIGINS) - _values(module.ORIGINS_0042) == {"scan_refresh"}
    # Content Quality's own band is not widened
    assert set(get_args(HealthBand)) == _values(module.BANDS_0042)


def test_statements_drop_and_add_in_one_alter_then_validate() -> None:
    module = _module("0049_v2_unknown_scan_refresh")
    names = [name for _t, name, *_ in module.CHECKS]
    for down in (False, True):
        a1 = module._a1_statements(down=down)
        assert len(a1) == 2  # one ALTER per table
        joined = "\n".join(a1)
        for name in names:
            assert f"DROP CONSTRAINT IF EXISTS {name}, ADD CONSTRAINT {name} CHECK" in joined
        assert joined.count("NOT VALID") == len(names)
    assert module._a2_statements() == [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, name, *_ in module.CHECKS
    ]
