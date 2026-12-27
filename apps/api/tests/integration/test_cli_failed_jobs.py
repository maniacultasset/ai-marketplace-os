"""N10 [DB]: `ops failed-jobs` and `ops unknown-codes`, the two reads for a bad day: every brand,
ids, codes, counts and times only. Read-only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app import cli

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, count, insert_job, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
CANARY = "report-canary-5521"


def _ended(jw: JobWorld, slug: str, status: str, minutes_ago: int, **columns: Any) -> uuid.UUID:
    values: dict[str, Any] = {
        "status": status,
        "queue": "publish" if columns.get("kind") == "listing_publish" else "default",
        "attempt": 1,
        "finished_at": datetime.now(UTC) - timedelta(minutes=minutes_ago),
        "error_report_json": {"status": "failed", "note": CANARY},
        "payload_json": {"note": CANARY},
        **columns,
    }
    with jw.conn.transaction():  # triggers off: the publish gate asks for an approved version
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        return insert_job(jw.conn, jw.tenant(slug), **values)


async def test_failed_jobs_lists_failed_and_given_up_jobs_of_every_brand(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = f.listing(jobs_db.conn, jobs_db.tenant("acme"))
    send = _ended(
        jobs_db,
        "acme",
        "failed",
        5,
        kind="listing_publish",
        entity_type="listing",
        entity_id=listing,
        listing_id=listing,
        created_by=jobs_db.owner("acme"),
        error_code="PUBLISH_FAILED",
    )
    dead = _ended(jobs_db, "bharat", "dead_letter", 90, error_code="RETRY_EXHAUSTED")
    _ended(jobs_db, "acme", "succeeded", 5)
    _ended(jobs_db, "acme", "cancelled", 5)
    _ended(jobs_db, "acme", "failed", 60 * 24 * 3, error_code="JOB_TIMEOUT")  # before the range
    before = count(jobs_db.conn, "SELECT count(*) FROM job_runs")

    assert await cli.run_failed_jobs(1) == cli.EXIT_OK
    out = capsys.readouterr()
    # the newest is last: the log command shows the last line first
    first, last = [line.split("\t") for line in out.out.splitlines()]
    assert first[1:] == ["bharat", "bulk_import", "dead_letter", "-", "RETRY_EXHAUSTED", str(dead)]
    assert last[1:] == [
        "acme",
        "listing_publish",
        "failed",
        str(listing),
        "PUBLISH_FAILED",
        str(send),
    ]
    assert datetime.fromisoformat(last[0]) > datetime.fromisoformat(first[0])
    assert out.err == "ops failed-jobs: 2 job(s) over 1 day(s)\n"
    assert CANARY not in out.out + out.err
    assert count(jobs_db.conn, "SELECT count(*) FROM job_runs") == before


async def test_failed_jobs_says_when_it_shows_only_the_newest(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "REPORT_ROWS_MAX", 1)
    newest = _ended(jobs_db, "acme", "failed", 5, error_code="INTERNAL_ERROR")
    _ended(jobs_db, "acme", "failed", 6, error_code="INTERNAL_ERROR")
    assert await cli.run_failed_jobs(1) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out.endswith(f"\t{newest}\n") and len(out.out.splitlines()) == 1
    assert out.err == "ops failed-jobs: more than 1 job(s) over 1 day(s), only the newest shown\n"


def _code(jw: JobWorld, slug: str, code: str | None, **columns: Any) -> None:
    tenant = jw.tenant(slug)
    values: dict[str, Any] = {
        "source": "amazon_adapter",
        "field_path": "listing",
        "error_code": "MARKETPLACE_UNKNOWN_ERROR",
        "error_class": "unknown",
        "retry_class": "user_action",
        "marketplace_code": code,
        "message": CANARY,
        "raw_message": CANARY,
        "dedupe_key": f"amazon_adapter|listing|MARKETPLACE_UNKNOWN_ERROR|{code}",
        **columns,
    }
    f.listing_issue(jw.conn, tenant, f.listing(jw.conn, tenant), **values)


async def test_unknown_codes_lists_the_codes_the_error_map_does_not_know(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    _code(jobs_db, "acme", "77777")
    _code(jobs_db, "bharat", "77777")
    _code(jobs_db, "acme", "77778")
    # refused before its row was loaded: the map knows it now, so it is not unknown any more
    _code(jobs_db, "acme", "77779")
    # our own pre-checks' codes, never one of the marketplace's
    _code(jobs_db, "acme", "catalog:other_brand", error_class="content_error")
    _code(jobs_db, "acme", "ptd:required:UFAKE0001", error_class="missing_data")
    # no code at all: nothing a row of the map could be written for
    _code(jobs_db, "acme", None)
    _code(jobs_db, "acme", None, error_class="account_permission")
    # known by its category, so its text and class came from the map
    _code(jobs_db, "acme", "77776", error_class="account_permission")
    row = f.insert(
        jobs_db.conn,
        "marketplace_error_map",
        marketplace="amazon",
        match_on="code",
        raw_value="77779",
        version=1,
        error_code="INVALID_ATTRIBUTE",
        error_class="content_error",
        retry_class="user_action",
        severity="error",
        auto_fixable=False,
        plain_text="A field is wrong.",
        seller_action="Correct it.",
        enabled=True,
    )
    try:
        assert await cli.run_unknown_codes() == cli.EXIT_OK
    finally:
        with jobs_db.conn.transaction():  # triggers off: a map row is never deleted otherwise
            jobs_db.conn.execute("SET LOCAL session_replication_role = replica")
            jobs_db.conn.execute("DELETE FROM marketplace_error_map WHERE id = %s", [row])
    out = capsys.readouterr()
    lines = [line.split("\t") for line in out.out.splitlines()]
    # plain text, never JSON: the log command prints text lines only. The most seen is last.
    assert [line[:5] for line in lines] == [
        ["amazon", "77778", "unknown", "1 issue(s)", "1 brand(s)"],
        ["amazon", "77777", "unknown", "2 issue(s)", "2 brand(s)"],
    ]
    assert all(len(line) == 7 for line in lines)
    assert out.err == "ops unknown-codes: 2 code(s)\n"
    assert CANARY not in out.out + out.err
    for slug in ("acme", "bharat"):
        assert str(jobs_db.tenant(slug)) not in out.out


async def test_unknown_codes_fills_its_limit_with_real_codes_and_says_when_it_is_reached(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "REPORT_ROWS_MAX", 1)
    for slug in ("acme", "bharat"):  # seen more often than the real code, and never listed
        _code(jobs_db, slug, "ptd:required:UFAKE0001", error_class="missing_data")
    _code(jobs_db, "acme", "77778")
    assert await cli.run_unknown_codes() == cli.EXIT_OK
    out = capsys.readouterr()
    assert [line.split("\t")[1] for line in out.out.splitlines()] == ["77778"]
    assert out.err == "ops unknown-codes: 1 code(s)\n"

    _code(jobs_db, "acme", "77777")
    _code(jobs_db, "bharat", "77777")
    assert await cli.run_unknown_codes() == cli.EXIT_OK
    out = capsys.readouterr()
    assert [line.split("\t")[1] for line in out.out.splitlines()] == ["77777"]
    assert out.err == "ops unknown-codes: more than 1 code(s), only the most seen shown\n"


def test_main_runs_both_and_refuses_bad_arguments(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["ops", "failed-jobs"]) == cli.EXIT_OK
    assert capsys.readouterr().err == "ops failed-jobs: 0 job(s) over 7 day(s)\n"
    assert cli.main(["ops", "unknown-codes"]) == cli.EXIT_OK
    assert capsys.readouterr().err == "ops unknown-codes: 0 code(s)\n"
    for bad in (
        ["failed-jobs", "--days", "0"],
        ["failed-jobs", "--days", "x"],
        ["unknown-codes", "x"],
    ):
        with pytest.raises(SystemExit) as stopped:
            cli.main(["ops", *bad])
        assert stopped.value.code == 2


@pytest.mark.parametrize("name", ["failed-jobs", "unknown-codes"])
async def test_a_failure_names_the_class_only(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.db import session as db_session

    def broken() -> Any:
        raise RuntimeError("postgresql://user:secret@host/db")

    monkeypatch.setattr(db_session, "platform_scope", broken)
    ran = cli.run_failed_jobs(1) if name == "failed-jobs" else cli.run_unknown_codes()
    assert await ran == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.err.startswith(f"ops {name}: failed (RuntimeError") and "secret" not in out.err
    assert out.out == ""
