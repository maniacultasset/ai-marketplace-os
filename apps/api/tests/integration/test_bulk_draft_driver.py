"""v2-2 T21 (AC3, AC4): the bulk draft driver against the real schema and the stub pipeline, the
worker run in-process through the real wrapper (`run_job`), as the generation tests do.

One `listing_generate` job per eligible item with the batch id; at most the per-brand cap holds
a slot and the rest wait (B19); a crash resumes without a duplicate; a bug fails the driver and a
new call sends only the remainder; a staff requeue sends only the remainder; an existing derived
key counts as sent; the budget wall sends only the allowance and no claim near it fails; a
listing that moved on before its chunk is not regenerated; no client is needed after the 202; a
lost actor sends nothing; the attempt cap dead-letters the driver; two concurrent requests start
one run."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services import generation
from app.services.bulk_draft import driver
from app.workers.errors import RetryableJobError, RetryLater
from mkos_schemas.codes import ErrorCode

from .bulk_draft_support import (
    BATCH_URL,
    draft_on,
    draft_url,
    imported,
    product_ids,
)
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, job_row

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]


async def run(job_id: uuid.UUID) -> None:
    from app.workers import wrapper
    from app.workers.tasks import register_bodies

    register_bodies()
    with contextlib.suppress(RetryLater):
        await wrapper.run_job(str(job_id))


async def start(
    jw: JobWorld, api: httpx.AsyncClient, import_id: uuid.UUID, markets: list[str] | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    response = await api.post(
        draft_url(import_id), headers=headers(jw), json={"marketplaces": markets or ["amazon"]}
    )
    assert response.status_code == 202, response.text
    return uuid.UUID(response.json()["batch_id"]), uuid.UUID(response.json()["job_id"])


def generations(jw: JobWorld, batch_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT id, listing_id, status, queue_job_id FROM job_runs "
        "WHERE batch_id = %s AND kind = 'listing_generate' ORDER BY queued_at, id",
        [batch_id],
    ).fetchall()


def no_duplicates(jw: JobWorld, batch_id: uuid.UUID) -> None:
    row = jw.conn.execute(
        "SELECT count(*), count(DISTINCT listing_id) FROM job_runs "
        "WHERE batch_id = %s AND kind = 'listing_generate'",
        [batch_id],
    ).fetchone()
    assert row is not None and row[0] == row[1], row


async def run_until_idle(jw: JobWorld, batch_id: uuid.UUID, limit: int = 1000) -> None:
    """Run every generation of the batch that holds a slot, until none is left queued."""
    for _ in range(limit):
        ready = [g for g in generations(jw, batch_id) if g[2] == "queued" and g[3] is not None]
        if not ready:
            return
        for job in ready:
            await run(job[0])
    raise AssertionError("the batch never went idle")


class ChunkFault:
    """Make `request_generation` raise on chosen calls (1-based), once each."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, raises: dict[int, Exception]) -> None:
        self.calls = 0
        self.raises = dict(raises)
        real = generation.request_generation

        async def fault(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            error = self.raises.pop(self.calls, None)
            if error is not None:
                raise error
            return await real(*args, **kwargs)

        monkeypatch.setattr(driver, "request_generation", fault)


async def test_450_items_one_job_each_capped_slots(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=450)
    first = product_ids(imports_db, import_id)[0]
    imports_db.conn.execute(
        "INSERT INTO listings (tenant_id, product_id, marketplace, category, status) "
        "SELECT tenant_id, id, 'amazon', category, 'failed' FROM products WHERE id = %s",
        [first],
    )
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    driver_job = job_row(imports_db.conn, job_id)
    assert driver_job["status"] == "succeeded", driver_job["error_report_json"]
    assert driver_job["result_json"]["sent"] == 450
    assert "import_id" not in driver_job["result_json"]
    jobs = generations(imports_db, batch_id)
    assert len(jobs) == 450
    no_duplicates(imports_db, batch_id)
    holding = [j for j in jobs if j[3] is not None]
    assert len(holding) <= 10
    user = imports_db.world.user("operator@acme.test")
    decided = imports_db.conn.execute(
        "SELECT count(*) FROM review_decisions rd JOIN listings l ON l.id = rd.listing_id "
        "WHERE l.product_id = %s AND rd.decided_by_user_id = %s",
        [first, user],
    ).fetchone()
    assert decided is not None and decided[0] >= 1


async def test_crash_after_chunk_two_resumes_without_duplicates(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=450)
    batch_id, job_id = await start(imports_db, api, import_id)
    ChunkFault(monkeypatch, {3: RetryableJobError(ErrorCode.INTERNAL_ERROR)})
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "queued"
    assert len(generations(imports_db, batch_id)) == 200
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    assert len(generations(imports_db, batch_id)) == 450
    no_duplicates(imports_db, batch_id)


async def test_a_bug_fails_the_driver_and_a_new_call_sends_the_rest(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=450)
    batch_id, job_id = await start(imports_db, api, import_id)
    ChunkFault(monkeypatch, {3: ValueError("bug")})
    await run(job_id)
    failed = job_row(imports_db.conn, job_id)
    assert (failed["status"], failed["error_code"], failed["attempt"]) == (
        "failed", "INTERNAL_ERROR", 1,
    )  # fmt: skip
    assert len(generations(imports_db, batch_id)) == 200
    imports_db.conn.execute("UPDATE listings SET status = 'created' WHERE status = 'generating'")
    imports_db.conn.execute(
        "UPDATE job_runs SET status = 'succeeded', finished_at = now() WHERE batch_id = %s",
        [batch_id],
    )
    next_batch, next_job = await start(imports_db, api, import_id)
    await run(next_job)
    assert job_row(imports_db.conn, next_job)["status"] == "succeeded"
    assert len(generations(imports_db, next_batch)) == 450  # every listing back to `created`


async def test_staff_requeue_sends_only_the_remainder(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=250)
    batch_id, job_id = await start(imports_db, api, import_id)
    ChunkFault(monkeypatch, {2: ValueError("bug")})
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "failed"
    async with tenant_uow(imports_db.tenant("acme")) as uow:
        _old, new = await uow.job_runs.requeue(job_id)
    await run(new.id)
    assert job_row(imports_db.conn, new.id)["status"] == "succeeded"
    assert len(generations(imports_db, batch_id)) == 250
    no_duplicates(imports_db, batch_id)


async def test_an_existing_derived_key_counts_as_sent(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    from app.core.rbac import Principal
    from app.services.generation import GenerateItem, request_generation
    from mkos_schemas.enums import Marketplace

    import_id = await imported(imports_db, api, n=2)
    batch_id, job_id = await start(imports_db, api, import_id)
    first = product_ids(imports_db, import_id)[0]
    user = imports_db.world.user("operator@acme.test")
    tenant = imports_db.tenant("acme")
    actor = Principal(user, tenant, "operator", "operator@acme.test", "jti")
    async with tenant_uow(tenant, user_id=user) as uow:
        await request_generation(
            uow,
            actor,
            f"bulk-draft:{batch_id}",
            [GenerateItem(product_id=first, marketplace=Marketplace.AMAZON)],
            wait=True,
            batch_id=batch_id,
        )
    await run(job_id)
    result = job_row(imports_db.conn, job_id)["result_json"]
    assert result["sent"] == 2 and "busy" not in result["skipped"]
    no_duplicates(imports_db, batch_id)


async def test_budget_wall_sends_only_the_allowance(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """Cap = headroom (0.20) + 120 x 0.005: 120 sent, the rest `not_sent`, `partial`; then every
    sent job runs with its real claim reservation and none fails on the budget (photo matching
    off, the stub's cost at the estimate)."""
    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=200)
    imports_db.conn.execute(
        "UPDATE tenants SET llm_daily_budget_usd = 0.80 WHERE id = %s", [tenant]
    )
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    driver_job = job_row(imports_db.conn, job_id)
    assert driver_job["status"] == "partial"
    result = driver_job["result_json"]
    assert (result["sent"], result["not_sent"], result["stopped_reason"]) == (120, 80, "budget")
    await run_until_idle(imports_db, batch_id)
    over = imports_db.conn.execute(
        "SELECT count(*) FROM job_runs WHERE batch_id = %s AND error_code = 'BUDGET_EXCEEDED'",
        [batch_id],
    ).fetchone()
    assert over == (0,)


async def test_a_listing_that_moved_on_is_not_regenerated(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    """B4: `failed` when the run was accepted, `validated` before its chunk: not regenerated,
    its approval fields intact."""
    import_id = await imported(imports_db, api, n=1)
    [product] = product_ids(imports_db, import_id)
    imports_db.conn.execute(
        "INSERT INTO listings (tenant_id, product_id, marketplace, category, status) "
        "SELECT tenant_id, id, 'amazon', category, 'failed' FROM products WHERE id = %s",
        [product],
    )
    batch_id, job_id = await start(imports_db, api, import_id)
    imports_db.conn.execute(
        "UPDATE listings SET status = 'validated' WHERE product_id = %s", [product]
    )
    await run(job_id)
    assert generations(imports_db, batch_id) == []
    result = job_row(imports_db.conn, job_id)["result_json"]
    assert result["skipped"] == {"not_draftable": 1}


async def test_no_client_needed_after_the_202(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=200)
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    await run_until_idle(imports_db, batch_id)
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    done = imports_db.conn.execute(
        "SELECT count(*) FROM job_runs WHERE batch_id = %s AND status = 'succeeded'", [batch_id]
    ).fetchone()
    assert done == (200,)


async def test_lost_actor_sends_nothing(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=2)
    batch_id, job_id = await start(imports_db, api, import_id)
    imports_db.conn.execute(
        "UPDATE tenant_memberships SET role = 'reviewer' WHERE user_id = %s AND tenant_id = %s",
        [imports_db.world.user("operator@acme.test"), imports_db.tenant("acme")],
    )
    await run(job_id)
    failed = job_row(imports_db.conn, job_id)
    assert (failed["status"], failed["error_code"]) == ("failed", "PERMISSION_DENIED")
    assert generations(imports_db, batch_id) == []


async def test_attempt_cap_dead_letters_the_driver(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=150)
    batch_id, job_id = await start(imports_db, api, import_id)
    retry = RetryableJobError(ErrorCode.INTERNAL_ERROR)
    ChunkFault(monkeypatch, {2: retry, 3: retry, 4: retry})
    for _ in range(3):
        await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "dead_letter"
    assert len(generations(imports_db, batch_id)) == 100  # the first chunk keeps running
    second = await api.post(
        draft_url(import_id), headers=headers(imports_db), json={"marketplaces": ["amazon"]}
    )
    assert second.status_code == 202, second.text


async def test_concurrent_requests_start_one_run(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=2)
    calls = [
        api.post(
            draft_url(import_id), headers=headers(imports_db), json={"marketplaces": ["amazon"]}
        )
        for _ in range(2)
    ]
    statuses = sorted(r.status_code for r in await asyncio.gather(*calls))
    assert statuses == [202, 429]
    other = await imported(imports_db, api, n=2)
    ids = product_ids(imports_db, other)
    imports_db.conn.execute(
        "UPDATE job_runs SET status = 'succeeded', finished_at = now() "
        "WHERE entity_type = 'import_draft'"
    )
    body = {"product_ids": [str(i) for i in ids], "marketplaces": ["amazon"]}
    picks = [api.post(BATCH_URL, headers=headers(imports_db), json=body) for _ in range(2)]
    statuses = sorted(r.status_code for r in await asyncio.gather(*picks))
    assert statuses == [202, 429]
