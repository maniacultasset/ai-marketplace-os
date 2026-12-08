"""Week 1 v1.1 item 5 (DOC:302-304, M3-05): the per-row bulk draft run against the real schema
and the stub pipeline, the worker run in-process through the real wrapper.

- Every item gets a `batch_items` row; each generation's end settles its row (drafted, with its
  `agent_runs` cost); the batch reads `succeeded`.
- A worker killed mid-run resumes from the first unfinished row: no row is sent twice. A driver
  whose worker died (its lease expired) is requeued by the reaper and resumes after the rows
  already drafted, never sending one of them again.
- A generation whose worker died is dead-lettered by the reaper as `JOB_TIMEOUT`; its row goes
  back to `queued` with a backoff that grows per try, and the reaper's own sweep starts a
  retries-only driver that sends it as a new job.
- A forced temporary failure retries with backoff as new jobs (1 try + 3 retries, each its own
  `listing_generate` job through the reaper's sweep), then dead-letters the row with its reason;
  a forced permanent failure fails at once; the batch ends `partial`; "retry failed only" sends
  the failed row again and never the drafted one.
- A driver job written before per-row state (no marker) still finishes, the v2-2 way, with no
  rows.
- The reaper's cross-tenant read sees each brand's due batch, as `app_platform_ro`."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.services import generation
from app.services.bulk_draft import driver, resume
from app.workers import registry
from app.workers.errors import JobFailed, RetryableJobError, RetryLater
from app.workers.generation import job_report, run_listing_generate
from app.workers.registry import JobContext, Outcome
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from .auth_support import PREFIX
from .bulk_draft_support import draft_on, draft_url, imported, product_ids
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, insert_job, job_row

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["draft_on", "imports_db"]


@pytest.fixture(autouse=True)
def _stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from .generation_support import no_model_keys

    with no_model_keys(monkeypatch):
        yield


async def run(job_id: uuid.UUID) -> None:
    from app.workers import wrapper
    from app.workers.tasks import register_bodies

    register_bodies()
    with contextlib.suppress(RetryLater):
        await wrapper.run_job(str(job_id))


async def start(jw: JobWorld, api: httpx.AsyncClient, import_id: uuid.UUID) -> tuple[Any, Any]:
    response = await api.post(
        draft_url(import_id), headers=headers(jw), json={"marketplaces": ["amazon"]}
    )
    assert response.status_code == 202, response.text
    body = response.json()
    return uuid.UUID(body["batch_id"]), uuid.UUID(body["job_id"])


def rows(jw: JobWorld, batch_id: uuid.UUID) -> list[dict[str, Any]]:
    cur = jw.conn.execute(
        "SELECT * FROM batch_items WHERE batch_id = %s ORDER BY position", [batch_id]
    )
    names = [d.name for d in cur.description or ()]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def generations(jw: JobWorld, batch_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT id, listing_id, status, queue_job_id FROM job_runs "
        "WHERE batch_id = %s AND kind = 'listing_generate' ORDER BY queued_at, id",
        [batch_id],
    ).fetchall()


async def run_until_idle(jw: JobWorld, batch_id: uuid.UUID, limit: int = 1000) -> None:
    for _ in range(limit):
        ready = [g for g in generations(jw, batch_id) if g[2] == "queued" and g[3] is not None]
        if not ready:
            return
        for job in ready:
            await run(job[0])
    raise AssertionError("the batch never went idle")


def drivers(jw: JobWorld, batch_id: uuid.UUID) -> list[uuid.UUID]:
    return [
        r[0]
        for r in jw.conn.execute(
            "SELECT id FROM job_runs WHERE entity_type = 'import_draft' AND entity_id = %s "
            "ORDER BY queued_at, id",
            [batch_id],
        ).fetchall()
    ]


def listing_of(jw: JobWorld, product_id: uuid.UUID) -> uuid.UUID | None:
    found = jw.conn.execute(
        "SELECT id FROM listings WHERE product_id = %s AND marketplace = 'amazon'", [product_id]
    ).fetchone()
    return None if found is None else found[0]


def failing(
    monkeypatch: pytest.MonkeyPatch, jw: JobWorld, product_id: uuid.UUID, code: ErrorCode
) -> list[uuid.UUID]:
    """Every generation of `product_id`'s listing fails with `code`; the others run for real."""
    seen: list[uuid.UUID] = []

    async def flaky(ctx: JobContext) -> Outcome:
        found = jw.conn.execute(
            "SELECT l.product_id FROM job_runs j JOIN listings l ON l.id = j.listing_id "
            "WHERE j.id = %s",
            [ctx.job_run_id],
        ).fetchone()
        if found is not None and found[0] == product_id:
            seen.append(ctx.job_run_id)
            # the generation's own report: `retryable` from the code's retry class
            raise JobFailed(job_report(code, "forced", ctx=ctx))
        return await run_listing_generate(ctx)

    monkeypatch.setitem(registry.REGISTRY, JobKind.LISTING_GENERATE, flaky)
    return seen


def due_now(jw: JobWorld, batch_id: uuid.UUID) -> None:
    jw.conn.execute(
        "UPDATE batch_items SET next_attempt_at = now() - interval '1 second' "
        "WHERE batch_id = %s AND next_attempt_at IS NOT NULL",
        [batch_id],
    )


async def batch_read(api: httpx.AsyncClient, jw: JobWorld, batch_id: uuid.UUID) -> Any:
    hdrs = headers(jw)
    hdrs.pop("Idempotency-Key", None)
    response = await api.get(f"{PREFIX}/batches/{batch_id}", headers=hdrs)
    assert response.status_code == 200, response.text
    return response.json()


# ---- the happy path ----


async def test_rows_follow_each_generation_to_drafted(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    import_id = await imported(imports_db, api, n=5)
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    found = rows(imports_db, batch_id)
    assert [r["position"] for r in found] == [0, 1, 2, 3, 4]
    assert {r["state"] for r in found} == {"drafting"} and {r["attempts"] for r in found} == {1}
    from . import factories as f

    for r in found:  # the stub's calls are free: one priced call per job, so the sum is real
        f.agent_run(imports_db.conn, imports_db.tenant("acme"), job_id=r["job_run_id"],
                    cost_usd="0.001000")  # fmt: skip
    await run_until_idle(imports_db, batch_id)
    found = rows(imports_db, batch_id)
    assert {r["state"] for r in found} == {"drafted"}
    jobs = [r["job_run_id"] for r in found]
    spent = imports_db.conn.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM agent_runs WHERE job_id = ANY(%s)", [jobs]
    ).fetchone()
    assert spent is not None and spent[0] >= Decimal("0.005")
    assert sum((r["cost_usd"] for r in found), Decimal(0)) == spent[0]
    items = (await batch_read(api, imports_db, batch_id))["items"]
    assert items["outcome"] == "succeeded" and items["counts"]["drafted"] == 5


# ---- resume ----


async def test_a_killed_worker_resumes_from_the_first_unfinished_row(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=250)
    batch_id, job_id = await start(imports_db, api, import_id)
    calls = 0
    real = generation.request_generation

    async def dies_on_the_second_chunk(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RetryableJobError(ErrorCode.INTERNAL_ERROR)  # the worker went away
        return await real(*args, **kwargs)

    monkeypatch.setattr(driver, "request_generation", dies_on_the_second_chunk)
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "queued"  # its retry is due
    states = [r["state"] for r in rows(imports_db, batch_id)]
    assert states == ["drafting"] * 100 + ["queued"] * 150
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    assert {r["state"] for r in rows(imports_db, batch_id)} == {"drafting"}
    counted = imports_db.conn.execute(
        "SELECT count(*), count(DISTINCT listing_id) FROM job_runs "
        "WHERE batch_id = %s AND kind = 'listing_generate'",
        [batch_id],
    ).fetchone()
    assert counted == (250, 250)


async def test_a_driver_whose_worker_died_is_reaped_and_resumes_past_drafted_rows(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers.periodic import reap_once

    from .jobs_support import claim_job

    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=250)
    batch_id, job_id = await start(imports_db, api, import_id)
    calls = 0
    real = generation.request_generation

    async def killed_on_the_second_chunk(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionError("the worker was killed")
        return await real(*args, **kwargs)

    # the body runs outside the wrapper, as a worker that dies mid-chunk leaves it: the row
    # still `running` on attempt 1, the second chunk rolled back
    monkeypatch.setattr(driver, "request_generation", killed_on_the_second_chunk)
    claim_job(imports_db.conn, job_id)
    payload = dict(job_row(imports_db.conn, job_id)["payload_json"])
    ctx = JobContext(job_id, tenant, JobKind.BULK_IMPORT, "req-killed", payload, 1)
    with pytest.raises(RetryableJobError):
        await driver.run_draft(ctx)
    monkeypatch.setattr(driver, "request_generation", real)
    await run_until_idle(imports_db, batch_id)  # the first chunk drafts meanwhile
    assert [r["state"] for r in rows(imports_db, batch_id)] == ["drafted"] * 100 + ["queued"] * 150
    first_chunk = {g[0] for g in generations(imports_db, batch_id)}
    imports_db.conn.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
        [job_id],
    )
    reaped = await reap_once()
    assert job_id in reaped.requeued
    assert job_row(imports_db.conn, job_id)["status"] == "queued"
    await run(job_id)
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    found = rows(imports_db, batch_id)
    assert [r["state"] for r in found[:100]] == ["drafted"] * 100
    assert {r["state"] for r in found[100:]} == {"drafting"}
    assert {r["attempts"] for r in found} == {1}
    per_listing = imports_db.conn.execute(
        "SELECT listing_id, count(*) FROM job_runs WHERE batch_id = %s "
        "AND kind = 'listing_generate' GROUP BY listing_id",
        [batch_id],
    ).fetchall()
    assert len(per_listing) == 250 and {n for _l, n in per_listing} == {1}
    # the resumed attempt sent exactly the rows from position 100 on (a chunk's jobs share
    # one transaction's now(), so this compares sets, not an order)
    resumed = {g[1] for g in generations(imports_db, batch_id) if g[0] not in first_chunk}
    assert len(first_chunk) == 100
    assert resumed == {r["listing_id"] for r in found[100:]}


async def test_a_reaped_generation_is_retried_by_the_reapers_own_sweep(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    from app.workers.periodic import reap_once

    import_id = await imported(imports_db, api, n=1)
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    waits: list[timedelta] = []
    for tries in (1, 2):
        [row] = rows(imports_db, batch_id)
        assert (row["state"], row["attempts"]) == ("drafting", tries)
        # the generation's worker died: its lease expired with no attempt left (max 1)
        imports_db.conn.execute(
            "UPDATE job_runs SET status = 'running', attempt = 1, started_at = now(), "
            "lease_expires_at = now() - interval '1 second' WHERE id = %s",
            [row["job_run_id"]],
        )
        reaped_at = datetime.now(UTC)
        result = await reap_once()
        assert row["job_run_id"] in result.dead_lettered
        [row] = rows(imports_db, batch_id)
        assert (row["state"], row["error_code"], row["retryable"]) == (
            "queued", "JOB_TIMEOUT", True,
        )  # fmt: skip
        waits.append(row["next_attempt_at"] - reaped_at)
        before = drivers(imports_db, batch_id)
        assert "started" not in (await reap_once()).bulk_retries  # not due yet
        assert drivers(imports_db, batch_id) == before
        due_now(imports_db, batch_id)
        assert (await reap_once()).bulk_retries.get("started") == 1
        swept = drivers(imports_db, batch_id)[-1]
        assert swept not in before
        assert job_row(imports_db.conn, swept)["payload_json"]["retries_only"] is True
        await run(swept)
    # the backoff grows per try (60 s, then 120 s); loose bounds for a slow pass
    assert timedelta(seconds=50) < waits[0] <= timedelta(seconds=75)
    assert waits[1] - waits[0] > timedelta(seconds=45)
    [row] = rows(imports_db, batch_id)
    assert (row["state"], row["attempts"]) == ("drafting", 3)
    jobs = imports_db.conn.execute(
        "SELECT count(*) FROM job_runs WHERE batch_id = %s AND kind = 'listing_generate'",
        [batch_id],
    ).fetchone()
    assert jobs == (3,)  # each try its own job
    await run_until_idle(imports_db, batch_id)
    [row] = rows(imports_db, batch_id)
    assert row["state"] == "drafted"


# ---- retries, dead letter, partial, retry failed only ----


async def test_a_temporary_failure_retries_three_times_then_dead_letters(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=2)
    flaky_product, good_product = product_ids(imports_db, import_id)
    seen = failing(monkeypatch, imports_db, flaky_product, ErrorCode.MODEL_UNAVAILABLE)
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    await run_until_idle(imports_db, batch_id)
    for tries in (1, 2, 3):
        [flaky] = [r for r in rows(imports_db, batch_id) if r["product_id"] == flaky_product]
        assert (flaky["state"], flaky["attempts"], flaky["retryable"]) == ("queued", tries, True)
        assert flaky["next_attempt_at"] > datetime.now(UTC) - timedelta(seconds=5)
        due_now(imports_db, batch_id)
        assert await resume.resume_due(tenant, batch_id) == "started"
        await run(drivers(imports_db, batch_id)[-1])
        await run_until_idle(imports_db, batch_id)
    by_product = {r["product_id"]: r for r in rows(imports_db, batch_id)}
    flaky = by_product[flaky_product]
    assert (flaky["state"], flaky["attempts"]) == ("failed", 4)
    assert (flaky["error_code"], flaky["retryable"]) == ("MODEL_UNAVAILABLE", True)
    assert flaky["message"] and flaky["finished_at"] is not None
    assert len(seen) == 4 == len(set(seen))  # 1 try + 3 retries, each its own job
    assert by_product[good_product]["state"] == "drafted"
    items = (await batch_read(api, imports_db, batch_id))["items"]
    assert (items["outcome"], items["needs_attention"]) == ("partial", 1)
    good_listing = listing_of(imports_db, good_product)
    before = imports_db.conn.execute(
        "SELECT count(*) FROM job_runs WHERE listing_id = %s", [good_listing]
    ).fetchone()
    # "retry failed only": the failed row goes again, the drafted one never
    response = await api.post(
        f"{PREFIX}/batches/{batch_id}/retry-failed", headers=headers(imports_db)
    )
    assert response.status_code == 202, response.text
    monkeypatch.setitem(registry.REGISTRY, JobKind.LISTING_GENERATE, run_listing_generate)
    await run(uuid.UUID(response.json()["job_id"]))
    await run_until_idle(imports_db, batch_id)
    after = imports_db.conn.execute(
        "SELECT count(*) FROM job_runs WHERE listing_id = %s", [good_listing]
    ).fetchone()
    assert after == before
    by_product = {r["product_id"]: r for r in rows(imports_db, batch_id)}
    assert (by_product[flaky_product]["state"], by_product[flaky_product]["attempts"]) == (
        "drafted", 5,
    )  # fmt: skip
    assert (by_product[good_product]["state"], by_product[good_product]["attempts"]) == (
        "drafted", 1,
    )  # fmt: skip


async def test_a_permanent_failure_fails_at_once_and_the_run_is_partial(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = await imported(imports_db, api, n=3)
    bad = product_ids(imports_db, import_id)[1]
    failing(monkeypatch, imports_db, bad, ErrorCode.GENERATION_FAILED)
    batch_id, job_id = await start(imports_db, api, import_id)
    await run(job_id)
    await run_until_idle(imports_db, batch_id)
    states = {r["product_id"]: (r["state"], r["attempts"]) for r in rows(imports_db, batch_id)}
    assert states[bad] == ("failed", 1)
    assert sorted(s for s, _ in states.values()) == ["drafted", "drafted", "failed"]
    hdrs = headers(imports_db)
    hdrs.pop("Idempotency-Key", None)
    report = await api.get(f"{PREFIX}/batches/{batch_id}/failed-items", headers=hdrs)
    assert report.status_code == 200, report.text
    [row] = report.json()["data"]
    assert (row["error_code"], row["retryable"]) == ("GENERATION_FAILED", False)
    assert row["next_step"] and row["reason"]
    items = (await batch_read(api, imports_db, batch_id))["items"]
    assert (items["outcome"], items["counts"]["failed"]) == ("partial", 1)
    # the run's status is items.outcome; the driver job tracks sending only, and it ended
    # (every row sent) before the generation failed
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"


# ---- rollback / forward compatibility ----


async def test_a_driver_from_before_per_row_state_still_finishes(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None
) -> None:
    from . import factories as f

    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, n=3)
    user = imports_db.world.user("operator@acme.test")
    batch_id = f.batch(
        imports_db.conn, tenant, kind="generate", item_count=3, created_by_user_id=user,
        import_id=import_id,
    )  # fmt: skip
    job_id = insert_job(
        imports_db.conn, tenant, entity_type="import_draft", entity_id=batch_id, created_by=user,
        max_attempts=3, payload_json={"op": "import_draft", "batch_id": str(batch_id),
                      "marketplaces": ["amazon"], "import_id": str(import_id)},
    )  # fmt: skip
    await run(job_id)  # the wrapper claims the row by id
    assert job_row(imports_db.conn, job_id)["status"] == "succeeded"
    assert len(generations(imports_db, batch_id)) == 3
    assert rows(imports_db, batch_id) == []  # the v2-2 path: no rows
    await run_until_idle(imports_db, batch_id)
    assert (await batch_read(api, imports_db, batch_id))["items"] is None


# ---- the reaper's cross-tenant read ----


async def test_due_batches_reads_every_brand_as_platform_ro(imports_db: JobWorld) -> None:
    from app.db.session import platform_scope
    from app.repositories.batch_items import due_batches

    from . import factories as f

    found: dict[str, uuid.UUID] = {}
    for slug in ("acme", "bharat"):
        tenant = imports_db.tenant(slug)
        batch_id = f.batch(imports_db.conn, tenant, kind="generate", item_count=1)
        product = f.product(imports_db.conn, tenant)
        f.batch_item(
            imports_db.conn, tenant, batch_id, product, error_code="TIMEOUT", retryable=True,
            message="Drafting took too long on every try.", attempts=1,
            next_attempt_at=datetime.now(UTC) - timedelta(minutes=1),
        )  # fmt: skip
        found[slug] = batch_id
    later = f.batch(imports_db.conn, imports_db.tenant("acme"), kind="generate", item_count=1)
    f.batch_item(
        imports_db.conn, imports_db.tenant("acme"), later,
        f.product(imports_db.conn, imports_db.tenant("acme")), error_code="TIMEOUT",
        retryable=True, attempts=1, next_attempt_at=datetime.now(UTC) + timedelta(hours=1),
    )  # fmt: skip
    async with platform_scope() as session:
        due = await due_batches(session, datetime.now(UTC))
    batches = {b for _t, b in due}
    assert {found["acme"], found["bharat"]} <= batches and later not in batches
