"""Monitor rescans, pure (v2-4 T11; PLAN AC9, AC10, D9, D10).

- `pick_rescans(events, pending, latest_by_sku, scanned)`: the SKUs to re-score, one per SKU,
  each on its latest snapshot: the SKUs with an event in `RESCORE_KINDS` (a content drift or
  our own content publish; never a status, price or error event, which cannot move the Content
  Quality score) plus the previous pass's carried-over refs. A snapshot already scanned (a row,
  or a scan job naming it) is dropped. Order: severity (critical first), Kuinn before imported,
  then SKU.
- `rescan_headroom(spent, live, *, scan_cap, reservation, platform_committed, platform_cap)`:
  how many monitor scans still fit: the smallest of the scan-budget share (`MONITOR_SCAN_SHARE`
  x the brand's scan cap minus today's scan spend and open scan reservations, in reservations),
  the platform share (`MONITOR_SCAN_SHARE` x the platform scan cap minus every tenant's scan
  spend, open reservations and queued scans, in reservations: `request_scans` checks only the
  tenant cap, so without it a few monitored tenants could queue the whole platform budget and
  every manual and fix-verify scan would be refused until midnight), the live-scan share
  (`MONITOR_SCAN_SHARE` x `MAX_SCAN_TARGETS` minus live scans) and `MONITOR_MAX_RESCANS`; never
  negative. `scan_cap` is `BudgetRepository.scan_cap(HEALTH_SCAN_TENANT_DAILY_BUDGET_USD)` (the
  brand's own cap override when lower), `spent` its `health_scan_spend`: the scan budget, never
  the drafting cap (V2-W2 design 6.4). The pass reserves nothing itself; every monitor scan
  reserves like any scan, on the `scan` queue.
- `pending_out(rest)` / `pending_in(raw)`: the picks a pass could not enqueue (over the share
  or refused by the budget), kept in its job result as `pending_rescans` (`repositories.jobs.MONITOR_PENDING`) (at most
  `MONITOR_PENDING_MAX`, highest priority first) and read back by the next pass, which offers
  them to `pick_rescans` again (on each SKU's newest snapshot). Without them a drift skipped on
  a busy day would never be scored, since an unchanged SKU raises no new event. `pending_in`
  never raises on stored JSON: a malformed item is skipped.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Protocol

from app.services.listing_health.scans import MAX_SCAN_TARGETS
from app.services.monitoring.events import (
    MONITOR_MAX_RESCANS,
    MONITOR_PENDING_MAX,
    MONITOR_SCAN_SHARE,
    RESCORE_KINDS,
    SEVERITY_RANK,
    MonitorEvent,
    Severity,
)

__all__ = [
    "LIVE_SHARE",
    "RescanRef",
    "pending_in",
    "pending_out",
    "pick_rescans",
    "rescan_headroom",
]

LIVE_SHARE: Final = math.floor(MONITOR_SCAN_SHARE * MAX_SCAN_TARGETS)
"""The live monitor scans a tenant may hold at once (half the live-scan cap)."""


class _Latest(Protocol):
    @property
    def snapshot_id(self) -> uuid.UUID: ...


@dataclass(frozen=True, slots=True)
class RescanRef:
    seller_sku: str
    snapshot_id: uuid.UUID
    severity: Severity
    kuinn: bool


def _key(ref: RescanRef) -> tuple[int, bool, str]:
    return SEVERITY_RANK[ref.severity], not ref.kuinn, ref.seller_sku


def pick_rescans(
    events: Iterable[MonitorEvent],
    pending: Sequence[RescanRef],
    latest_by_sku: Mapping[str, _Latest],
    scanned: set[uuid.UUID],
) -> list[RescanRef]:
    """The rescan targets of one pass (module docstring)."""
    best: dict[str, RescanRef] = {}

    def offer(ref: RescanRef) -> None:
        held = best.get(ref.seller_sku)
        if held is None:
            best[ref.seller_sku] = ref
            return
        best[ref.seller_sku] = RescanRef(
            seller_sku=ref.seller_sku,
            snapshot_id=held.snapshot_id,
            severity=min(held.severity, ref.severity, key=lambda s: SEVERITY_RANK[s]),
            kuinn=held.kuinn or ref.kuinn,
        )

    for event in events:
        if event.kind not in RESCORE_KINDS or event.snapshot_id is None:
            continue
        offer(
            RescanRef(
                seller_sku=event.seller_sku,
                snapshot_id=event.snapshot_id,
                severity=event.severity,
                kuinn=event.listing_id is not None,
            )
        )
    for ref in pending:
        offer(ref)
    picked: list[RescanRef] = []
    for sku, ref in best.items():
        latest = latest_by_sku.get(sku)
        target = ref.snapshot_id if latest is None else latest.snapshot_id
        if target in scanned:
            continue
        picked.append(
            RescanRef(seller_sku=sku, snapshot_id=target, severity=ref.severity, kuinn=ref.kuinn)
        )
    return sorted(picked, key=_key)


def _finite(name: str, value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return value


def rescan_headroom(
    spent: Decimal,
    live: int,
    *,
    scan_cap: Decimal,
    reservation: Decimal,
    platform_committed: Decimal,
    platform_cap: Decimal,
) -> int:
    """How many monitor scans fit now (module docstring). `spent` is today's tenant scan spend
    plus its open reservations (`BudgetRepository.health_scan_spend`); `platform_committed` the
    platform's (`global_health_scan_spend`) plus a reservation per queued scan."""
    spent = _finite("spent", spent)
    scan_cap = _finite("scan_cap", scan_cap)
    reservation = _finite("reservation", reservation)
    platform_committed = _finite("platform_committed", platform_committed)
    platform_cap = _finite("platform_cap", platform_cap)
    if reservation <= 0:
        raise ValueError("reservation must be positive")
    if isinstance(live, bool) or not isinstance(live, int):
        raise ValueError("live must be an int")
    by_spend = math.floor((MONITOR_SCAN_SHARE * scan_cap - spent) / reservation)
    by_platform = math.floor((MONITOR_SCAN_SHARE * platform_cap - platform_committed) / reservation)
    by_live = LIVE_SHARE - live
    return max(0, min(by_spend, by_platform, by_live, MONITOR_MAX_RESCANS))


def pending_out(rest: Sequence[RescanRef]) -> list[dict[str, Any]]:
    """The picks left for the next pass, as job-result JSON, highest priority first, at most
    `MONITOR_PENDING_MAX` (module docstring)."""
    return [
        {
            "seller_sku": ref.seller_sku,
            "snapshot_id": str(ref.snapshot_id),
            "severity": ref.severity.value,
            "kuinn": ref.kuinn,
        }
        for ref in sorted(rest, key=_key)[:MONITOR_PENDING_MAX]
    ]


def pending_in(raw: object) -> list[RescanRef]:
    """The previous pass's `pending_rescans` (module docstring); [] for anything not a list."""
    if not isinstance(raw, list):
        return []
    out: list[RescanRef] = []
    for item in raw[:MONITOR_PENDING_MAX]:
        if not isinstance(item, dict):
            continue
        sku, kuinn = item.get("seller_sku"), item.get("kuinn")
        if not isinstance(sku, str) or not sku or not isinstance(kuinn, bool):
            continue
        try:
            snapshot_id = uuid.UUID(str(item.get("snapshot_id")))
            severity = Severity(str(item.get("severity")))
        except ValueError:
            continue
        out.append(RescanRef(sku, snapshot_id, severity, kuinn))
    return out
