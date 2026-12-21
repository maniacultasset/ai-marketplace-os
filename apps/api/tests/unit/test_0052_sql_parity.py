"""0052 (a rejected fix puts its listing back) without a database: one head, chained on 0050;
the down event list is 0022's and the up list adds exactly `fix_not_applied`; the moves CHECK
is 0004's plus `failed -> failed` on that event only; each edge's reasons are the target
status's `ck_status_reason` values (0002); no edge needs or voids an approval."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
REVISION = "0052_v2_fix_not_applied"


def _module(stem: str = REVISION) -> Any:
    path = ALEMBIC / "versions" / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(f"rev_{stem[:4]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _values(text: str) -> list[str]:
    return re.findall(r"'([a-z_]+)'", text)


def test_single_head_chained_on_0050() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 4 0051_v2_fee_tables sits on top, re-parented onto 0052 (`test_0051_sql_parity.py`)
    assert script.get_heads() == ["0051_v2_fee_tables"]
    above = script.get_revision("0051_v2_fee_tables")
    assert above is not None and above.down_revision == REVISION
    assert _module().down_revision == "0050_v2_competitor_snapshots"


def test_down_events_are_0022_and_up_adds_one() -> None:
    module = _module()
    sql = (ALEMBIC / "sql" / "0022" / "01_status.up.sql").read_text(encoding="utf-8")
    for name in ("ck_listing_status_transitions_event", "ck_listings_last_event"):
        found = re.search(rf"CONSTRAINT {name} CHECK \(\w+ IN \(([^)]*)\)\)", sql)
        assert found is not None, name
        assert _values(found.group(1)) == list(module.EVENTS_0022), name
    assert list(module.EVENTS) == [*module.EVENTS_0022, "fix_not_applied"]


def test_moves_check_is_0004_plus_failed_on_the_event() -> None:
    module = _module()
    sql = (ALEMBIC / "sql" / "0004" / "01_transitions.up.sql").read_text(encoding="utf-8")
    found = re.search(r"ck_listing_status_transitions_moves CHECK \((.*?)\),\n", sql, re.S)
    assert found is not None
    assert " ".join(found.group(1).split()) == module.MOVES_0004
    assert module.MOVES == (
        module.MOVES_0004 + " OR (from_status = 'failed' AND event = 'fix_not_applied')"
    )


def test_edge_reasons_are_the_status_reasons() -> None:
    module = _module()
    src = (ALEMBIC / "versions" / "0002_listing_pipeline.py").read_text(encoding="utf-8")
    blocked = re.search(r"WHEN 'blocked' THEN status_reason IN \(([^)]*)\)", src)
    failed = re.search(r"WHEN 'failed' THEN status_reason IN \(([^)]*)\)", src)
    assert blocked is not None and failed is not None
    assert list(module.BLOCKED_REASONS) == _values(blocked.group(1))
    assert list(module.FAILED_REASONS) == _values(failed.group(1))
    edges = {(src, to): (allowed, need) for src, to, allowed, need in module.EDGES}
    assert edges == {
        ("generating", "blocked"): (module.BLOCKED_REASONS, None),
        ("generating", "failed"): (module.FAILED_REASONS, None),
        ("failed", "blocked"): (module.BLOCKED_REASONS, ("generation_failed",)),
        ("failed", "failed"): (module.REPAIR_FAILED_REASONS, ("generation_failed",)),
    }
    assert "generation_failed" not in module.REPAIR_FAILED_REASONS


def test_statements() -> None:
    module = _module()
    insert = module._edges_insert()
    assert insert.count("'fix_not_applied', 'worker', false, false") == 4
    assert insert.endswith("ON CONFLICT (from_status, to_status, event) DO NOTHING")
    for down in (False, True):
        a1 = module._a1_statements(down=down)
        assert len(a1) == 2  # one ALTER per table
        joined = "\n".join(a1)
        assert joined.count("NOT VALID") == 3
        assert ("fix_not_applied" in joined) is not down
    assert len(module._a2_statements()) == 3
    assert "fix_not_applied" in module.REFUSE and "GRD01" in module.REFUSE
