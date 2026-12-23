"""MET-14 [DB]: `ops fix-checks` counts the approved Listing Health fixes with no passed check round.
Rows are written with triggers off, because the 0046 guard refuses most of the bad ones: the count
must see them if they ever appear."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app import cli
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _fix(jw: JobWorld, slug: str, *steps: tuple[str, dict[str, Any]]) -> None:
    """A fix with these events in order; `own` True puts its after-version on a validation."""
    tenant, listing, after = jw.tenant(slug), uuid.uuid4(), uuid.uuid4()
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        fix = f.optimization_version(
            jw.conn,
            tenant,
            listing,
            uuid.uuid4(),
            uuid.uuid4(),
            after_version_id=after,
            after_digest=bytes([8]) * 32,
        )
        for kind, given in steps:
            columns = dict(given)
            if kind == "validation":
                own = columns.pop("own", True)
                columns |= {
                    "round": 1,
                    "validation": Jsonb({"passed": columns["passed"]}),
                    "version_id": after if own else uuid.uuid4(),
                }
            f.fix_event(
                jw.conn, tenant, fix, listing, kind=kind, **{"reason_code": None, **columns}
            )


PASSED = ("validation", {"passed": True})
FAILED = ("validation", {"passed": False})
APPROVED = ("state", {"to_state": "approved"})


def _counts(out: str) -> list[int]:
    return [int(line.split("\t")[1]) for line in out.splitlines()]


async def test_counts_approvals_without_a_passed_round(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    _fix(jobs_db, "acme", FAILED, PASSED, APPROVED)
    _fix(jobs_db, "bharat", PASSED, APPROVED)
    _fix(jobs_db, "acme", PASSED)  # never approved
    assert await cli.run_fix_checks(30) == cli.EXIT_OK
    assert _counts(capsys.readouterr().out) == [2, 0, 0]

    _fix(jobs_db, "acme", APPROVED)  # no round at all
    _fix(jobs_db, "acme", FAILED, APPROVED)
    _fix(jobs_db, "bharat", APPROVED, PASSED)  # checked only afterwards
    _fix(jobs_db, "bharat", ("validation", {"passed": True, "own": False}), APPROVED)
    _fix(jobs_db, "acme", ("state", {"to_state": "approved", "reason_code": "backfilled_0046"}))
    old = datetime.now(UTC) - timedelta(days=40)
    _fix(jobs_db, "acme", ("state", {"to_state": "approved", "created_at": old}))
    assert await cli.run_fix_checks(30) == cli.EXIT_OK
    out = capsys.readouterr()
    assert _counts(out.out) == [6, 4, 1]
    assert "approved without a passed check round\t4\n" in out.out
    assert not UUID_RE.search(out.out + out.err)


def test_main_parses_and_runs(jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["ops", "fix-checks", "--days", "365"]) == cli.EXIT_OK
    assert _counts(capsys.readouterr().out) == [0, 0, 0]
    for bad in ("0", "366", "x"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["ops", "fix-checks", "--days", bad])
