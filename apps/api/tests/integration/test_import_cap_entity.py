"""v2-2 T15 (AC19; B8, B9): a bulk draft driver shares the `bulk_import` kind with spreadsheet
imports but is not one. The live-import cap ignores live drivers, and Home's activity feed leaves
them out, while imports keep both behaviours."""

from __future__ import annotations

import uuid

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .imports_support import csv_bytes, headers, imports_db, row, upload
from .jobs_support import JobWorld, insert_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["imports_db"]
HOME = "/api/v1/home/summary"


def driver(jw: JobWorld, tenant: uuid.UUID) -> uuid.UUID:
    return insert_job(jw.conn, tenant, entity_type="import_draft", entity_id=uuid.uuid4())


async def test_live_drivers_do_not_count_toward_the_cap(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    tenant = imports_db.tenant("acme")
    driver(imports_db, tenant)
    driver(imports_db, tenant)
    response = await upload(api, headers(imports_db), csv_bytes([row(1)]))
    assert response.status_code == 202, response.text


async def test_two_live_imports_still_hit_the_cap(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    tenant = imports_db.tenant("acme")
    insert_job(imports_db.conn, tenant)
    insert_job(imports_db.conn, tenant)
    response = await upload(api, headers(imports_db), csv_bytes([row(1)]))
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "RATE_LIMITED"


async def test_home_feed_leaves_a_driver_out(imports_db: JobWorld, api: httpx.AsyncClient) -> None:
    tenant = imports_db.tenant("acme")
    accepted = await upload(api, headers(imports_db), csv_bytes([row(1)]))
    assert accepted.status_code == 202, accepted.text
    import_id = uuid.UUID(accepted.json()["import_id"])
    draft = driver(imports_db, tenant)
    hdrs = headers(imports_db)
    hdrs.pop("Idempotency-Key", None)
    summary = await api.get(HOME, headers=hdrs)
    assert summary.status_code == 200, summary.text
    activity = summary.json()["activity"]
    imports = [a for a in activity if a.get("import_id") is not None]
    assert [uuid.UUID(a["import_id"]) for a in imports] == [import_id]
    assert all(a.get("job_id") != str(draft) for a in activity)
