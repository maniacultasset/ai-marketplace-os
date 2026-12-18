"""W3 SPEND test helpers: seeded jobs, scan rows and tagged agent runs for the spend view reads and
the cost per scan (arrangement only; no worker runs).

Every seeded row meets the `job_runs` and `health_scans` checks, so a [DB] test fails on its
assertion, never on set-up: a running job holds a lease (`ck_job_runs_lease`), a failed one its
error report (`ck_job_runs_failure_report`), a terminal one its `finished_at`
(`ck_job_runs_finished`), a `listing_generate` job its `listing_id`
(`ck_job_runs_listing_kinds`), and a succeeded scan the summary columns
(`ck_health_scans_succeeded`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb

from . import factories as f
from .jobs_support import LEASE_FAR_FUTURE, insert_job

FAILED_REPORT: dict[str, Any] = {"status": "failed", "error_code": "INTERNAL_ERROR", "errors": []}
SUCCEEDED_SCAN: dict[str, Any] = {
    "report": Jsonb({"seeded": True}),
    "engine_version": "stub-0",
    "checks_version": 1,
    "band": "healthy",
    "coverage": Decimal("0.9"),
    "confidence": "high",
}
LIVE: frozenset[str] = frozenset({"queued", "running"})


def _job_state(status: str, at: datetime) -> dict[str, Any]:
    return {
        "status": status,
        "started_at": None if status == "queued" else at,
        "finished_at": None if status in LIVE else at,
        "lease_expires_at": LEASE_FAR_FUTURE if status == "running" else None,
        "error_report_json": FAILED_REPORT if status in ("failed", "dead_letter") else None,
    }


def scan_job(
    conn: Any,
    tenant: uuid.UUID,
    *,
    at: datetime,
    status: str = "succeeded",
    reason: str = "manual",
    reserved: str = "0",
    reused: bool = False,
) -> uuid.UUID:
    """A `health_scan` job (a monitor rescan with `reason="monitor"`); `reused` names an earlier
    scan in its result, as `health_jobs` writes it."""
    scan_id = str(uuid.uuid4())
    result: dict[str, Any] = {"status": status, "scan_id": scan_id}
    if reused:
        result["reused_scan_id"] = str(uuid.uuid4())
    return insert_job(
        conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": scan_id, "reason": reason},
        result_json=None if status in LIVE else result,
        cost_reserved_usd=Decimal(reserved),
        **_job_state(status, at),
    )


def generate_job(
    conn: Any, tenant: uuid.UUID, *, at: datetime, status: str = "succeeded", reserved: str = "0"
) -> uuid.UUID:
    """A `listing_generate` job (the creation gate's `health` run sits in one)."""
    listing = f.listing(conn, tenant)
    return insert_job(
        conn,
        tenant,
        kind="listing_generate",
        entity_type="listing",
        entity_id=listing,
        listing_id=listing,
        cost_reserved_usd=Decimal(reserved),
        **_job_state(status, at),
    )


def scan_row(
    conn: Any,
    tenant: uuid.UUID,
    *,
    at: datetime,
    reason: str = "manual",
    status: str = "succeeded",
    job: uuid.UUID | None = None,
    cost: str = "0",
) -> uuid.UUID:
    """A `health_scans` row that ended at `at`, linked to its job."""
    extra = SUCCEEDED_SCAN if status == "succeeded" else {}
    return f.health_scan(
        conn,
        tenant,
        reason=reason,
        status=status,
        job_run_id=job,
        cost_usd=Decimal(cost),
        created_at=at,
        **extra,
    )


def run(
    conn: Any,
    tenant: uuid.UUID,
    cost: str,
    at: datetime,
    *,
    job: uuid.UUID | None = None,
    agent: str = "content",
    feature: str | None = None,
    marketplace: str | None = None,
    sku: str | None = None,
) -> uuid.UUID:
    """One recorded model call of `cost` USD started at `at`, with its 0046 cost tags."""
    return f.agent_run(
        conn,
        tenant,
        job_id=job,
        agent_name=agent,
        trigger="evaluate" if agent == "health" else "generate",
        cost_usd=Decimal(cost),
        started_at=at,
        created_at=at,
        feature=feature,
        marketplace=marketplace,
        sku=sku,
    )
