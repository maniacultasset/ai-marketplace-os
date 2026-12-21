"""W4-R06 (v2-8 T15a): `v2 pilot-tenants [--ids ID,ID]` parsing and output, no database.
The read itself (a real tenant row, an unknown id, no write) is the [DB] file
`tests/integration/test_cli_v2_pilot_tenants.py`."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from app import cli

PILOT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")


def test_parses_with_and_without_ids() -> None:
    args = cli.build_parser().parse_args(["v2", "pilot-tenants"])
    assert (args.group, args.command, args.ids) == ("v2", "pilot-tenants", None)
    args = cli.build_parser().parse_args(["v2", "pilot-tenants", "--ids", f"{OTHER}, {PILOT},"])
    assert args.ids == frozenset({PILOT, OTHER})


@pytest.mark.parametrize("value", ["not-a-uuid", f"{PILOT},x"])
def test_bad_ids_are_exit_2(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["v2", "pilot-tenants", "--ids", value])
    assert stopped.value.code == 2
    assert "--ids" in capsys.readouterr().err


def test_another_action_is_refused() -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["v2", "flip"])
    assert stopped.value.code == 2


def test_main_runs_the_read_never_a_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    async def pilots(ids: Any) -> int:
        seen.append(ids)
        return cli.EXIT_OK

    def migrate(_config: Any) -> int:
        raise AssertionError("v2 pilot-tenants ran a migration")

    monkeypatch.setattr(cli, "run_pilot_tenants", pilots)
    monkeypatch.setattr(cli, "run_migrate", migrate)
    assert cli.main(["v2", "pilot-tenants", "--ids", str(PILOT)]) == cli.EXIT_OK
    assert seen == [frozenset({PILOT})]


def _scope(monkeypatch: pytest.MonkeyPatch, seen: list[Any], result: Any) -> None:
    from app.db import session as db_session

    class Found:
        def all(self) -> Any:
            return result

    class Session:
        async def execute(self, query: Any) -> Found:
            seen.append(str(query))
            if isinstance(result, Exception):
                raise result
            return Found()

    @asynccontextmanager
    async def scope() -> AsyncIterator[Session]:
        yield Session()

    async def dispose() -> None:
        seen.append("disposed")

    monkeypatch.setattr(db_session, "platform_scope", scope)
    monkeypatch.setattr(db_session, "dispose_engine", dispose)


async def test_prints_id_and_slug_in_id_order(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []
    _scope(monkeypatch, seen, [(OTHER, "bharat"), (PILOT, "staff")])
    assert await cli.run_pilot_tenants(frozenset({OTHER, PILOT})) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out == f"{PILOT}\tstaff\n{OTHER}\tbharat\n"
    assert out.err == "v2 pilot-tenants: 2 listed, 0 unknown\n"
    # a read of the id and slug only
    assert seen[0].startswith("SELECT tenants.id, tenants.slug \nFROM tenants")
    assert seen[-1] == "disposed"


async def test_an_unknown_id_is_named_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _scope(monkeypatch, [], [(PILOT, "staff")])
    assert await cli.run_pilot_tenants(frozenset({PILOT, OTHER})) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.out == f"{PILOT}\tstaff\n"
    assert out.err == (
        f"v2 pilot-tenants: unknown tenant {OTHER}\nv2 pilot-tenants: 2 listed, 1 unknown\n"
    )


async def test_reads_the_setting_when_no_ids_are_given(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core import config

    class Settings:
        v2_pilot_tenant_ids = frozenset({PILOT})

    monkeypatch.setattr(config, "get_settings", lambda: Settings())
    _scope(monkeypatch, [], [(PILOT, "staff")])
    assert await cli.run_pilot_tenants() == cli.EXIT_OK
    assert capsys.readouterr().out == f"{PILOT}\tstaff\n"


async def test_an_empty_list_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []
    _scope(monkeypatch, seen, AssertionError("no read for an empty list"))
    assert await cli.run_pilot_tenants(frozenset()) == cli.EXIT_OK
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "v2 pilot-tenants: 0 listed, 0 unknown\n")
    assert seen == []


async def test_a_failure_names_the_class_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []
    _scope(monkeypatch, seen, RuntimeError("postgresql://user:secret@host/db"))
    assert await cli.run_pilot_tenants(frozenset({PILOT})) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("v2 pilot-tenants: failed (RuntimeError")
    assert "secret" not in out.err
    assert seen[-1] == "disposed"
