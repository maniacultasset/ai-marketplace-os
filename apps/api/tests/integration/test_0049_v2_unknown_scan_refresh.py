"""Revision 0049_v2_unknown_scan_refresh (owner-approved 3.0.0 values, 10 Dec): the single head,
the round trip of the three widened CHECKs (from the parent's lists, read live), each CHECK
validated, the new values written and an unknown value still refused, and the guarded downgrade."""

from __future__ import annotations

import re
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

PREVIOUS = "0046_v2_week1_v11"
REVISION = "0049_v2_unknown_scan_refresh"
NEW_VALUES = {
    "ck_health_scans_band": "insufficient_data",
    "ck_health_scans_compliance_state": "unknown",
    "ck_listing_snapshots_origin": "scan_refresh",
}


def _members(conn: Conn) -> dict[str, set[str]]:
    lists = {}
    for name in NEW_VALUES:
        definition = scalar(
            conn,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
            (name,),
        )
        lists[name] = set(re.findall(r"'([a-z_]+)'", str(definition)))
    return lists


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def test_chained_on_0046() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 2 0047_v2_market_data sits on top (`test_0047_v2_market_data.py`)
    assert REVISION in {r.revision for r in script.walk_revisions()}
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_upgrade_downgrade_upgrade_widens_three_checks(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        parent = _members(conn)
    for name, value in NEW_VALUES.items():
        assert value not in parent[name], name
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _members(conn) == {name: parent[name] | {v} for name, v in NEW_VALUES.items()}
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _members(conn) == parent
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_every_0049_constraint_is_validated(db: Conn) -> None:
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE NOT convalidated AND conname = ANY (%s)",
        (list(NEW_VALUES),),
    ).fetchall()
    assert rows == []


def test_new_values_are_written_and_others_still_refused(db: Conn) -> None:
    tenant = f.tenant(db)
    # an `unavailable` scan may carry a band; `insufficient_data` has no gate (ck_health_scans_critical)
    f.health_scan(
        db, tenant, band="insufficient_data", compliance_state="unknown", compliance_coverage="0"
    )
    account = f.marketplace_account(db, tenant)  # one live account per tenant and marketplace
    f.listing_snapshot(db, tenant, account, origin="scan_refresh")
    with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
        f.health_scan(db, tenant, band="not_enough_data")
    assert refused.value.diag.constraint_name == "ck_health_scans_band"
    with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
        f.listing_snapshot(db, tenant, account, origin="refresh")
    assert refused.value.diag.constraint_name == "ck_listing_snapshots_origin"


def _thin_scan(conn: Conn) -> None:
    f.health_scan(conn, f.tenant(conn), band="insufficient_data")


def _unknown_compliance(conn: Conn) -> None:
    f.health_scan(conn, f.tenant(conn), compliance_state="unknown", compliance_coverage="0")


def _refreshed_snapshot(conn: Conn) -> None:
    tenant = f.tenant(conn)
    f.listing_snapshot(conn, tenant, f.marketplace_account(conn, tenant), origin="scan_refresh")


@pytest.mark.parametrize("make", [_thin_scan, _unknown_compliance, _refreshed_snapshot])
def test_downgrade_refuses_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb, make: Callable[[Conn], None]
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        make(conn)
        before = _members(conn)
    with pytest.raises(Exception, match="0049 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _members(conn) == before
