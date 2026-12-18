"""W3C-39 [DB] (v2-7 T26): `python -m app.cli categories requests [--since N]` reads the 0048
aggregate through `platform_scope()` as app_platform_ro: two tenants with the same words make
one line (count 2, tenants 2); one tenant's words appear only in the folded line; a request older
than `--since` is left out; the output carries no tenant, product or member id."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app import cli

from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _request(jw: JobWorld, slug: str, words: str, *, at: datetime | None = None) -> None:
    tenant = jw.tenant(slug)
    jw.conn.execute(
        "INSERT INTO category_requests (tenant_id, words, words_key, created_by, created_at, "
        "updated_at) VALUES (%s, %s, %s, %s, %s, %s)",
        [
            tenant,
            words,
            words.casefold(),
            jw.world.user(f"owner@{slug}.test"),
            at or datetime.now(UTC),
            at or datetime.now(UTC),
        ],
    )


async def test_shared_words_count_and_single_tenant_words_fold(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    _request(jobs_db, "acme", "Nehru jackets")
    _request(jobs_db, "bharat", "nehru JACKETS")
    _request(jobs_db, "acme", "Ghagra")  # one tenant only: folded
    _request(jobs_db, "bharat", "Bandhgala", at=datetime.now(UTC) - timedelta(days=40))
    _request(jobs_db, "acme", "Bandhgala", at=datetime.now(UTC) - timedelta(days=40))
    assert await cli.run_category_requests(30) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out == "nehru jackets\t2\t2\n(other, single tenant)\t1\t1\n"
    assert not UUID_RE.search(out.out + out.err)
    for slug in ("acme", "bharat"):
        assert str(jobs_db.tenant(slug)) not in out.out + out.err
    # the older shared words count once `--since` reaches them
    assert await cli.run_category_requests(41) == cli.EXIT_OK
    assert "bandhgala\t2\t2\n" in capsys.readouterr().out


async def test_nothing_requested_prints_nothing(
    jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.run_category_requests(30) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "categories requests: 0 line(s) over 30 day(s)\n"


def test_main_parses_and_runs(jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]) -> None:
    _request(jobs_db, "acme", f"Words {uuid.uuid4().hex[:6]}")
    assert cli.main(["categories", "requests", "--since", "7"]) == cli.EXIT_OK
    assert "(other, single tenant)\t1\t1" in capsys.readouterr().out
