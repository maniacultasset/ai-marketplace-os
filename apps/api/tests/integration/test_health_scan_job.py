"""v2-3 T17, T18 (AC3-AC6, AC9): the `health_scan` body through the real job wrapper and the stub
pipeline, as app_rw. A live snapshot scan ends `succeeded` with one row (the job's id, the stub's
report less `agent_runs`), one result per check and its issues, and nothing left reserved; the
same scan again within 24 h is copied at no cost; Listing Health off (or `pilot` without the
tenant) ends `unavailable` with no seam call; `[raise]` and an untrusted report end `failed`;
`[hard-gate]` mirrors its Critical T06 issue to the Inbox as an error; no category ends
`CATEGORY_NOT_MAPPED`; a spent scan budget ends `BUDGET_EXCEEDED`. No scan row is ever updated."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.workers import health_seam

from . import factories as f
from .conftest import LOCAL_HOSTS
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .jobs_support import JobWorld, jobs_db
from .review_support import run_job

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _job(jw: JobWorld, job: uuid.UUID) -> tuple[Any, ...]:
    row = jw.conn.execute(
        "SELECT status, error_code, cost_reserved_usd, result_json FROM job_runs WHERE id = %s",
        [job],
    ).fetchone()
    assert row is not None
    return tuple(row)


def _scan(jw: JobWorld, scan_id: uuid.UUID) -> dict[str, Any] | None:
    row = jw.conn.execute(
        "SELECT status, job_run_id, band, hard_gates, report, cost_usd, previous_scan_id,"
        " snapshot_id, listing_id FROM health_scans WHERE id = %s",
        [scan_id],
    ).fetchone()
    if row is None:
        return None
    keys = ("status", "job_run_id", "band", "hard_gates", "report", "cost_usd", "previous",
            "snapshot_id", "listing_id")  # fmt: skip
    return dict(zip(keys, row, strict=True))


def _count(jw: JobWorld, sql: str, params: list[Any]) -> int:
    row = jw.conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


async def _scan_once(jw: JobWorld, snapshot: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    job, scan_id = await enqueue_scan(jw.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    return job, scan_id


async def test_live_snapshot_scan_stores_the_report(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = jobs_db.tenant("acme")
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, tenant, category=category)
    job, scan_id = await _scan_once(jobs_db, snapshot)
    status, code, reserved, result = _job(jobs_db, job)
    assert (status, code, reserved) == ("succeeded", None, Decimal("0"))
    assert result == {"status": "succeeded", "scan_id": str(scan_id)}
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "succeeded" and row["job_run_id"] == job
    assert row["snapshot_id"] == snapshot and row["listing_id"] is None
    assert "agent_runs" not in row["report"]
    checks = _count(jobs_db, "SELECT count(*) FROM health_check_results WHERE scan_id = %s",
                    [scan_id])  # fmt: skip
    assert checks == 15  # one per seed check
    # the backend's own C01 (buyable) is echoed, observed at the snapshot's read time
    c01 = jobs_db.conn.execute(
        "SELECT status, evidence FROM health_check_results WHERE scan_id = %s AND check_id='C01'",
        [scan_id],
    ).fetchone()
    assert c01 is not None and c01[0] == "pass"
    assert c01[1][0]["source_type"] == "marketplace_observed"


async def test_second_scan_within_a_day_is_reused_at_no_cost(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    _job1, first = await _scan_once(jobs_db, snapshot)
    calls: list[Any] = []
    real = health_seam.call_evaluate_listing

    async def counting(request: Any, credentials: Any) -> Any:
        calls.append(request)
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", counting)
    job2, second = await _scan_once(jobs_db, snapshot)
    assert calls == []
    status, _code, reserved, result = _job(jobs_db, job2)
    assert (status, reserved, result["reused_scan_id"]) == ("succeeded", Decimal("0"), str(first))
    row = _scan(jobs_db, second)
    assert row is not None and row["status"] == "succeeded"
    assert (row["cost_usd"], row["previous"]) == (Decimal("0"), first)
    assert _count(jobs_db, "SELECT count(*) FROM health_scans WHERE snapshot_id = %s",
                  [snapshot]) == 2  # fmt: skip


@pytest.mark.parametrize("installed", ["health-other", None])
async def test_a_scan_of_another_or_an_unknown_engine_is_not_reused(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, installed: str | None
) -> None:
    """The 24 h reuse matches the installed engine's version too: after an engine bump (or with
    an engine that names no version) the same input is evaluated again, never copied from a
    report the old engine scored (guard-must-fail: drop the version from `reusable` and the
    second scan is a free copy)."""
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    _job1, first = await _scan_once(jobs_db, snapshot)
    calls: list[Any] = []
    real = health_seam.call_evaluate_listing

    async def counting(request: Any, credentials: Any) -> Any:
        calls.append(request)
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", counting)
    monkeypatch.setattr(health_seam, "engine_version", lambda: installed)
    job2, second = await _scan_once(jobs_db, snapshot)
    assert len(calls) == 1  # evaluated, not copied
    status, _code, _reserved, result = _job(jobs_db, job2)
    assert status == "succeeded" and "reused_scan_id" not in result
    row = _scan(jobs_db, second)
    assert row is not None and row["status"] == "succeeded" and row["job_run_id"] == job2
    assert second != first


@pytest.mark.parametrize("value", ["off", "pilot"])
async def test_switch_closed_for_the_tenant_is_unavailable(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    other = "6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f"
    switch(monkeypatch, value, pilot=other if value == "pilot" else "")

    async def no_seam(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the seam was called with the switch closed")

    monkeypatch.setattr(health_seam, "call_evaluate_listing", no_seam)
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await _scan_once(jobs_db, snapshot)
    assert _job(jobs_db, job)[:3] == ("succeeded", None, Decimal("0"))
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "unavailable" and row["report"] is None


async def test_pilot_with_the_tenant_listed_runs(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = jobs_db.tenant("acme")
    switch(monkeypatch, "pilot", pilot=str(tenant))
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, tenant, category=category)
    _job, scan_id = await _scan_once(jobs_db, snapshot)
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "succeeded"


@pytest.mark.stub_only
async def test_seam_raise_ends_failed_with_a_row(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    _l, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category,
                                 title="Kurta [raise]")  # fmt: skip
    job, scan_id = await _scan_once(jobs_db, snapshot)
    status, code, reserved, _ = _job(jobs_db, job)
    assert (status, code, reserved) == ("failed", "INTERNAL_ERROR", Decimal("0"))
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "failed" and row["job_run_id"] == job


async def test_untrusted_report_ends_failed(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    real = health_seam.call_evaluate_listing

    async def other_ref(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        assert report is not None
        ref = report.listing_ref.model_copy(update={"snapshot_id": uuid.uuid4()})
        return report.model_copy(update={"listing_ref": ref})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", other_ref)
    category = seed_defs(jobs_db.conn)
    _l, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await _scan_once(jobs_db, snapshot)
    assert _job(jobs_db, job)[:2] == ("failed", "INTERNAL_ERROR")
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "failed"


async def test_no_engine_entry_is_unavailable(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)

    async def absent(request: Any, credentials: Any) -> None:
        return None

    monkeypatch.setattr(health_seam, "call_evaluate_listing", absent)
    category = seed_defs(jobs_db.conn)
    _l, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await _scan_once(jobs_db, snapshot)
    assert _job(jobs_db, job)[:3] == ("succeeded", None, Decimal("0"))
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "unavailable"


@pytest.mark.stub_only
async def test_hard_gate_mirrors_a_critical_t06_to_the_inbox(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category,
                                      title="Kurta [hard-gate]")  # fmt: skip
    _job, scan_id = await _scan_once(jobs_db, snapshot)
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["band"] == "critical" and row["hard_gates"] == ["T06"]
    inbox = jobs_db.conn.execute(
        "SELECT severity, error_code, retry_class, auto_fixable, listing_version_id"
        " FROM listing_issues WHERE listing_id = %s AND source = 'health' AND status = 'open'",
        [listing],
    ).fetchall()
    assert inbox == [("error", "UNSUPPORTED_CLAIM", "ai_correct", False, None)]
    linked = jobs_db.conn.execute(
        "SELECT count(*) FROM health_issues WHERE scan_id = %s AND listing_issue_id IS NOT NULL",
        [scan_id],
    ).fetchone()
    assert linked == (1,)


@pytest.mark.stub_only
async def test_imported_snapshot_is_never_mirrored(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    snapshot = f.listing_snapshot(
        jobs_db.conn, tenant, account, content={"title": "Kurta [hard-gate]"},
        origin="catalog_import",
    )  # fmt: skip
    job, scan_id = await _scan_once(jobs_db, snapshot)
    # no product type and no Kuinn listing: no category, so no definitions
    assert _job(jobs_db, job)[:2] == ("failed", "CATEGORY_NOT_MAPPED")
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "failed"
    assert _count(jobs_db, "SELECT count(*) FROM listing_issues WHERE source = 'health'", []) == 0


async def test_spent_scan_budget_is_budget_exceeded(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = switch(monkeypatch)
    import app.workers.health_jobs as body

    tight = settings.model_copy(update={"health_scan_tenant_daily_budget_usd": Decimal("0.001")})
    monkeypatch.setattr(body, "get_settings", lambda: tight)
    category = seed_defs(jobs_db.conn)
    _l, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await _scan_once(jobs_db, snapshot)
    assert _job(jobs_db, job)[:3] == ("failed", "BUDGET_EXCEEDED", Decimal("0"))
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "failed"


@pytest.mark.stub_only
async def test_weak_title_mirrors_one_warning_with_health_content_weak(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T26/T30: the stub's `[weak-title]` High judge issue has no V1 code, so it mirrors as a
    warning with `HEALTH_CONTENT_WEAK` (the seller can dismiss it)."""
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category,
                                      title="Kurta [weak-title]")  # fmt: skip
    _job, scan_id = await _scan_once(jobs_db, snapshot)
    row = _scan(jobs_db, scan_id)
    assert row is not None and row["status"] == "succeeded"
    inbox = jobs_db.conn.execute(
        "SELECT severity, error_code, field_path FROM listing_issues"
        " WHERE listing_id = %s AND source = 'health' AND status = 'open'",
        [listing],
    ).fetchall()
    assert inbox == [("warning", "HEALTH_CONTENT_WEAK", "content.title")]


async def test_target_gone_fails_not_found_with_no_row(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot id that names no row (gone, or never this tenant's): the job ends `failed`
    `NOT_FOUND`; the FK refuses the terminal row inside its savepoint, so no row is written and
    the terminal transaction still commits (no `job.persist_error`)."""
    switch(monkeypatch)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=uuid.uuid4())
    await run_job(job)
    assert _job(jobs_db, job)[:3] == ("failed", "NOT_FOUND", Decimal("0"))
    assert _scan(jobs_db, scan_id) is None
    assert "job.persist_error" not in caplog.text
