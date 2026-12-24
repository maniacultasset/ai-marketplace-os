"""The listing-health retention prune (readiness Q7; DATABASE.md retention table, the
`listing_snapshots`, `health_scans`, `health_check_results`, `health_issues` and
`listing_keyword_sets` rows): the V2 growth tables, pruned as `migrator`.

**Why migrator.** `app_rw` holds no DELETE on any of these tables, and `health_scans`,
`health_check_results` and `listing_keyword_sets` carry the 0042/07 append-only guard, which lets a
DELETE through only when the *session* user is `migrator` and `app.prune_table` names the table (a
SECURITY DEFINER function would not pass: it changes `current_user`, never `session_user`). So the
daily maintenance job runs this step on its migrator connection (ALEMBIC_DATABASE_URL), the way
the account purge does, and sets `app.prune_table` (transaction-local) before every DELETE. No
function and no migration.

**Shape** (as `retention.py`): one tenant at a time, every statement names the tenant, at most
`BATCH` rows per DELETE, children first, each batch its own short transaction under
`lock_timeout` (a writer holding a row we want makes the batch fail fast, and the next run retries).
Order: keyword sets, then scans with their results and issues, then snapshots.

**What is kept** (each window is a Setting, floor 90 days, default 400):
- `listing_keyword_sets`: the newest set of each listing, and every set younger than the window.
- `health_scans` (with their `health_check_results` and `health_issues`): every scan younger than
  the window; the newest scan and the newest `succeeded` scan of each target (a draft scan's
  listing; a snapshot scan's account and seller SKU); every scan a fix names
  (`optimization_versions.before_scan_id|after_scan_id|verify_scan_id`); every scan a remaining
  keyword set names; every scan with an issue mirrored to an open Inbox row; for each open
  monitor `HEALTH_SCORE_DROP` row, the scan of its job and that scan's score-drop baseline (the
  `HealthScanRepository.previous_for_sku` rule: the newest earlier succeeded scan of the SKU on
  the same rubric that rated other content), which the drop's close rule reads again; and,
  transitively, the `previous_scan_id` of every kept scan (a reused copy pins its source: the
  self-FK is NO ACTION and the guard refuses clearing it). Scans go referrer first, so a batch never
  deletes a scan another remaining scan names.
- `listing_snapshots`: every row younger than the window; per (account, seller SKU) the newest
  row by `fetched_at` and by `created_at`, and the newest row older than the window (the
  monitor's previous-row compare); every row a remaining scan or keyword set names, or a live
  `health_scan` job's payload names (its scan row would otherwise fail its FK at store); and the
  rows the monitor's drift baseline reads (`pick_drift_baseline`): for a SKU of a Kuinn listing
  its oldest row; for an adopted (import-rooted) listing of the SKU, the first row fetched at or
  after its `first_published_at` (the read it was adopted from, its baseline until Kuinn's
  first publish); and, for each of its listings' last finished own publish, the last row at or
  before it, the first row after it and every row inside the publish landing span
  (`MONITOR_PUBLISH_GRACE_S`). Snapshots go one account at a time, a page of SKUs per pass.

**Executor.** The SQL runs through a small `PruneTransaction` port (execute for a row count, fetch
for rows), so the same statements run on the maintenance job's async migrator engine and, in the
DB tests, on a psycopg connection under `SET SESSION AUTHORIZATION migrator`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.sql.elements import TextClause

from app.core.config import get_settings

BATCH: Final = 1000
# scans deleted per transaction with their results (at most ~60 each) and issues
SCAN_CHUNK: Final = 50
# SKUs of one account read per snapshot pass
SKU_PAGE: Final = 200
# a bound on one tenant's work per table and run, so the daily job ends; the rest waits a day
MAX_BATCHES: Final = 200
FLOOR_DAYS: Final = 90
DEFAULT_DAYS: Final = 400
# the job statuses that are finished (as `retention.py`'s job chains)
TERMINAL_JOB_STATUSES: Final = ("succeeded", "partial", "failed", "cancelled", "dead_letter")
# `prune_tenant`'s keys, in run order
PRUNED_TABLES: Final = (
    "listing_keyword_sets",
    "health_check_results",
    "health_issues",
    "health_scans",
    "listing_snapshots",
)
# the 0042/07 guard's GUC; transaction-local, so each batch sets it again
_PRUNE_TABLE: Final = text("SELECT set_config('app.prune_table', :table, true)")
_LOCK_TIMEOUT: Final = text("SET LOCAL lock_timeout = '5s'")
_STATEMENT_TIMEOUT: Final = text("SET LOCAL statement_timeout = '120s'")
_TERMINAL_SQL: Final = ", ".join(f"'{s}'" for s in TERMINAL_JOB_STATUSES)


@dataclass(frozen=True)
class Windows:
    """Retention windows in days (Settings `*_RETENTION_DAYS`)."""

    keyword_sets: int = DEFAULT_DAYS
    scans: int = DEFAULT_DAYS
    snapshots: int = DEFAULT_DAYS
    # how long a publish may take to show on the marketplace: the monitor's landing span
    # (`MONITOR_PUBLISH_GRACE_S`, passed by the caller; a unit test keeps the default equal)
    landing_s: int = 172_800

    def __post_init__(self) -> None:
        for name in ("keyword_sets", "scans", "snapshots"):
            days = getattr(self, name)
            if not isinstance(days, int) or days < FLOOR_DAYS:
                raise ValueError(f"{name} retention must be at least {FLOOR_DAYS} days")


class PruneTransaction(Protocol):
    """One open transaction on a migrator session."""

    async def execute(self, stmt: TextClause, params: Mapping[str, Any]) -> int:
        """Run `stmt`; the rows it changed."""

    async def fetch(self, stmt: TextClause, params: Mapping[str, Any]) -> list[tuple[Any, ...]]:
        """Run `stmt`; its rows."""


Begin = Callable[[], AbstractAsyncContextManager[PruneTransaction]]


# ---- the SQL ----

DUE_TENANTS: Final = text("""
    SELECT tenant_id FROM listing_keyword_sets
     WHERE created_at < now() - make_interval(days => :keyword_days)
    UNION
    SELECT tenant_id FROM health_scans
     WHERE created_at < now() - make_interval(days => :scan_days)
    UNION
    SELECT tenant_id FROM listing_snapshots
     WHERE created_at < now() - make_interval(days => :snapshot_days)
    ORDER BY 1
    """)

KEYWORD_SETS: Final = text("""
    WITH ranked AS (
      SELECT k.id, k.created_at,
             row_number() OVER (PARTITION BY k.listing_id
                                ORDER BY k.created_at DESC, k.id DESC) AS newest
        FROM listing_keyword_sets k
       WHERE k.tenant_id = :t
    ),
    doomed AS (
      SELECT id FROM ranked
       WHERE newest > 1 AND created_at < now() - make_interval(days => :days)
       ORDER BY created_at, id
       LIMIT :batch
    )
    DELETE FROM listing_keyword_sets
     WHERE tenant_id = :t AND id IN (SELECT id FROM doomed)
    """)

# The scans to keep (module docstring); `ranked` is every scan of the tenant.
_KEPT_SCANS: Final = """
    WITH RECURSIVE targets AS (
      SELECT h.id, h.status, h.created_at,
             CASE WHEN h.snapshot_id IS NULL THEN 'l:' || h.listing_id::text
                  ELSE 's:' || s.marketplace_account_id::text || '/' || s.seller_sku END AS target
        FROM health_scans h
        LEFT JOIN listing_snapshots s ON s.tenant_id = h.tenant_id AND s.id = h.snapshot_id
       WHERE h.tenant_id = :t
    ),
    drops AS (
      SELECT h.id, h.created_at, h.checks_version, h.engine_version, h.category_pack_version,
             s.marketplace_account_id AS account_id, s.seller_sku, s.content_digest
        FROM listing_issues l
        JOIN health_scans h ON h.tenant_id = l.tenant_id AND h.job_run_id = l.job_id
        JOIN listing_snapshots s ON s.tenant_id = h.tenant_id AND s.id = h.snapshot_id
       WHERE l.tenant_id = :t AND l.status = 'open' AND l.source = 'monitor'
         AND l.error_code = 'HEALTH_SCORE_DROP'
    ),
    ranked AS (
      SELECT id, status, created_at,
             row_number() OVER (PARTITION BY target
                                ORDER BY created_at DESC, id DESC) AS newest,
             row_number() OVER (PARTITION BY target, status = 'succeeded'
                                ORDER BY created_at DESC, id DESC) AS newest_of_kind
        FROM targets
    ),
    seeds AS (
      SELECT id FROM ranked
       WHERE created_at >= now() - make_interval(days => :days)
          OR newest = 1
          OR (status = 'succeeded' AND newest_of_kind = 1)
      UNION
      SELECT o.before_scan_id FROM optimization_versions o WHERE o.tenant_id = :t
      UNION
      SELECT o.after_scan_id FROM optimization_versions o
       WHERE o.tenant_id = :t AND o.after_scan_id IS NOT NULL
      UNION
      SELECT o.verify_scan_id FROM optimization_versions o
       WHERE o.tenant_id = :t AND o.verify_scan_id IS NOT NULL
      UNION
      SELECT k.scan_id FROM listing_keyword_sets k WHERE k.tenant_id = :t
      UNION
      SELECT i.scan_id FROM health_issues i
        JOIN listing_issues l ON l.tenant_id = i.tenant_id AND l.id = i.listing_issue_id
       WHERE i.tenant_id = :t AND l.status = 'open'
      UNION
      SELECT d.id FROM drops d
      UNION
      SELECT p.id FROM drops d
       CROSS JOIN LATERAL (
         SELECT b.id FROM health_scans b
           JOIN listing_snapshots bs ON bs.tenant_id = b.tenant_id AND bs.id = b.snapshot_id
          WHERE b.tenant_id = :t
            AND bs.marketplace_account_id = d.account_id AND bs.seller_sku = d.seller_sku
            AND b.status = 'succeeded' AND b.id <> d.id
            AND b.checks_version = d.checks_version AND b.engine_version = d.engine_version
            AND b.category_pack_version IS NOT DISTINCT FROM d.category_pack_version
            AND b.score IS NOT NULL AND b.band IS DISTINCT FROM 'insufficient_data'
            AND bs.content_digest IS DISTINCT FROM d.content_digest
            AND (b.created_at < d.created_at OR (b.created_at = d.created_at AND b.id < d.id))
          ORDER BY b.created_at DESC, b.id DESC
          LIMIT 1
       ) p
    ),
    kept AS (
      SELECT id FROM seeds
      UNION
      SELECT h.previous_scan_id FROM health_scans h
        JOIN kept ON h.id = kept.id
       WHERE h.tenant_id = :t AND h.previous_scan_id IS NOT NULL
    )
"""

# the next scans to delete, oldest first, never one another scan still names
DOOMED_SCANS: Final = text(_KEPT_SCANS + """
    SELECT r.id FROM ranked r
     WHERE NOT EXISTS (SELECT 1 FROM kept WHERE kept.id = r.id)
       AND NOT EXISTS (SELECT 1 FROM health_scans c
                        WHERE c.tenant_id = :t AND c.previous_scan_id = r.id)
     ORDER BY r.created_at, r.id
     LIMIT :chunk
    """)  # noqa: S608 - fixed text; values are binds
SCAN_RESULTS: Final = text(
    "DELETE FROM health_check_results WHERE tenant_id = :t AND scan_id = ANY(:ids)"
)
SCAN_ISSUES: Final = text("DELETE FROM health_issues WHERE tenant_id = :t AND scan_id = ANY(:ids)")
SCANS: Final = text("DELETE FROM health_scans WHERE tenant_id = :t AND id = ANY(:ids)")

ACCOUNTS: Final = text("SELECT id FROM marketplace_accounts WHERE tenant_id = :t ORDER BY id")
# the next page of an account's SKUs that have a row older than the window
SNAPSHOT_SKUS: Final = text("""
    SELECT DISTINCT seller_sku FROM listing_snapshots
     WHERE tenant_id = :t AND marketplace_account_id = :a
       AND created_at < now() - make_interval(days => :days)
       AND seller_sku > :after
     ORDER BY seller_sku
     LIMIT :page
    """)
SNAPSHOTS: Final = text(f"""
    WITH sku_rows AS (
      SELECT s.id, s.seller_sku, s.listing_id, s.created_at, s.fetched_at,
             s.created_at < now() - make_interval(days => :days) AS old,
             row_number() OVER (PARTITION BY s.seller_sku
                                ORDER BY s.fetched_at DESC, s.id DESC) AS by_fetched,
             row_number() OVER (PARTITION BY s.seller_sku
                                ORDER BY s.created_at DESC, s.id DESC) AS by_created,
             row_number() OVER (PARTITION BY s.seller_sku
                                ORDER BY s.created_at, s.id) AS oldest,
             row_number() OVER (PARTITION BY s.seller_sku,
                                  s.created_at < now() - make_interval(days => :days)
                                ORDER BY s.created_at DESC, s.id DESC) AS in_band
        FROM listing_snapshots s
       WHERE s.tenant_id = :t AND s.marketplace_account_id = :a
         AND s.seller_sku = ANY(:skus)
    ),
    sku_listings AS (
      SELECT DISTINCT seller_sku, listing_id FROM sku_rows WHERE listing_id IS NOT NULL
    ),
    cuts AS (
      SELECT x.seller_sku,
             (SELECT max(j.finished_at) FROM job_runs j
               WHERE j.tenant_id = :t AND j.listing_id = x.listing_id
                 AND j.kind = 'listing_publish' AND j.status IN ('succeeded', 'partial')
                 AND j.finished_at IS NOT NULL) AS cut
        FROM sku_listings x
    ),
    adopt_floors AS (
      SELECT l.marketplace_sku AS seller_sku, max(l.first_published_at) AS floor
        FROM listings l
       WHERE l.tenant_id = :t AND l.marketplace_account_id = :a
         AND l.marketplace_sku = ANY(:skus) AND l.first_published_at IS NOT NULL
         AND EXISTS (SELECT 1 FROM listing_versions v
                      WHERE v.tenant_id = :t AND v.listing_id = l.id
                        AND v.origin = 'import' AND v.parent_version_id IS NULL)
       GROUP BY l.marketplace_sku
    ),
    baseline AS (
      SELECT r.id FROM sku_rows r
       WHERE r.oldest = 1 AND EXISTS (SELECT 1 FROM cuts c WHERE c.seller_sku = r.seller_sku)
      UNION
      SELECT f.id FROM adopt_floors a
       CROSS JOIN LATERAL (
         SELECT r.id FROM sku_rows r
          WHERE r.seller_sku = a.seller_sku AND r.fetched_at >= a.floor
          ORDER BY r.created_at, r.id LIMIT 1
       ) f
      UNION
      SELECT b.id FROM cuts c
       CROSS JOIN LATERAL (
         (SELECT r.id FROM sku_rows r
           WHERE r.seller_sku = c.seller_sku AND r.created_at <= c.cut
           ORDER BY r.created_at DESC, r.id DESC LIMIT 1)
         UNION ALL
         (SELECT r.id FROM sku_rows r
           WHERE r.seller_sku = c.seller_sku AND r.created_at > c.cut
           ORDER BY r.created_at, r.id LIMIT 1)
         UNION ALL
         (SELECT r.id FROM sku_rows r
           WHERE r.seller_sku = c.seller_sku AND r.created_at > c.cut
             AND r.created_at <= c.cut + make_interval(secs => :landing_s))
       ) b
       WHERE c.cut IS NOT NULL
    ),
    doomed AS (
      SELECT r.id FROM sku_rows r
       WHERE r.old AND r.by_fetched > 1 AND r.by_created > 1 AND r.in_band > 1
         AND NOT EXISTS (SELECT 1 FROM baseline b WHERE b.id = r.id)
         AND NOT EXISTS (SELECT 1 FROM health_scans h
                          WHERE h.tenant_id = :t AND h.snapshot_id = r.id)
         AND NOT EXISTS (SELECT 1 FROM listing_keyword_sets k
                          WHERE k.tenant_id = :t AND k.snapshot_id = r.id)
         AND NOT EXISTS (SELECT 1 FROM job_runs j
                          WHERE j.tenant_id = :t AND j.kind = 'health_scan'
                            AND j.status NOT IN ({_TERMINAL_SQL})
                            AND j.payload_json ->> 'snapshot_id' = r.id::text)
       ORDER BY r.created_at, r.id
       LIMIT :batch
    )
    DELETE FROM listing_snapshots
     WHERE tenant_id = :t AND id IN (SELECT id FROM doomed)
    """)  # noqa: S608 - fixed text; values are binds


def drift_rows_kept(
    created: Sequence[datetime],
    cuts: Iterable[datetime | None],
    landing: timedelta,
    *,
    fetched: Sequence[datetime] = (),
    floor: datetime | None = None,
) -> set[int]:
    """The `baseline` CTE of `SNAPSHOTS` for one SKU of a Kuinn listing, in Python: the indices
    (into `created`, the SKU's rows in `(created_at, id)` order) it keeps so that
    `pick_drift_baseline` (after `adopted_rows`) answers the same for every cut once any other
    row is gone. The oldest row; for an adopted listing (`floor` its `first_published_at`,
    `fetched` the rows' `fetched_at`) the first row fetched at or after the floor; for each cut,
    the last row at or before it, the first row after it and every row in
    `(cut, cut + landing]`. The unit suite holds this rule to `pick_drift_baseline`, and the DB
    suite checks the SQL keeps every row it keeps."""
    kept: set[int] = {0} if created else set()
    if floor is not None:
        kept.update(next(([i] for i, at in enumerate(fetched) if at >= floor), []))
    for cut in cuts:
        if cut is None:
            continue
        before = [i for i, at in enumerate(created) if at <= cut]
        after = [i for i, at in enumerate(created) if at > cut]
        if before:
            kept.add(before[-1])
        if after:
            kept.add(after[0])
        kept.update(i for i in after if created[i] <= cut + landing)
    return kept


# ---- the runner ----


@asynccontextmanager
async def _guarded(begin: Begin) -> AsyncIterator[PruneTransaction]:
    """One short transaction with the lock and statement timeouts set."""
    async with begin() as tx:
        await tx.execute(_LOCK_TIMEOUT, {})
        await tx.execute(_STATEMENT_TIMEOUT, {})
        yield tx


async def _delete(
    tx: PruneTransaction, table: str, stmt: TextClause, params: Mapping[str, Any]
) -> int:
    """One guarded DELETE: the prune GUC names `table` first (0042/07)."""
    await tx.execute(_PRUNE_TABLE, {"table": f"public.{table}"})
    return await tx.execute(stmt, params)


async def _drain(begin: Begin, table: str, stmt: TextClause, params: Mapping[str, Any]) -> int:
    """Batches of `stmt`, each in its own transaction, until one deletes fewer than a batch (or
    `MAX_BATCHES` ran); the rows deleted."""
    rows = 0
    for _ in range(MAX_BATCHES):
        async with _guarded(begin) as tx:
            deleted = await _delete(tx, table, stmt, {**params, "batch": BATCH})
        rows += deleted
        if deleted < BATCH:
            break
    return rows


async def prune_keyword_sets(begin: Begin, tenant_id: uuid.UUID, days: int) -> int:
    return await _drain(begin, "listing_keyword_sets", KEYWORD_SETS, {"t": tenant_id, "days": days})


async def prune_scans(begin: Begin, tenant_id: uuid.UUID, days: int) -> dict[str, int]:
    """Chunks of `SCAN_CHUNK` doomed scans, each in one transaction: results, issues, scans."""
    out = {"health_check_results": 0, "health_issues": 0, "health_scans": 0}
    params = {"t": tenant_id, "days": days, "chunk": SCAN_CHUNK}
    for _ in range(MAX_BATCHES):
        async with _guarded(begin) as tx:
            ids = [row[0] for row in await tx.fetch(DOOMED_SCANS, params)]
            if not ids:
                break
            scoped = {"t": tenant_id, "ids": ids}
            out["health_check_results"] += await _delete(
                tx, "health_check_results", SCAN_RESULTS, scoped
            )
            out["health_issues"] += await _delete(tx, "health_issues", SCAN_ISSUES, scoped)
            out["health_scans"] += await _delete(tx, "health_scans", SCANS, scoped)
    return out


async def prune_snapshots(begin: Begin, tenant_id: uuid.UUID, windows: Windows) -> int:
    """One account at a time, a page of its SKUs per pass (module docstring)."""
    async with _guarded(begin) as tx:
        accounts = [row[0] for row in await tx.fetch(ACCOUNTS, {"t": tenant_id})]
    rows = 0
    for account_id in accounts:
        after = ""
        for _ in range(MAX_BATCHES):
            async with _guarded(begin) as tx:
                skus = [
                    str(row[0])
                    for row in await tx.fetch(
                        SNAPSHOT_SKUS,
                        {
                            "t": tenant_id,
                            "a": account_id,
                            "days": windows.snapshots,
                            "after": after,
                            "page": SKU_PAGE,
                        },
                    )
                ]
            if not skus:
                break
            rows += await _drain(
                begin,
                "listing_snapshots",
                SNAPSHOTS,
                {
                    "t": tenant_id,
                    "a": account_id,
                    "skus": skus,
                    "days": windows.snapshots,
                    "landing_s": windows.landing_s,
                },
            )
            if len(skus) < SKU_PAGE:
                break
            after = skus[-1]
    return rows


async def prune_tenant(begin: Begin, tenant_id: uuid.UUID, windows: Windows) -> dict[str, int]:
    """One tenant's prune, children first; `{table: rows deleted}` in `PRUNED_TABLES` order."""
    keyword_sets = await prune_keyword_sets(begin, tenant_id, windows.keyword_sets)
    scans = await prune_scans(begin, tenant_id, windows.scans)
    snapshots = await prune_snapshots(begin, tenant_id, windows)
    return {"listing_keyword_sets": keyword_sets, **scans, "listing_snapshots": snapshots}


def windows_from_settings(landing_s: int) -> Windows:
    settings = get_settings()
    return Windows(
        keyword_sets=settings.listing_keyword_set_retention_days,
        scans=settings.health_scan_retention_days,
        snapshots=settings.listing_snapshot_retention_days,
        landing_s=landing_s,
    )


async def due_tenants(session: Any, windows: Windows) -> list[uuid.UUID]:
    """Tenants with a row older than its window. Cross-tenant: run it only in `platform_scope()`
    (the read roles see `tenant_id` and `created_at` of all three tables)."""
    result = await session.execute(
        DUE_TENANTS,
        {
            "keyword_days": windows.keyword_sets,
            "scan_days": windows.scans,
            "snapshot_days": windows.snapshots,
        },
    )
    return [row[0] for row in result.all()]


class _AsyncTransaction:
    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    async def execute(self, stmt: TextClause, params: Mapping[str, Any]) -> int:
        result = await self._connection.execute(stmt, dict(params))
        return int(getattr(result, "rowcount", 0) or 0)

    async def fetch(self, stmt: TextClause, params: Mapping[str, Any]) -> list[tuple[Any, ...]]:
        result = await self._connection.execute(stmt, dict(params))
        return [tuple(row) for row in result.all()]


@asynccontextmanager
async def pruner() -> AsyncIterator[Begin]:
    """A migrator engine (ALEMBIC_DATABASE_URL, one connection) for one maintenance run; yields
    `begin`, which opens one transaction."""
    url = get_settings().alembic_database_url
    if url is None:
        raise RuntimeError("the listing-health prune needs ALEMBIC_DATABASE_URL")
    engine = create_async_engine(url, pool_size=1, max_overflow=0)

    @asynccontextmanager
    async def begin() -> AsyncIterator[PruneTransaction]:
        async with engine.begin() as connection:
            yield _AsyncTransaction(connection)

    try:
        yield begin
    finally:
        await engine.dispose()
