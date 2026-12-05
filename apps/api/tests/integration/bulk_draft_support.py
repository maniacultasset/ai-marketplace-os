"""Shared helpers for the v2-2 bulk draft API tests: the switch, an import whose rows are
imported (so its products can be drafted), and the rows a request writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from .auth_support import PREFIX
from .imports_support import csv_bytes, import_fixture, row, run_job
from .jobs_support import JobWorld, count

DRAFT_ENTITY = "import_draft"


@pytest.fixture
def draft_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Bulk drafting on for every tenant (Week 1: `LISTING_HEALTH_ENABLED=on`)."""
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def switch(monkeypatch: pytest.MonkeyPatch, value: str, *tenants: uuid.UUID) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", value)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", ",".join(str(t) for t in tenants))
    get_settings.cache_clear()


async def imported(
    jw: JobWorld, api: httpx.AsyncClient, n: int = 3, email: str = "operator@acme.test"
) -> uuid.UUID:
    """An import of `n` good rows, run to its end; its import id."""
    rows = [row(1000 + k) for k in range(n)]
    import_id, job_id = await import_fixture(jw, api, csv_bytes(rows), email=email)
    await run_job(job_id)
    return import_id


def product_ids(jw: JobWorld, import_id: uuid.UUID) -> list[uuid.UUID]:
    return [
        r[0]
        for r in jw.conn.execute(
            "SELECT product_id FROM import_rows WHERE import_id = %s AND status = 'imported' "
            "ORDER BY row_number",
            [import_id],
        ).fetchall()
    ]


def draft_url(import_id: uuid.UUID | str) -> str:
    return f"{PREFIX}/imports/{import_id}/draft"


BATCH_URL = f"{PREFIX}/listings/generate/batch"


def written(jw: JobWorld, tenant: uuid.UUID) -> tuple[int, int]:
    """(batches, driver jobs) of the tenant."""
    return (
        count(jw.conn, "SELECT count(*) FROM batches WHERE tenant_id = %s", [tenant]),
        count(
            jw.conn,
            "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND entity_type = 'import_draft'",
            [tenant],
        ),
    )


def batch_row(jw: JobWorld, batch_id: uuid.UUID) -> dict[str, Any]:
    cur = jw.conn.execute("SELECT * FROM batches WHERE id = %s", [batch_id])
    names = [d.name for d in cur.description or ()]
    found = cur.fetchone()
    assert found is not None
    return dict(zip(names, found, strict=True))


def driver_row(jw: JobWorld, job_id: uuid.UUID) -> dict[str, Any]:
    cur = jw.conn.execute("SELECT * FROM job_runs WHERE id = %s", [job_id])
    names = [d.name for d in cur.description or ()]
    found = cur.fetchone()
    assert found is not None
    return dict(zip(names, found, strict=True))


REASONS = {"blocked": "corrections_exhausted", "failed": "generation_failed"}


def forced(jw: JobWorld, query: str, params: list[Any] | None = None) -> None:
    """A test arrangement with the row guards off for one statement (the admin login), the
    `generation_support.set_status` pattern: never what the app does."""
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        jw.conn.execute(query, params or [])


def listing_at(jw: JobWorld, product_id: uuid.UUID, status: str, market: str = "amazon") -> None:
    """A listing of `product_id` already at `status` (with the reason its CHECK needs)."""
    jw.conn.execute(
        "INSERT INTO listings (tenant_id, product_id, marketplace, category, status, "
        "status_reason) SELECT tenant_id, id, %s, category, %s, %s FROM products WHERE id = %s",
        [market, status, REASONS.get(status), product_id],
    )
