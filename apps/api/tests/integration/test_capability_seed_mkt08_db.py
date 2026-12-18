"""MKT-08 (with W3CA-06) against a scratch database: the one capability seed change.

The Week 1 seed (as 0046 shipped it) loads 45 cells. The new seed changes only text: the 27
staged cells gain a `restrictions` note and the Amazon `read_offer` and `catalog_search` cells
gain `restrictions` and `fields`. Versions are per cell (`capabilities load`), so the load
inserts exactly those 29 cells as their next version, leaves the other 16 unchanged, and a rerun
is a no-op. Access and status stay as they were (45 cells, test_launch_matrix)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from .conftest import ScratchDb

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

STAGED = ("myntra", "meesho", "nykaa")
AMAZON_TEXT = ("read_offer", "catalog_search")


def _changed(marketplace: str, capability: str) -> bool:
    return marketplace in STAGED or (marketplace == "amazon" and capability in AMAZON_TEXT)


def _week1(entries: list[Any]) -> list[Any]:
    """The seed as 0046 shipped it: the 29 changed cells without their new text."""
    out = []
    for entry in entries:
        rows = [
            (
                row.model_copy(update={"restrictions": None, "fields": []})
                if _changed(entry.marketplace.value, row.capability)
                else row
            )
            for row in entry.capabilities
        ]
        out.append(entry.model_copy(update={"capabilities": rows}))
    return out


def test_the_new_seed_versions_exactly_the_29_text_cells(
    alembic_env: Callable[[Path | None], Config], scratch_db: ScratchDb
) -> None:
    from app.db.platform_loads import load_capabilities, load_capability_file
    from sqlalchemy.ext.asyncio import create_async_engine

    command.upgrade(alembic_env(None), "0046_v2_week1_v11")
    entries = load_capability_file()

    def run(load: list[Any]) -> tuple[int, int]:
        async def go() -> tuple[int, int]:
            engine = create_async_engine(scratch_db.url)
            try:
                counts = await load_capabilities(engine, load)
            finally:
                await engine.dispose()
            return counts.inserted, counts.unchanged

        return asyncio.run(go())

    for entry in entries:
        for row in entry.capabilities:
            if _changed(entry.marketplace.value, row.capability):
                assert row.restrictions, (entry.marketplace, row.capability)
    assert run(_week1(entries)) == (45, 0)
    assert run(entries) == (29, 16)
    assert run(entries) == (0, 45)  # the no-op rerun the migrate job makes on every deploy
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        current = conn.execute(
            "SELECT marketplace, capability, version, access, status FROM marketplace_capabilities "
            "WHERE is_current ORDER BY 1, 2"
        ).fetchall()
    assert len(current) == 45
    for marketplace, capability, version, access, status in current:
        assert version == (2 if _changed(marketplace, capability) else 1)
        if marketplace in STAGED:
            assert (access, status) == ("no", "unsupported")
        if marketplace == "amazon" and capability in AMAZON_TEXT:
            assert (access, status) == ("yes", "api_validated")
