"""PROD-READS: `ops v2-reads` without a database: its lines, what counts as a problem, the exit
codes and the arguments. The SQL is the [DB] file `tests/integration/test_cli_v2_reads.py`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app import cli
from app.core.category_registry import registry
from app.repositories import v2_reads as reads
from app.repositories.fix_check_stats import FixCheckStats
from app.repositories.v2_reads import V2Reads, problems

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
# six real types and the placeholder of the general family (`other_clothing`)
SEVEN = ("KURTA", "LAMP", "NOT_CONFIRMED", "PANTS", "SHIRT", "SHORTS", "SKIRT")
CLEAN = V2Reads(SEVEN, 0, FixCheckStats(4, 0, 2), 3, (("health-0.13.0", 7),))


def test_the_registry_names_the_seven_types() -> None:
    assert tuple(sorted(registry().product_types.amazon)) == SEVEN


@pytest.mark.parametrize(
    ("found", "said"),
    [
        (CLEAN, []),
        (replace(CLEAN, product_types=()), []),
        # approved before the checks existed, or waiting for proof: a number, not a problem
        (replace(CLEAN, fixes=FixCheckStats(0, 0, 9), published_fixes=40), []),
        # no keyword set yet, or one of another engine: a number to read, not a problem
        (replace(CLEAN, keyword_sets=()), []),
        (replace(CLEAN, keyword_sets=(("health-0.11.0", 1),)), []),
        (replace(CLEAN, product_types=(*SEVEN, "HAT", "SARI")), ["HAT, SARI"]),
        (replace(CLEAN, fee_tables=1), ["fee table"]),
        (replace(CLEAN, fixes=FixCheckStats(4, 1, 0)), ["without a passed check round"]),
        (
            V2Reads(("HAT",), 2, FixCheckStats(1, 1, 0), 0, ()),
            ["HAT", "fee table", "without a passed check round"],
        ),
    ],
)
def test_problems(found: V2Reads, said: list[str]) -> None:
    got = problems(found, SEVEN)
    assert len(got) == len(said)
    assert all(part in line for part, line in zip(said, got, strict=True))


def _scope(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
    from app.db import session as db_session

    seen: list[Any] = []

    @asynccontextmanager
    async def scope() -> AsyncIterator[str]:
        yield "platform-session"

    async def read(session: Any, since: datetime) -> Any:
        seen.append((session, since))
        if isinstance(result, Exception):
            raise result
        return result

    async def dispose() -> None:
        seen.append("disposed")

    monkeypatch.setattr(db_session, "platform_scope", scope)
    monkeypatch.setattr(db_session, "dispose_engine", dispose)
    monkeypatch.setattr(reads, "v2_reads", read)
    return seen


async def test_a_clean_read_prints_the_counts_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _scope(monkeypatch, CLEAN)
    assert await cli.run_v2_reads(60, now=NOW) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out == (
        "amazon product types\tKURTA, LAMP, NOT_CONFIRMED, PANTS, SHIRT, SHORTS, SKIRT\n"
        "fee tables\t0\n"
        "approved\t4\n"
        "approved without a passed check round\t0\n"
        "approved before the checks existed\t2\n"
        "published fixes waiting for proof\t3\n"
        "keyword sets by engine\thealth-0.13.0 7\n"
    )
    assert out.err == "ops v2-reads: 0 problem(s), approvals over 60 day(s)\n"
    assert seen == [("platform-session", NOW - timedelta(days=60)), "disposed"]


async def test_a_problem_still_prints_the_counts_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _scope(monkeypatch, replace(CLEAN, fee_tables=2))
    assert await cli.run_v2_reads(60, now=NOW) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert "fee tables\t2\n" in out.out and "a fee table exists" in out.err


async def test_a_failure_names_the_class_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _scope(monkeypatch, RuntimeError("postgresql://user:secret@host/db"))
    assert await cli.run_v2_reads(60, now=NOW) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.err.startswith("ops v2-reads: failed (RuntimeError") and "secret" not in out.err
    assert out.out == "" and seen[-1] == "disposed"


def test_arguments() -> None:
    assert cli.build_parser().parse_args(["ops", "v2-reads"]).days == 60
    for bad in ("0", "366", "x"):
        with pytest.raises(SystemExit) as stopped:
            cli.main(["ops", "v2-reads", "--days", bad])
        assert stopped.value.code == 2


def test_the_sql_reads_no_id() -> None:
    for statement in (
        reads._TYPES,
        reads._FEE_TABLES,
        reads._PUBLISHED,
        reads._KEYWORD_SETS,
    ):
        assert "tenant_id" not in str(statement) and "listing_id" not in str(statement)
