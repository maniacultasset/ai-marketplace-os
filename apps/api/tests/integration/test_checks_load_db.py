"""V2 M1-04: `checks load` against a real database (a scratch database at the Alembic head, so the
seed's real categories never meet the shared test database, whose definition rows can never be
deleted). The seed loads (14 pairs, 70 dimensions, 476 checks, all current, one audit row per
promoted check); loading it again writes nothing; a weight change loads as `checks_version` 2 and
moves the whole pair, a check left out of v2 included; changed content under a stored version
refuses the whole file and writes nothing; the repository then answers v2 as a valid engine
request; the CLI prints its one line."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from .conftest import ScratchDb
from .integrity_support import scalar

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

MakeConfig = Callable[[Path | None], Config]


def _run(url: str, pairs: Sequence[Any]) -> tuple[int, int, int]:
    from app.db.platform_loads import load_checks
    from sqlalchemy.ext.asyncio import create_async_engine

    async def go() -> tuple[int, int, int]:
        engine = create_async_engine(url)
        try:
            counts = await load_checks(engine, pairs)
        finally:
            await engine.dispose()
        return counts.inserted, counts.unchanged, counts.promoted

    return asyncio.run(go())


def _seed() -> dict[str, Any]:
    from app.db.platform_loads import CHECKS_PATH

    data: dict[str, Any] = json.loads(CHECKS_PATH.read_text(encoding="utf-8"))
    return data


def _file(tmp_path: Path, data: dict[str, Any], name: str = "checks.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _version_2(data: dict[str, Any], *, drop: str | None = None) -> dict[str, Any]:
    """The seed plus a `checks_version` 2 set for Amazon tshirts: T 10, K 50 (still 100), and
    optionally one check left out (its weight moved to a sibling so the dimension stays 100)."""
    v1 = data["sets"][0]
    v2 = json.loads(json.dumps(v1))
    v2.update(checks_version=2, marketplaces=["amazon"], categories=["tshirts"])
    # a past date: `effective_from` is recorded, not scheduled (a loaded highest version is current
    # at once), so a test must not pin a future-dated version as current
    v2["effective_from"] = "2026-12-09T06:00:00+05:30"
    # an Amazon-only set may name no other marketplace's applicability (K06's Flipkart rule)
    for check in v2["checks"]:
        by_marketplace = check.get("applicability_by_marketplace")
        if by_marketplace:
            check["applicability_by_marketplace"] = {
                m: rule for m, rule in by_marketplace.items() if m in v2["marketplaces"]
            }
    for dim in v2["dimensions"]:
        dim["weight"] = {"T": "10", "K": "50"}.get(dim["dimension"], dim["weight"])
    if drop is not None:
        gone = next(c for c in v2["checks"] if c["check_id"] == drop)
        v2["checks"].remove(gone)
        sibling = next(c for c in v2["checks"] if c["check_id"][0] == drop[0])
        sibling["weight"] = str(Decimal(sibling["weight"]) + Decimal(gone["weight"]))
    return {"sets": [v1, v2]}


def test_seed_loads_once_then_is_a_no_op(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    from app.db.platform_loads import load_check_file

    command.upgrade(alembic_env(None), "head")
    pairs = load_check_file()
    assert _run(scratch_db.url, pairs) == (14, 0, 14)
    assert _run(scratch_db.url, pairs) == (0, 14, 0)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT count(*) FROM evaluation_dimensions WHERE is_current") == 70
        assert scalar(conn, "SELECT count(*) FROM evaluation_checks WHERE is_current") == 476
        assert scalar(conn, "SELECT count(*) FROM evaluation_checks") == 476
        assert (
            scalar(conn, "SELECT count(*) FROM audit_log WHERE entity_type = 'evaluation_checks'")
            == 476
        )
        k06 = conn.execute(
            "SELECT marketplace, applicability FROM evaluation_checks "
            "WHERE check_id = 'K06' AND category = 'tshirts' ORDER BY marketplace"
        ).fetchall()
        assert k06[0] == ("amazon", None)
        assert k06[1][1]["applicable"] is False
        assert (
            scalar(
                conn,
                "SELECT owner_check_id FROM evaluation_checks "
                "WHERE check_id = 'T07' AND marketplace = 'amazon' AND category = 'jeans'",
            )
            == "C03"
        )


def test_weight_change_is_version_2_for_the_whole_pair(
    alembic_env: MakeConfig, scratch_db: ScratchDb, tmp_path: Path
) -> None:
    from app.db.platform_loads import load_check_file
    from app.repositories.evaluation_defs import EvaluationDefsRepository
    from mkos_schemas.health import EvaluateRequest, HealthListing, HealthListingRef
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    command.upgrade(alembic_env(None), "head")
    seed = _seed()
    assert _run(scratch_db.url, load_check_file()) == (14, 0, 14)
    pairs = load_check_file(_file(tmp_path, _version_2(seed, drop="T08")))
    assert _run(scratch_db.url, pairs) == (1, 14, 1)
    assert _run(scratch_db.url, pairs) == (0, 15, 0)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        current = conn.execute(
            "SELECT DISTINCT checks_version FROM evaluation_checks WHERE marketplace = 'amazon' "
            "AND category = 'tshirts' AND is_current"
        ).fetchall()
        assert current == [(2,)]
        assert not scalar(
            conn,
            "SELECT count(*) FROM evaluation_checks WHERE marketplace = 'amazon' "
            "AND category = 'tshirts' AND check_id = 'T08' AND is_current",
        )
        # the other pairs did not move
        assert (
            scalar(
                conn,
                "SELECT max(checks_version) FROM evaluation_checks WHERE is_current "
                "AND NOT (marketplace = 'amazon' AND category = 'tshirts')",
            )
            == 1
        )

    async def read() -> Any:
        engine = create_async_engine(scratch_db.url)
        try:
            async with AsyncSession(engine) as session:
                return await EvaluationDefsRepository(session).current("amazon", "tshirts")
        finally:
            await engine.dispose()

    defs = asyncio.run(read())
    assert defs is not None and defs.checks_version == 2
    assert {d.dimension: d.weight for d in defs.dimensions}["K"] == Decimal(50)
    assert "T08" not in {c.check_id for c in defs.checks}
    pair = next(p for p in pairs if p.checks_version == 2)
    EvaluateRequest(  # the stored rows are still a valid engine request
        request_id="db-test",
        tenant_id=uuid.UUID(int=1),
        as_of=pair.dimensions[0].effective_from,
        listing=HealthListing(source="kuinn_draft", marketplace="amazon"),
        ref=HealthListingRef(
            source="kuinn_draft",
            listing_version_id=uuid.UUID(int=2),
            marketplace="amazon",
            category="tshirts",
        ),
        checks_version=defs.checks_version,
        dimensions=list(defs.dimensions),
        checks=list(defs.checks),
    )


def test_changed_content_under_a_stored_version_writes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb, tmp_path: Path
) -> None:
    from app.db.platform_loads import ChecksConflict, load_check_file

    command.upgrade(alembic_env(None), "head")
    seed = _seed()
    pairs = load_check_file()
    _run(scratch_db.url, pairs)
    # a new pair version AND an edited stored one in the same file: nothing of it lands
    edited = _version_2(seed)
    for dim in edited["sets"][0]["dimensions"]:
        dim["weight"] = {"T": "25", "K": "35"}.get(dim["dimension"], dim["weight"])
    with pytest.raises(ChecksConflict):
        _run(scratch_db.url, load_check_file(_file(tmp_path, edited)))
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT count(*) FROM evaluation_checks") == 476
        assert scalar(conn, "SELECT max(checks_version) FROM evaluation_dimensions") == 1


def test_cli_checks_load_prints_one_line(
    alembic_env: MakeConfig,
    scratch_db: ScratchDb,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app import cli

    command.upgrade(alembic_env(None), "head")
    capsys.readouterr()
    assert cli.main(["checks", "load"]) == 0
    assert capsys.readouterr().out == "checks load: ok (14 inserted, 0 unchanged, 14 promoted)\n"
    assert cli.main(["checks", "load"]) == 0
    assert capsys.readouterr().out == "checks load: ok (0 inserted, 14 unchanged, 0 promoted)\n"
    edited = _seed()
    edited["sets"][0]["dimensions"][0]["name"] = "Product title"
    assert cli.main(["checks", "load", "--file", str(_file(tmp_path, edited))]) == 1
    assert "refused: amazon/ethnic_wear_kurta_sets v1" in capsys.readouterr().err


def test_app_roles_only_read_the_definitions(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    from app.db.platform_loads import load_check_file

    command.upgrade(alembic_env(None), "head")
    _run(scratch_db.url, load_check_file())
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute("SET ROLE app_rw")
        assert scalar(conn, "SELECT count(*) FROM evaluation_checks WHERE is_current") == 476
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE evaluation_checks SET is_current = false")


def test_w3c_25_a_new_health_scored_row_inserts_only_its_pairs(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """W3C-25 [DB]: after the seed, a registry with one more `health_scored` row inserts that
    row's two pairs (the seed's check count per pair, read, never a literal) and changes nothing
    else; a `health_scored: false` row adds none; a changed stored row is still refused."""
    from app.db.platform_loads import ChecksConflict, load_check_file
    from tests.unit.test_checks_load import _registry_with

    command.upgrade(alembic_env(None), "head")
    seeded = load_check_file()
    assert _run(scratch_db.url, seeded) == (14, 0, 14)
    per_pair = len(seeded[0].checks)
    assert _run(scratch_db.url, load_check_file(reg=_registry_with(health_scored=False))) == (
        0,
        14,
        0,
    )
    grown = load_check_file(reg=_registry_with(health_scored=True))
    assert _run(scratch_db.url, grown) == (2, 14, 2)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM evaluation_checks WHERE category = 'probe_scoped'")
            == 2 * per_pair
        )
        assert scalar(conn, "SELECT count(*) FROM evaluation_checks") == 16 * per_pair
    changed = _seed()
    for dim in changed["sets"][0]["dimensions"]:
        dim["name"] = dim["name"] + " (edited)"
    from app.db.platform_loads import CheckFile, expand_check_file

    with pytest.raises(ChecksConflict):
        _run(scratch_db.url, expand_check_file(CheckFile.model_validate(changed)))
