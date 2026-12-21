"""W4-R06 [DB] (v2-8 T15a): `python -m app.cli v2 pilot-tenants [--ids ...]` reads the tenants
table through `platform_scope()`: a listed tenant prints its id and slug, an id with no tenant
row is named on stderr and exits 1, the setting `V2_PILOT_TENANT_IDS` is the default list, and
nothing is written."""

from __future__ import annotations

import uuid

import pytest
from app import cli

from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]


def _counts(jw: JobWorld) -> tuple[object, ...]:
    row = jw.conn.execute(
        "SELECT (SELECT count(*) FROM tenants), (SELECT count(*) FROM audit_log)"
    ).fetchone()
    assert row
    return tuple(row)


async def test_prints_id_and_slug_of_each_listed_tenant(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    before = _counts(jobs_db)
    assert await cli.run_pilot_tenants(frozenset({acme, bharat})) == cli.EXIT_OK
    out = capsys.readouterr()
    lines = sorted([(str(acme), "acme"), (str(bharat), "bharat")])
    assert out.out == "".join(f"{tid}\t{slug}\n" for tid, slug in lines)
    assert out.err == "v2 pilot-tenants: 2 listed, 0 unknown\n"
    assert _counts(jobs_db) == before


async def test_an_unknown_id_exits_1(jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]) -> None:
    acme, ghost = jobs_db.tenant("acme"), uuid.uuid4()
    assert await cli.run_pilot_tenants(frozenset({acme, ghost})) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.out == f"{acme}\tacme\n"
    assert f"v2 pilot-tenants: unknown tenant {ghost}\n" in out.err


def test_main_reads_the_setting(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core.config import get_settings

    acme = jobs_db.tenant("acme")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(acme))
    get_settings.cache_clear()
    try:
        assert cli.main(["v2", "pilot-tenants"]) == cli.EXIT_OK
    finally:
        get_settings.cache_clear()
    assert capsys.readouterr().out == f"{acme}\tacme\n"
