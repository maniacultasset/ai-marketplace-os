"""W3C-39 (v2-7 T26): `categories requests [--since DAYS]` parsing and output, no database.
The read itself (two tenants, the fold, `--since`, no tenant id) is the [DB] file
`tests/integration/test_cli_category_requests.py`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app import cli
from app.repositories import category_request_stats as stats
from app.repositories.category_request_stats import FOLDED, RequestCount

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test_default_is_30_days() -> None:
    args = cli.build_parser().parse_args(["categories", "requests"])
    assert (args.group, args.command, args.since) == ("categories", "requests", 30)


@pytest.mark.parametrize("value", ["1", "365"])
def test_since_bounds(value: str) -> None:
    args = cli.build_parser().parse_args(["categories", "requests", "--since", value])
    assert args.since == int(value)


@pytest.mark.parametrize("value", ["0", "366", "abc", "-1", "1.5"])
def test_bad_since_is_exit_2(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["categories", "requests", "--since", value])
    assert stopped.value.code == 2
    assert "--since" in capsys.readouterr().err


def test_another_action_is_refused() -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["categories", "delete"])
    assert stopped.value.code == 2


def test_ordered_puts_the_fold_last() -> None:
    rows = [
        RequestCount(FOLDED, 9, 9),
        RequestCount("ghagra", 2, 2),
        RequestCount("nehru jackets", 5, 3),
        RequestCount("bandhgala", 2, 2),
    ]
    assert [r.words_key for r in stats.ordered(rows)] == [
        "nehru jackets",
        "bandhgala",
        "ghagra",
        FOLDED,
    ]


def _scope(monkeypatch: pytest.MonkeyPatch, seen: list[Any], result: Any) -> None:
    from app.db import session as db_session

    @asynccontextmanager
    async def scope() -> AsyncIterator[str]:
        yield "platform-session"

    async def counts(session: Any, since: datetime) -> Any:
        seen.append((session, since))
        if isinstance(result, Exception):
            raise result
        return result

    async def dispose() -> None:
        seen.append("disposed")

    monkeypatch.setattr(db_session, "platform_scope", scope)
    monkeypatch.setattr(db_session, "dispose_engine", dispose)
    monkeypatch.setattr(stats, "counts", counts)


async def test_prints_tab_lines_through_platform_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []
    rows = [RequestCount("nehru jackets", 5, 3), RequestCount(FOLDED, 4, 4)]
    _scope(monkeypatch, seen, rows)
    assert await cli.run_category_requests(7, now=NOW) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out == "nehru jackets\t5\t3\n(other, single tenant)\t4\t4\n"
    assert out.err == "categories requests: 2 line(s) over 7 day(s)\n"
    assert seen == [("platform-session", NOW - timedelta(days=7)), "disposed"]


async def test_a_failure_names_the_class_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []
    _scope(monkeypatch, seen, RuntimeError("postgresql://user:secret@host/db"))
    assert await cli.run_category_requests(30, now=NOW) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    assert err.startswith("categories requests: failed (RuntimeError")
    assert "secret" not in err
    assert seen[-1] == "disposed"


def test_the_read_names_no_tenant_column() -> None:
    sql = str(stats._COUNTS)
    assert "category_request_counts" in sql
    assert "tenant_id" not in sql and "product_id" not in sql
