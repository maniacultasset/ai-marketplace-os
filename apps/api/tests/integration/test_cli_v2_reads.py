"""PROD-READS [DB]: `ops v2-reads` over real rows of two tenants, as the read-only platform role: a
clean database passes; an unknown Amazon product type, a fee table and a fix approved unchecked each
fail it; a published fix and a stored keyword set are counted and are no problem. No id is
printed."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from app import cli

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db
from .ops_support import category_template
from .test_cli_fix_checks import APPROVED, PASSED, UUID_RE, _fix

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]


def _values(out: str) -> list[str]:
    return [line.split("\t")[1] for line in out.splitlines()]


def _published(jw: JobWorld, slug: str) -> None:
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        f.optimization_version(
            jw.conn,
            jw.tenant(slug),
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            state="published",
            approved_at=datetime.now(UTC),
            published_at=datetime.now(UTC),
            after_version_id=uuid.uuid4(),
            after_digest=bytes([8]) * 32,
        )


def _keyword_set(jw: JobWorld, slug: str, engine: str) -> None:
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        f.listing_keyword_set(
            jw.conn,
            jw.tenant(slug),
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            engine_version=engine,
        )


async def test_a_clean_database_passes(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.run_v2_reads(60) == cli.EXIT_OK
    assert _values(capsys.readouterr().out) == ["none", "0", "0", "0", "0", "0", "none"]
    category_template(jobs_db.conn, product_type="SHIRT")
    category_template(jobs_db.conn, product_type="SHIRT")
    category_template(jobs_db.conn, product_type="KURTA", is_current=False)
    # another marketplace's types are its own
    category_template(jobs_db.conn, product_type="t_shirt", marketplace="flipkart")
    _fix(jobs_db, "acme", PASSED, APPROVED)
    _fix(jobs_db, "bharat", PASSED, APPROVED)
    _published(jobs_db, "acme")
    _published(jobs_db, "bharat")
    _keyword_set(jobs_db, "acme", "health-0.13.0")
    _keyword_set(jobs_db, "bharat", "health-0.13.0")
    _keyword_set(jobs_db, "bharat", "health-0.14.0")
    assert await cli.run_v2_reads(60) == cli.EXIT_OK
    out = capsys.readouterr()
    sets = "health-0.13.0 2, health-0.14.0 1"  # every brand, as the read-only platform role
    assert _values(out.out) == ["KURTA, SHIRT", "0", "2", "0", "0", "2", sets]
    assert not UUID_RE.search(out.out + out.err)


def _type(jw: JobWorld) -> None:
    category_template(jw.conn, product_type="HAT", is_current=False)


def _fee(jw: JobWorld) -> None:
    f.fee_table(jw.conn, jw.tenant("bharat"), jw.owner("bharat"))


def _unchecked(jw: JobWorld) -> None:
    _fix(jw, "bharat", APPROVED)


@pytest.mark.parametrize(
    ("seed", "said"),
    [(_type, "HAT"), (_fee, "a fee table exists"), (_unchecked, "without a passed check round")],
)
async def test_each_problem_exits_1(
    jobs_db: JobWorld,
    capsys: pytest.CaptureFixture[str],
    seed: Callable[[JobWorld], Any],
    said: str,
) -> None:
    seed(jobs_db)
    assert await cli.run_v2_reads(60) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert said in out.err and "1 problem(s)" in out.err
    assert not UUID_RE.search(out.out + out.err)
