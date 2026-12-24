"""v2-3 helpers for the listing-health scan DB tests: the seed definitions of a fresh category
(the golden `EvaluateRequest`'s dimensions and checks, as the `checks load` CLI would write them),
a Kuinn listing with a stored live snapshot, a scan job, and the switch turned on for the worker
and the API. Week 1 item 6: `seed_defs` also makes sure every seeded capability cell of the
marketplace is current (the `capabilities load` seed), so a snapshot scan measures what the seed
says it can (Amazon: everything; Flipkart: nothing, so its gated checks are `no_data`)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings, get_settings
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import tenant_uow
from mkos_schemas.enums import JobKind

from . import factories as f
from .generation_support import CATEGORY

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
CAPABILITY_SEED = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "db"
    / "seed_data"
    / "marketplace_capabilities.json"
)
SEED: dict[str, Any] = json.loads((FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8"))
LIVE_CONTENT = {
    "title": "Navy cotton kurta set",
    "bullets": ["Soft cotton", "Machine wash"],
    "description": "A navy kurta set in soft cotton.",
    "brand": "Acme",
    "backend_terms": "kurta cotton",
}


def seed_capabilities(conn: Any, marketplace: str = "amazon") -> None:
    """The seed's capability rows of `marketplace`, as `capabilities load` writes them: each seeded
    capability with no current row gets one (a head database may hold the seed already, and a
    partial matrix left behind is completed, never taken as seeded)."""
    current = {
        row[0]
        for row in conn.execute(
            "SELECT capability FROM marketplace_capabilities WHERE marketplace = %s AND is_current",
            [marketplace],
        ).fetchall()
    }
    entries = json.loads(CAPABILITY_SEED.read_text(encoding="utf-8"))
    for entry in (e for e in entries if e["marketplace"] == marketplace):
        for cell in entry["capabilities"]:
            if cell["capability"] in current:
                continue
            next_version = conn.execute(
                "SELECT coalesce(max(version), 0) + 1 FROM marketplace_capabilities"
                " WHERE marketplace = %s AND capability = %s",
                [marketplace, cell["capability"]],
            ).fetchone()
            optional = {k: cell[k] for k in ("fields", "restrictions", "rate_limit") if cell.get(k)}
            f.insert(
                conn,
                "marketplace_capabilities",
                marketplace=marketplace,
                capability=cell["capability"],
                version=next_version[0],
                access=cell["access"],
                status=cell["status"],
                effective_from=entry["effective_from"],
                is_current=True,
                **optional,
            )


def seed_defs(conn: Any, category: str | None = None, *, marketplace: str = "amazon") -> str:
    """The seed definitions, current, for a fresh `category` (definitions are never deleted, so
    each test takes its own), or for a named one (seeded once: a seed category such as the demo
    kurta category, which a draft scan of a generated listing needs)."""
    category = category or f"hs_{uuid.uuid4().hex[:12]}"
    seed_capabilities(conn, marketplace)
    seeded = conn.execute(
        "SELECT 1 FROM evaluation_checks WHERE marketplace = %s AND category = %s AND is_current",
        [marketplace, category],
    ).fetchone()
    if seeded is not None:  # a named category another test already seeded
        return category
    for dim in SEED["dimensions"]:
        f.insert(
            conn,
            "evaluation_dimensions",
            marketplace=marketplace,
            category=category,
            checks_version=SEED["checks_version"],
            dimension=dim["dimension"],
            name=dim["name"],
            weight=dim["weight"],
            effective_from=dim["effective_from"],
            is_current=True,
        )
    for check in SEED["checks"]:
        f.insert(
            conn,
            "evaluation_checks",
            marketplace=marketplace,
            category=category,
            checks_version=SEED["checks_version"],
            check_id=check["check_id"],
            dimension=check["dimension"],
            name=check["name"],
            weight=check["weight"],
            check_type=check["check_type"],
            hard_gate=check["hard_gate"],
            owner_check_id=check.get("owner_check"),
            required_inputs=check.get("required_inputs") or [],
            effective_from=check["effective_from"],
            is_current=True,
        )
    return category


@pytest.fixture
def demo_defs(auth_db: Any) -> Iterator[str]:
    """The seed definitions for the demo kurta category, removed afterwards (the definitions
    guard refuses a delete, so the teardown is a test arrangement with triggers off), so no other
    test of the shared database sees the demo category mapped."""
    seed_defs(auth_db, CATEGORY)
    yield CATEGORY
    with auth_db.transaction():
        auth_db.execute("SET LOCAL session_replication_role = replica")
        for table in ("evaluation_checks", "evaluation_dimensions"):
            auth_db.execute(
                f"DELETE FROM {table} WHERE marketplace = 'amazon' AND category = %s",  # noqa: S608
                [CATEGORY],
            )


def live_snapshot(
    conn: Any,
    tenant: uuid.UUID,
    *,
    category: str,
    title: str | None = None,
    listing_id: uuid.UUID | None = None,
    account: uuid.UUID | None = None,
    **columns: Any,
) -> tuple[uuid.UUID, uuid.UUID]:
    """(listing, snapshot): a Kuinn listing in `category` and its stored, buyable snapshot."""
    account = account or f.marketplace_account(conn, tenant)
    listing = listing_id or f.listing(
        conn, tenant, marketplace_account_id=account, category=category
    )
    content = {**LIVE_CONTENT, **({"title": title} if title else {})}
    values: dict[str, Any] = {
        "listing_id": listing,
        "content": content,
        "statuses": ["BUYABLE", "DISCOVERABLE"],
        # read an hour ago: fresh (not stale) and never after the scan's clock
        "fetched_at": datetime.now(UTC) - timedelta(hours=1),
        **columns,
    }
    snapshot = f.listing_snapshot(conn, tenant, account, **values)
    return listing, snapshot


async def enqueue_scan(
    tenant: uuid.UUID,
    *,
    snapshot: uuid.UUID | None = None,
    version: uuid.UUID | None = None,
    listing: uuid.UUID | None = None,
    reason: str = "manual",
) -> tuple[uuid.UUID, uuid.UUID]:
    """(job, scan id): a queued scan job, as `request_scans` queues it."""
    scan_id = uuid.uuid4()
    payload: dict[str, Any] = {"scan_id": str(scan_id), "reason": reason}
    if snapshot is not None:
        payload["snapshot_id"] = str(snapshot)
    if version is not None:
        payload["listing_version_id"] = str(version)
    async with tenant_uow(tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.HEALTH_SCAN,
                entity_type="health_scan",
                entity_id=scan_id,
                created_by=None,
                listing_id=listing if version is not None else None,
                payload=payload,
            )
        )
    return made.job.id, scan_id


def switch(
    monkeypatch: pytest.MonkeyPatch, value: str = "on", pilot: str = "", fixes: str = "on"
) -> Settings:
    """Listing Health at `value` (and the pilot ids) for the worker and the API, with the fixes
    switch (`LISTING_HEALTH_FIXES_ENABLED`) at `fixes` (on by default, so a fix test exercises
    Listing Health's own switch)."""
    import app.api.v1.routers.listing_health as routes
    import app.api.v1.routers.tenants as tenant_routes
    import app.services.health_fix_requests as fix_requests
    import app.workers.health_fix_job as fix_body
    import app.workers.health_jobs as body

    update: dict[str, Any] = {
        "listing_health_enabled": value,
        "listing_health_fixes_enabled": fixes,
    }
    if pilot:
        update["v2_pilot_tenant_ids"] = frozenset(uuid.UUID(p) for p in pilot.split(","))
    settings = get_settings().model_copy(update=update)
    monkeypatch.setattr(body, "get_settings", lambda: settings)
    monkeypatch.setattr(fix_body, "get_settings", lambda: settings)  # v2-5: the fix job
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(fix_requests, "get_settings", lambda: settings)  # the fixes switch
    monkeypatch.setattr(tenant_routes, "get_settings", lambda: settings)
    return settings


APPLY_JOB = (
    "SELECT id FROM job_runs WHERE kind = 'listing_generate' AND status = 'queued'"
    " AND payload_json->>'checked_event_id' IS NOT NULL"
    " AND payload_json->>'fix_id' = (SELECT payload_json->>'fix_id' FROM job_runs WHERE id = %s)"
)


async def run_fix(world: Any, job_id: uuid.UUID) -> uuid.UUID | None:
    """Run a fix's check job, then (tech-lead doc v1.1 2.13) its apply job when the check handed
    a deferred fix over (a `validated`, `needs_review`, `approved` or `published` listing stays as
    it is until every check passed). `world` is any test world with `scalar(query, params)`.
    Returns the apply job's id, or None when there was none."""
    from app.workers.tasks import register_bodies
    from app.workers.wrapper import run_job

    register_bodies()
    await run_job(str(job_id))
    apply: uuid.UUID | None = world.scalar(APPLY_JOB, [job_id])
    if apply is not None:
        await run_job(str(apply))
    return apply


async def assert_scan_builds_again(tenant: uuid.UUID, scan_id: Any) -> None:
    """The request built again from the stored rows of `scan_id`'s target has its stored digest,
    and the installed engine scored it: what the fix job asks of a base scan."""
    from app.services.listing_health.inputs import evaluate_request, stored_scan_inputs
    from app.services.listing_health.store import input_digest
    from app.workers import health_seam

    async with tenant_uow(tenant) as uow:
        scan = await uow.health_scans.get(uuid.UUID(str(scan_id)))
        assert scan is not None and scan.input_digest is not None
        assert scan.engine_version == health_seam.engine_version()
        inputs = await stored_scan_inputs(uow, scan)
        assert inputs is not None
        request = evaluate_request(
            inputs, request_id="req-again", tenant_id=tenant, as_of=datetime.now(UTC)
        )
        assert input_digest(request) == bytes(scan.input_digest)


async def restamp(world: Any, tenant: uuid.UUID, scan_id: Any) -> None:
    """Make `scan_id` a scan of its target as stored now, for a test that edits the draft or the
    product by hand after the scan (a real edit asks for a new scan)."""
    from app.services.listing_health.inputs import evaluate_request, stored_scan_inputs
    from app.services.listing_health.store import input_digest

    async with tenant_uow(tenant) as uow:
        inputs = await stored_scan_inputs(uow, await uow.health_scans.get(uuid.UUID(str(scan_id))))
        assert inputs is not None
        digest = input_digest(
            evaluate_request(
                inputs, request_id="req-restamp", tenant_id=tenant, as_of=datetime.now(UTC)
            )
        )
    with world.conn.transaction():
        world.conn.execute("SET LOCAL session_replication_role = replica")
        world.conn.execute(
            "UPDATE health_scans SET input_digest = %s WHERE id = %s", [digest, scan_id]
        )


def fix_events(world: Any, fix_id: Any) -> list[dict[str, Any]]:
    """The fix's `fix_events` rows, oldest first (the columns the tests read)."""
    cur = world.conn.execute(
        "SELECT kind, from_state, to_state, round, prior_status, prior_status_reason,"
        " prior_approved_version_id, version_id, passed, reason_code, note, changed_paths,"
        " validation, cost_usd FROM fix_events WHERE fix_id = %s ORDER BY seq",
        [fix_id],
    )
    names = [d.name for d in cur.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
