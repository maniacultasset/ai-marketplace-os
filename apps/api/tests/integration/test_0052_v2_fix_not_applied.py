"""Revision 0052_v2_fix_not_applied: the single head, the round trip (the event lists, the moves
CHECK and the 4 edges back to the parent's, read live), every CHECK validated, a rerun of the
edges a no-op, and the guarded downgrade."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from . import factories as f
from .conftest import ScratchDb, sync_dictionary_on
from .integrity_support import scalar

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0050_v2_competitor_snapshots"
REVISION = "0052_v2_fix_not_applied"
CHECKS = (
    "ck_listings_last_event",
    "ck_listing_status_transitions_event",
    "ck_listing_status_transitions_moves",
)


def _shape(conn: Conn) -> dict[str, Any]:
    defs = {
        name: str(
            scalar(conn, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
                   (name,))
        )
        for name in CHECKS
    }  # fmt: skip
    edges = conn.execute(
        "SELECT from_status, to_status, event, actor, requires_current_approval, voids_approval,"
        " allowed_reasons, requires_from_reason FROM listing_status_transitions"
        " ORDER BY 1, 2, 3"
    ).fetchall()
    # `allowed_reasons` reads as a list: a tuple, so the edges can go in a set
    edges = [tuple(tuple(v) if isinstance(v, list) else v for v in e) for e in edges]
    return {"checks": defs, "edges": edges}


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def test_single_head_chained_on_0050() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 4 0051_v2_fee_tables sits on top, re-parented onto 0052
    # (`test_0051_v2_fee_tables.py`)
    assert script.get_heads() == ["0051_v2_fee_tables"]
    above = script.get_revision("0051_v2_fee_tables")
    assert above is not None and above.down_revision == REVISION
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
    assert all("fix_not_applied" not in d for d in before["checks"].values())
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        added = sorted(set(after["edges"]) - set(before["edges"]))
        assert [e[:3] for e in added] == [
            ("failed", "blocked", "fix_not_applied"),
            ("failed", "failed", "fix_not_applied"),
            ("generating", "blocked", "fix_not_applied"),
            ("generating", "failed", "fix_not_applied"),
        ]
        assert set(before["edges"]) <= set(after["edges"])
        assert all(e[3] == "worker" and e[4] is False and e[5] is False for e in added)
        for name in CHECKS:
            assert "fix_not_applied" in after["checks"][name], name
        invalid = conn.execute(
            "SELECT conname FROM pg_constraint WHERE NOT convalidated AND conname = ANY (%s)",
            (list(CHECKS),),
        ).fetchall()
        assert invalid == []
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == before
        assert _version(conn) == PREVIOUS
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; the Week 4 0051 sits on top and the ORM mirrors both
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_downgrade_refuses_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        listing = f.listing(conn, f.tenant(conn))
        conn.execute("UPDATE listings SET last_event = 'fix_not_applied' WHERE id = %s", (listing,))
        before = _shape(conn)
    with pytest.raises(Exception, match="0052 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before
        conn.execute("UPDATE listings SET last_event = 'create' WHERE id = %s", (listing,))
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, "head")
