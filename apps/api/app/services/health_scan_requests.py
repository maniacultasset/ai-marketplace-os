"""The `/listing-health/scans` requests and reads (v2-3 T20, T21; AC7, AC8).

- `request(principal, targets, key, path)`: a replay of the Idempotency-Key answers its stored
  body before any admission; then the credit row and the platform cap for the batch's
  reservations (`admit_scan`, n x `HEALTH_SCAN_RESERVATION_USD`; it holds no connection; a batch
  over the target cap is not admitted here but refused by `request_scans`). Never the brand's
  drafting cap (Week 1 item 7): the brand's own scan budget is checked by `request_scans`
  under its lock (D25) and again by the worker claim. Then the idempotent transaction runs
  `listing_health.scans.request_scans` (the D25 checks inside it).
- `refresh(principal, listing_id, key, path)` (W1 audit P0-3, staff only; the router checks
  the platform-admin flag): the same admission and the same idempotent transaction as one
  manual scan, whose single target is `scans.refresh_target` (the published listing's latest
  snapshot), so the scan job reads the live listing first (`app.workers.scan_refresh`) and
  records what it read (origin `scan_refresh`). A scan already queued or running for that
  snapshot is returned, not queued again. Nothing is read from the marketplace here.
- `get(principal, scan_id)`: one scan from `HealthScanRepository.get_view` (its row once
  written, else its job); `report` only when `succeeded` (a sentence repeated per variant on one
  line, `report_lines`), `error_code` only when `failed`.
- `page(principal, ...)`: finished scans, newest first.
- `score_change` of both reads: against the listing's previous scored scan of the same kind, live
  with live and draft with draft (`HealthScanRepository.previous_scored`), never
  `previous_scan_id`, which names only the source of a reused report. The two scores are rounded first, as a screen shows them, so the change
  always matches the two numbers the seller sees.

The Listing Health switch is checked by the router, through `v2_feature_on`, for the caller's
tenant. A scan scope refusal is a 429 daily cap (`BudgetExceededError`, scope `scan` for the
brand's own scan budget).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.core.rbac import Principal
from app.repositories.idempotency import IdempotencyKeyRepository, Mismatch, Replay
from app.repositories.listing_health import PreviousScore, ScanView
from app.repositories.uow import repositories_on, tenant_uow
from app.services.budget import admit_scan, refuse
from app.services.idempotency import idempotent, key_reused, request_hash
from app.services.listing_health import report_fields as rf
from app.services.listing_health.report_lines import one_line_each
from app.services.listing_health.scans import ScanTargetIn, refresh_target, request_scans
from app.workers.budget import HEALTH_SCAN_RESERVATION_USD

__all__ = ["get", "page", "refresh", "request", "score_change"]

METHOD: Final = "POST"


async def _peek(
    principal: Principal, key: str, path: str, payload: bytes
) -> tuple[int, dict[str, Any]] | None:
    digest = request_hash(METHOD, path, payload)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        seen = await IdempotencyKeyRepository(uow.session, principal.tenant_id).peek(
            key, f"{METHOD} {path}", digest, principal.user_id
        )
    if isinstance(seen, Mismatch):
        raise key_reused()
    if isinstance(seen, Replay):
        return seen.status, seen.body
    return None


async def request(
    principal: Principal, targets: list[ScanTargetIn], key: str, path: str, payload: bytes
) -> tuple[int, dict[str, Any]]:
    """The 202 body of a scan request (module docstring)."""
    replay = await _peek(principal, key, path, payload)
    if replay is not None:
        return replay
    now = datetime.now(UTC)
    # the credit and platform rules of the worker claim for the whole batch: one reservation
    # per target; the brand's scan budget is checked inside the transaction
    amount = HEALTH_SCAN_RESERVATION_USD * len(targets)
    refuse(await admit_scan(principal.tenant_id, now, amount=amount), now)
    cap = get_settings().health_scan_tenant_daily_budget_usd

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        data = await request_scans(
            uow,
            targets,
            user_id=principal.user_id,
            reservation=HEALTH_SCAN_RESERVATION_USD,
            tenant_cap=cap,
            now=now,
        )
        return 202, {"data": data}

    return await idempotent(principal, key, METHOD, path, payload, handler)


async def refresh(
    principal: Principal, listing_id: uuid.UUID, key: str, path: str
) -> tuple[int, dict[str, Any]]:
    """The 202 body of a staff snapshot refresh: one scan summary (module docstring)."""
    payload = json.dumps({"listing_id": str(listing_id)}, sort_keys=True).encode()
    replay = await _peek(principal, key, path, payload)
    if replay is not None:
        return replay
    now = datetime.now(UTC)
    refuse(await admit_scan(principal.tenant_id, now, amount=HEALTH_SCAN_RESERVATION_USD), now)
    cap = get_settings().health_scan_tenant_daily_budget_usd

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        target = await refresh_target(uow, listing_id)
        [summary] = await request_scans(
            uow,
            [target],
            user_id=principal.user_id,
            reservation=HEALTH_SCAN_RESERVATION_USD,
            tenant_cap=cap,
            now=now,
        )
        return 202, summary

    return await idempotent(principal, key, METHOD, path, payload, handler)


def payload_bytes(targets: list[ScanTargetIn]) -> bytes:
    """The canonical request body the idempotency digest covers."""
    body = [
        {
            "listing_id": None if t.listing_id is None else str(t.listing_id),
            "snapshot_id": None if t.snapshot_id is None else str(t.snapshot_id),
        }
        for t in targets
    ]
    return json.dumps({"targets": body}, sort_keys=True).encode()


def score_change(row: Any, before: PreviousScore | None) -> int | None:
    """The points a scan's score moved since `before`, or None when the two do not compare
    (another `checks_version`, `engine_version` or category pack, or an unknown checks or engine
    version)."""
    if before is None or None in (row.score, before.checks_version, before.engine_version):
        return None
    if (row.checks_version, row.engine_version) != (before.checks_version, before.engine_version):
        return None
    if row.category_pack_version != before.category_pack_version:
        return None
    return _whole(row.score) - _whole(before.score)


def _whole(score: Decimal) -> int:
    return int(score.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _summary(view: ScanView, before: PreviousScore | None = None) -> dict[str, Any]:
    row = view.row
    out: dict[str, Any] = {
        "id": str(view.id),
        "status": view.status,
        "reason": view.reason,
        "listing_id": None if view.listing_id is None else str(view.listing_id),
        "listing_version_id": (
            None if view.listing_version_id is None else str(view.listing_version_id)
        ),
        "snapshot_id": None if view.snapshot_id is None else str(view.snapshot_id),
        "hard_gates": [],
        "created_at": view.created_at.isoformat(),
        "finished_at": None if view.finished_at is None else view.finished_at.isoformat(),
    }
    if row is not None and row.status == "succeeded":
        out.update(
            score=None if row.score is None else str(row.score),
            score_change=score_change(row, before),
            band=row.band,
            coverage=None if row.coverage is None else str(row.coverage),
            confidence=row.confidence,
            hard_gates=list(row.hard_gates or []),
            checks_version=row.checks_version,
            engine_version=row.engine_version,
        )
    return out


def _row_view(row: Any, asked: datetime | None) -> ScanView:
    return ScanView(
        id=row.id,
        status=row.status,
        reason=row.reason,
        listing_id=row.listing_id,
        listing_version_id=row.listing_version_id,
        snapshot_id=row.snapshot_id,
        created_at=asked or row.created_at,
        finished_at=row.created_at,
        row=row,
        error_code=None,
    )


async def get(principal: Principal, scan_id: uuid.UUID) -> dict[str, Any]:
    """One scan and, when `succeeded`, its report (less `agent_runs`)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        view = await uow.health_scans.get_view(scan_id)
        before = await uow.health_scans.previous_scored([] if view is None else [view.id])
    if view is None:
        raise NotFoundError("scan_id")
    body = _summary(view, before.get(view.id))
    if (
        view.row is not None
        and view.row.status == "succeeded"
        and view.row.report is not None
        and rf.readable_stored(view.row.report)
    ):
        body["report"] = one_line_each(view.row.report)
    if view.status == "failed":
        body["error_code"] = view.error_code
    return body


async def page(
    principal: Principal,
    *,
    listing_id: uuid.UUID | None,
    snapshot_id: uuid.UUID | None,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Finished scans, newest first (`HealthScanRepository.page`)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        rows, more = await uow.health_scans.page(
            listing_id=listing_id, snapshot_id=snapshot_id, after=after, limit=limit
        )
        asked = await uow.health_scans.queued_at([r.job_run_id for r in rows if r.job_run_id])
        before = await uow.health_scans.previous_scored([r.id for r in rows])
    views = [_row_view(row, asked.get(row.job_run_id) if row.job_run_id else None) for row in rows]
    return [_summary(view, before.get(view.id)) for view in views], more
