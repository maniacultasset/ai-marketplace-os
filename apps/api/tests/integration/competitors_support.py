"""W3CA-28/29 [DB]: shared helpers for the competitor route matrices."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from . import factories as f
from .generation_support import GenWorld
from .ops_support import job_run

OPERATOR = "operator@acme.test"
ENTITY = "competitor_refresh"


@pytest.fixture
def competitors_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("COMPETITORS_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def amazon_account(world: GenWorld, slug: str = "acme", status: str = "active") -> uuid.UUID:
    """The tenant's non-revoked Amazon account, set to `status` (made when it has none)."""
    tenant = world.tenant(slug)
    row = world.conn.execute(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'amazon'"
        " AND status <> 'revoked'",
        (tenant,),
    ).fetchone()
    if row is not None:
        world.conn.execute(
            "UPDATE marketplace_accounts SET status = %s, needs_reconnect_since = CASE"
            " WHEN %s = 'needs_reconnect' THEN coalesce(needs_reconnect_since, now()) END"
            " WHERE id = %s",
            (status, status, row[0]),
        )
        return uuid.UUID(str(row[0]))
    extra: dict[str, Any] = {}
    if status == "needs_reconnect":
        extra["needs_reconnect_since"] = datetime.now(UTC)
    return f.marketplace_account(world.conn, tenant, marketplace="amazon", status=status, **extra)


def amazon_listing(world: GenWorld, slug: str = "acme", **columns: Any) -> uuid.UUID:
    """A new Amazon listing of a new product of the tenant."""
    return f.listing(world.conn, world.tenant(slug), **columns)


def refreshes(world: GenWorld, listing_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = world.conn.execute(
        "SELECT id, status, payload_json, listing_id, created_by FROM job_runs"
        " WHERE kind = 'bulk_import' AND entity_type = %s AND entity_id = %s ORDER BY queued_at",
        (ENTITY, listing_id),
    ).fetchall()
    return [
        {"id": r[0], "status": r[1], "payload": r[2], "listing_id": r[3], "created_by": r[4]}
        for r in rows
    ]


def finished(
    world: GenWorld,
    listing_id: uuid.UUID,
    status: str,
    ago: timedelta,
    slug: str = "acme",
    stopped: str | None = None,
    result: dict[str, Any] | None = None,
) -> uuid.UUID:
    """A finished refresh of `listing_id`, `ago` before now."""
    when = datetime.now(UTC) - ago
    extra: dict[str, Any] = {}
    if stopped is not None:
        extra["result_json"] = {"op": ENTITY, "stopped": stopped}
    if result is not None:
        extra["result_json"] = {"op": ENTITY, **result}
    if status in ("failed", "dead_letter"):
        extra["error_report_json"] = {
            "status": "failed",
            "error_code": "MARKETPLACE_UNAVAILABLE",
            "errors": [],
        }
    return job_run(
        world.conn,
        world.tenant(slug),
        entity_type=ENTITY,
        entity_id=listing_id,
        payload_json={"op": ENTITY, "listing_id": str(listing_id)},
        status=status,
        started_at=when - timedelta(minutes=2),
        finished_at=when,
        **extra,
    )


def live(world: GenWorld, slug: str = "acme", listing_id: uuid.UUID | None = None) -> uuid.UUID:
    """A queued refresh of `listing_id` (a random entity by default), for the tenant cap."""
    entity = listing_id or uuid.uuid4()
    return job_run(
        world.conn,
        world.tenant(slug),
        entity_type=ENTITY,
        entity_id=entity,
        payload_json={"op": ENTITY, "listing_id": str(entity)},
    )


def read_headers(world: GenWorld, email: str = OPERATOR) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key")
    return out
