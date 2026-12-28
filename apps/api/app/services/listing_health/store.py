"""Store a scan's outcome (v2-3 T11, T17; AC4, AC6; B5; D11, CD6).

- `input_digest(request)`: sha256 of the request's canonical JSON (sorted keys, no whitespace)
  without `request_id` and `as_of` (the evaluation clock moves on every call; reuse is bounded
  to `DIGEST_REUSE_S` instead) and with the fixed `DIGEST_CONTRACT_VERSION`, so a re-scan of an
  unchanged target with unchanged definitions gives the same digest and reuses the stored scan for
  `DIGEST_REUSE_S` (D11: the ref ids are included, so reuse hits only a re-scan of the same
  target).
- `store_report(uow, target, report, ...)`: one transaction (the job's fenced terminal one,
  `Outcome.persist`, as v2-0's scan body writes its row), append-only:
  1. replay guard: a row for the scan id already there -> nothing is written (False). The
     insert's ON CONFLICT cannot be the guard (it returns the id either way); a racing
     duplicate is stopped by `UNIQUE (tenant_id, job_run_id)` and the results' unique key,
     which roll the whole store back;
  2. the Inbox mirror (`mirror.plan_mirror` / `apply_mirror`) when this scan owns it, so each
     mirrored issue's `listing_issue_id` is known at insert;
  3. the scan row, `succeeded`, once (`add_finished`), with the report less `agent_runs`, its
     summary columns and (0046) the v1.1 ones: Content Quality's band, the compliance section
     and the request's category pack version (`report_fields.summary_columns`);
  4. one result row per check; 5. the issues, linked to their Inbox rows;
  6. (v2-6) the report's trusted keyword part as one `listing_keyword_sets` row when the scan
     has a `keywords` target (`keyword_store`, in a SAVEPOINT: a failed set never loses the scan).
  The agent records were committed before, in their own transaction (invariant 7), so a store
  that fails never loses a paid call's record or its spend.
- `copy_reused(...)`: the same, from a stored `succeeded` scan of the same digest: a new row with
  `cost_usd` 0 and that scan as `previous_scan_id`, its report re-read and stored again, and
  (v2-6) the source scan's keyword set copied under the new scan's target.
- `on_stored` (V2-W2 design 6.5): a store hook both writers call, in the same transaction, after
  the rows are written (monitoring's score drop, passed by the worker when monitoring is on for
  the tenant). The hook guards itself with a SAVEPOINT, so it never fails the store.

Every report field is read through `report_fields`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.health import EvaluateRequest, HealthReport
from sqlalchemy import null

from app.db.models.listing_health import HealthCheckResult, HealthIssue
from app.services.listing_health import report_fields as rf
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.keyword_store import (
    KeywordTarget,
    copy_keyword_set,
    store_keyword_set,
)
from app.services.listing_health.mirror import MIRROR_SOURCE, apply_mirror, plan_mirror
from app.services.resolution.plan import ADAPTER_SOURCES

if TYPE_CHECKING:
    from app.db.models.listing_health import HealthScan
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "DIGEST_REUSE_S",
    "PG_INT_MAX",
    "MirrorTarget",
    "ScanTarget",
    "StoreHook",
    "copy_reused",
    "input_digest",
    "is_rated",
    "mirror_target",
    "store_report",
]

DIGEST_REUSE_S: Final = 86_400
# a store hook: called with the terminal unit of work and the stored scan's id
StoreHook = Callable[["TenantUnitOfWork", uuid.UUID], Awaitable[None]]
DISMISSED: Final = "dismissed"
# the largest PG `integer` (`health_scans.category_pack_version`); a larger value stores NULL
PG_INT_MAX: Final = 2_147_483_647
# The contract version as `input_digest` hashes it, whatever version runs. A new contract version
# does not change what a scan judges, so it must not make every stored scan stale (a new paid scan
# before each fix or undo). Never move it with the contract: a new request field moves the digest
# of the scans that carry it by itself.
DIGEST_CONTRACT_VERSION: Final = "3.0.0"


def input_digest(request: EvaluateRequest) -> bytes:
    """32 bytes: the sha256 of the request without `request_id` and `as_of`, and with a fixed
    `schema_version` (module docstring)."""
    body = request.model_dump(mode="json", exclude={"request_id", "as_of"})
    body["schema_version"] = DIGEST_CONTRACT_VERSION
    # absent seller truth adds no key: a listing without it keeps the digest it had before
    for key in ("facts", "brand_profile", "product_name", "varies_by"):
        if body["listing"][key] is None:
            del body["listing"][key]
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class ScanTarget:
    """The scan row's identity: its pre-drawn id, its job, why it ran, and what it scanned (a
    draft version with its listing, or a snapshot)."""

    scan_id: uuid.UUID
    job_id: uuid.UUID
    reason: str
    listing_id: uuid.UUID | None = None
    listing_version_id: uuid.UUID | None = None
    snapshot_id: uuid.UUID | None = None

    def columns(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "listing_id": self.listing_id,
            "listing_version_id": self.listing_version_id,
            "snapshot_id": self.snapshot_id,
            "job_run_id": self.job_id,
        }


@dataclass(frozen=True, slots=True)
class MirrorTarget:
    """The Kuinn listing whose Inbox this scan may write (None: not mirrored). `listing` is the
    listing row (its id and marketplace); `version_id` the scanned version (None for a
    snapshot)."""

    listing: Any
    version_id: uuid.UUID | None


async def mirror_target(
    uow: TenantUnitOfWork,
    listing_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None,
    snapshot_id: uuid.UUID | None,
) -> MirrorTarget | None:
    """CD8: a snapshot scan mirrors when its snapshot is still its Kuinn listing's latest; a
    draft scan when its version is still the listing's current one and the listing has no
    snapshot (once the marketplace has one, the live copy is the one the Inbox speaks for).
    Read with `uow`, so the store's terminal transaction can ask again at store time."""
    latest = await uow.listing_snapshots.latest_for_listing(listing_id)
    listing = await uow.listings.get(listing_id)
    if listing is None:
        return None
    if snapshot_id is not None:
        if latest is None or latest.id != snapshot_id:
            return None
        return MirrorTarget(listing=listing, version_id=None)
    if version_id is None or latest is not None or listing.current_version_id != version_id:
        return None
    return MirrorTarget(listing=listing, version_id=version_id)


async def _mirror(
    uow: TenantUnitOfWork,
    target: ScanTarget,
    report: HealthReport,
    found: FindingSet,
    mirror: MirrorTarget | None,
) -> dict[str, uuid.UUID]:
    if mirror is None:
        return {}
    # CD8 is decided at store time: the listing may have moved on (a new version, a snapshot)
    # while the engine ran, so the read-time target is asked again in this transaction
    mirror = await mirror_target(
        uow,
        mirror.listing.id,
        version_id=mirror.version_id,
        snapshot_id=target.snapshot_id,
    )
    if mirror is None:
        return {}
    listing = mirror.listing
    plan_args: dict[str, Any] = {
        "reason": target.reason,
        "kuinn": True,
        "mirror_target": True,
        "open_other": await uow.listing_issues.open_field_codes(listing.id, (MIRROR_SOURCE,)),
        "listing": listing,
        "version_id": mirror.version_id,
        "marketplace_open": await uow.listing_issues.open_live_severities(
            listing.id, ADAPTER_SOURCES
        ),
    }
    first = plan_mirror(report, found, dismissed=set(), **plan_args)
    if not first.applies:
        return {}
    dismissed: set[str] = set()
    for key in first.rows:
        closed = await uow.listing_issues.latest_closed(listing.id, key)
        if closed is not None and closed.status == DISMISSED:
            dismissed.add(key)
    plan = plan_mirror(report, found, dismissed=dismissed, **plan_args) if dismissed else first
    return await apply_mirror(uow, listing, plan)


def _results(scan_id: uuid.UUID, report: HealthReport) -> list[HealthCheckResult]:
    return [
        HealthCheckResult(scan_id=scan_id, **rf.result_columns(check_id, result))
        for check_id, result in sorted(rf.check_results(report).items())
    ]


def _issues(
    scan_id: uuid.UUID, report: HealthReport, links: Mapping[str, uuid.UUID]
) -> list[HealthIssue]:
    rows: list[HealthIssue] = []
    for issue in rf.issues(report):
        columns = rf.issue_columns(issue)
        if columns["fix"] is None:  # SQL NULL, never the JSON `null` `ck_health_issues_fix` refuses
            columns["fix"] = null()
        rows.append(
            HealthIssue(scan_id=scan_id, listing_issue_id=links.get(rf.issue_key(issue)), **columns)
        )
    return rows


async def store_report(
    uow: TenantUnitOfWork,
    target: ScanTarget,
    report: HealthReport,
    *,
    digest: bytes,
    cost_usd: Decimal,
    found: FindingSet,
    mirror: MirrorTarget | None,
    previous_scan_id: uuid.UUID | None = None,
    category_pack_version: int | None = None,
    on_stored: StoreHook | None = None,
    keywords: KeywordTarget | None = None,
) -> bool:
    """Write the `succeeded` scan, its results and issues, and its Inbox mirror (module
    docstring); False (nothing written) when the scan's row is already there.
    `category_pack_version` is the request's (`HealthListing.category_pack_version`): the
    report does not carry it; None (no pack yet) stores NULL, as does a version outside
    1..`PG_INT_MAX`."""
    scans = uow.health_scans
    if await scans.get(target.scan_id) is not None:
        return False
    links = await _mirror(uow, target, report, found, mirror)
    summary = dict(rf.summary_columns(report))
    if previous_scan_id is not None:
        summary["previous_scan_id"] = previous_scan_id
    summary["category_pack_version"] = _pack_version(category_pack_version)
    await scans.add_finished(
        target.scan_id,
        status="succeeded",
        input_digest=digest,
        cost_usd=cost_usd,
        **target.columns(),
        **summary,
    )
    await uow.health_check_results.add_many(_results(target.scan_id, report))
    await uow.health_issues.add_many(_issues(target.scan_id, report, links))
    await store_keyword_set(
        uow,
        target.scan_id,
        keywords,
        report.keywords,
        engine_version=report.engine_version,
        rated=is_rated(report),
    )
    if on_stored is not None:
        await on_stored(uow, target.scan_id)
    return True


def is_rated(report: HealthReport) -> bool:
    return report.overall != "insufficient_data"


def _pack_version(value: object) -> int | None:
    """`ck_health_scans_category_pack_version`: an int of 1..`PG_INT_MAX` (the column is a PG
    `integer`), else NULL, so a bad value never fails the store."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= PG_INT_MAX:
        return None
    return value


async def copy_reused(
    uow: TenantUnitOfWork,
    target: ScanTarget,
    source: HealthScan,
    *,
    found: FindingSet,
    mirror: MirrorTarget | None,
    on_stored: StoreHook | None = None,
    keywords: KeywordTarget | None = None,
) -> bool:
    """Store `source`'s report again as this scan's, at no cost (module docstring)."""
    report = HealthReport.model_validate(source.report)
    stored = await store_report(
        uow,
        target,
        report,
        digest=bytes(source.input_digest or b""),
        cost_usd=Decimal("0"),
        found=found,
        mirror=mirror,
        previous_scan_id=source.id,
        # the same digest is the same request, so the same pack
        category_pack_version=source.category_pack_version,
        on_stored=on_stored,
    )
    if stored:
        await copy_keyword_set(uow, target.scan_id, keywords, source.id, rated=is_rated(report))
    return stored
