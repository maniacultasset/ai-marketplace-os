"""`job_runs` (DATABASE.md §5.4 :928-950; ADR-0004): the one enqueue helper and the state moves of
the job spine. Every write names the tenant and, for a running job, fences on the claimed
`attempt`, so a worker whose lease was reaped can never overwrite the newer attempt's row.

- `enqueue`: INSERT the row and defer its queue entry in the caller's transaction (DW1); a
  repeated `idempotency_key` returns the existing row and defers nothing. The job key derived
  from an HTTP key is scoped to that key's current lifetime (`job_idempotency_key`).
- `claim`: the DATABASE.md:1027 compare-and-set, also requiring a running tenant (PLAN D14).
- `finish`, `release_retry`, `release_shutdown`: the wrapper's terminal write and its two
  releases, all fenced on `status = 'running' AND attempt = :claimed`.
- `cancel_queued`, `cancel_non_running`, `reap`, `requeue`: the API cancel, the non-running
  tenant cancel, the reaper and the staff requeue.
- B19 `defer=False` (a generation past its tenant's live cap): the row is written `queued` with no
  queue entry (`queue_job_id` NULL), so no worker can claim it; `promote_waiting_generations`
  gives the oldest ones their entries as slots free up and restarts their `queued_at`. Every
  reader of `queued` keeps treating it as live (one per listing, cancellable, kept by retention);
  the orphan sweep skips it (it reads rows with an entry only).
- `no_enqueue(reason)`: while it is open, `enqueue` refuses every job of every kind with
  `EnqueueRefused` before anything is written. The one-off Amazon dry run
  (`app.workers.amazon_preview`) runs inside it, so that process can never queue a publish, a
  resend, a fix or any other job.
- v2-4 (T5) monitor reads: `publishes_between` (our own publish in an event's window, D6/B4),
  `last_publish_at` (the drift close), `latest_monitor_watermark` (CD1).
"""

from __future__ import annotations

import builtins
import hashlib
import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from sqlalchemy import and_, case, exists, func, literal, null, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.elements import ColumnElement

from app.core.errors import ConflictError
from app.core.logging import get_logger
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import map_db_error, to_conflict
from app.db.models.listings import Listing
from app.db.models.ops import JobRun
from app.db.models.tenancy import Tenant
from app.db.queue import cancel_on_session, defer_on_session, retire_on_session
from app.db.session import get_engine
from app.repositories.base import TenantScopedRepository
from app.repositories.budget import DRAFTING_KINDS
from app.workers.policy import PHOTO_FACTS_READ_ENTITY, POLICIES, lock_for, priority_for
from app.workers.policy import lease_s as kind_lease_s

log = get_logger(__name__)
MAX_PAYLOAD_BYTES: Final = 64 * 1024  # DATABASE.md:941
_KEY_BEGAN: Final = text(
    "SELECT created_at FROM idempotency_keys WHERE tenant_id = :t AND key = :k"
)
RUNNING_TENANT: Final = ("trial", "active")
TERMINAL: Final = frozenset({"succeeded", "partial", "failed", "cancelled", "dead_letter"})
LIVE: Final = ("queued", "running")
_ENTITY_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")
DRAFT_ENTITY: Final = "import_draft"  # v2-2: the bulk draft driver's entity type
# v2-4 (T5): the monitor pass's entity type and the result key of its event watermark (CD1)
MONITOR_ENTITY: Final = "monitor_pass"
MONITOR_WATERMARK: Final = "watermark"
MONITOR_PENDING: Final = "pending_rescans"
# v2-4 (D6, T0 F3): every live-content write runs as `listing_publish` (the seller's publish, the
# V1 auto-fix resend in `resolution/run.py` and the v2-5 fix publish, which uses V1's path). A
# `partial` publish also wrote content, so it counts (provisional, CODE-PLAN T5).
MONITOR_PUBLISH_KINDS: Final = (JobKind.LISTING_PUBLISH.value,)
MONITOR_PUBLISH_DONE: Final = ("succeeded", "partial")
_ENQUEUE_REFUSED: ContextVar[str | None] = ContextVar("enqueue_refused", default=None)


class EnqueueRefused(RuntimeError):  # noqa: N818 - names the outcome, as WriteRefused does
    """`enqueue` was called inside `no_enqueue`: nothing was written."""


@contextmanager
def no_enqueue(reason: str) -> Iterator[None]:
    """Refuse every `enqueue` in this context (module docstring)."""
    token = _ENQUEUE_REFUSED.set(reason)
    try:
        yield
    finally:
        _ENQUEUE_REFUSED.reset(token)


# SI12: `size_chart_read` (0023 widened `ck_job_runs_entity_type`); SI13: `error_proposal` (0024);
# SI14: `category_suggestion` and `column_map` (0027)
ENTITY_TYPES: Final = frozenset(
    {
        "listing",
        "import",
        "image",
        "brand_document",
        "image_candidate",
        "size_chart_read",
        "error_proposal",
        "category_suggestion",
        "column_map",
        "photo_facts_read",
        "photo_match",
        "photo_links",  # G2 (0040)
        # V2 (0042, O4): a scan (entity = the pre-drawn scan id) and a proposed fix are
        # `health_scan` jobs; a monitor pass is a `monitor_pass` job about its account; a catalog
        # import, a bulk draft, a competitor refresh and a fee estimate are `bulk_import` jobs
        "health_scan",
        "optimization_version",
        "monitor_pass",
        "catalog_import",
        "import_draft",
        "competitor_refresh",
        "fee_estimate",
    }
)


def job_idempotency_key(
    http_key: str, kind: str, listing_id: uuid.UUID | None, began_at: datetime | None = None
) -> str:
    """DATABASE.md:940: `hex(sha256(http_key ':' kind ':' listing_id))`, one key per batch item.

    `began_at` is the `idempotency_keys.created_at` of the HTTP key's current lifetime; when
    given it is appended (`':' <ISO-8601 UTC, microseconds>`), so the job key lives exactly as
    long as the HTTP key and an expired key reused later derives a new one (audit
    CONCURRENCY-1/2: "an expired key counts as new")."""
    raw = f"{http_key}:{kind}:{listing_id or ''}"
    if began_at is not None:
        raw += ":" + began_at.astimezone(UTC).isoformat(timespec="microseconds")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EnqueueSpec:
    kind: JobKind
    entity_type: str
    entity_id: uuid.UUID
    created_by: uuid.UUID | None
    listing_id: uuid.UUID | None = None
    http_key: str | None = None  # batch items only; single-job endpoints pass None
    payload: dict[str, Any] | None = None
    batch_id: uuid.UUID | None = None
    parent_job_id: uuid.UUID | None = None
    max_attempts: int | None = None  # a requeue copies its parent's; else the kind's policy
    # S17b (PLAN D15(b)): a procrastinate lock; jobs sharing one never run at the same time,
    # and a waiting one stays unfetched (`todo`), holding no worker slot
    lock: str | None = None
    # SI11: a system job's own key (64 hex), for a job no HTTP key names (the dry run, an
    # automatic resend); a second enqueue with the same key returns the first job
    job_key: str | None = None
    # B19: False writes a waiting generation (module docstring): `queued`, no queue entry yet
    defer: bool = True


@dataclass(frozen=True, slots=True)
class Enqueued:
    job: JobRun
    created: bool


@dataclass(frozen=True, slots=True)
class Claimed:
    job: JobRun
    attempt: int


class NotEligibleError(Exception):
    """A staff requeue refused: unknown job, not `dead_letter`/`failed`, already requeued, or a
    tenant that is not `trial|active`. The message is a fixed phrase, never row data."""


@dataclass(frozen=True, slots=True)
class Reaped:
    """What the reaper did to one job: `requeued`, `dead_letter`, `cancelled` or `skipped`
    (another reaper holds it, or it is no longer an expired `running` row)."""

    action: str
    job: JobRun | None = None


async def cancel_queue_entry(session: Any, job: JobRun) -> bool:
    """Cancel the job's `todo` queue entry in the session's transaction (a no-op without one).
    The row is already `cancelled`, so a delivery that races this is dropped by the claim CAS."""
    if job.queue_job_id is None:
        return False
    return await cancel_on_session(session, job.queue_job_id)


async def job_tenant(session: Any, job_id: uuid.UUID) -> uuid.UUID | None:
    """The tenant of job `job_id`, or None. Cross-tenant: run it only in `platform_scope()`."""
    stmt = select(JobRun.tenant_id).where(JobRun.id == job_id)
    found: uuid.UUID | None = (await session.execute(stmt)).scalar_one_or_none()
    return found


@dataclass(frozen=True, slots=True)
class DeadLetter:
    job_id: uuid.UUID
    tenant_slug: str
    kind: str
    status: str
    attempt: int
    error_code: str | None
    finished_at: Any


async def list_dead_letters(
    session: Any, *, tenant_slug: str | None = None, limit: int = 100
) -> list[DeadLetter]:
    """The newest dead letters, ids and codes only (never payloads or reports). Cross-tenant:
    run it only in `platform_scope()` (the staff CLI, DATABASE.md:312)."""
    if isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("limit must be in 1..500")
    stmt = (
        select(
            JobRun.id,
            Tenant.slug,
            JobRun.kind,
            JobRun.status,
            JobRun.attempt,
            JobRun.error_code,
            JobRun.finished_at,
        )
        .join(Tenant, Tenant.id == JobRun.tenant_id)
        .where(JobRun.status == "dead_letter")
        .order_by(JobRun.finished_at.desc(), JobRun.id)
        .limit(limit)
    )
    if tenant_slug is not None:
        stmt = stmt.where(Tenant.slug == tenant_slug)
    return [DeadLetter(*row) for row in (await session.execute(stmt)).all()]


@dataclass(frozen=True, slots=True)
class EndedJob:
    finished_at: Any
    tenant_slug: str
    kind: str
    status: str
    listing_id: uuid.UUID | None
    error_code: str | None
    job_id: uuid.UUID


async def list_failed_jobs(session: Any, since: Any, *, limit: int) -> list[EndedJob]:
    """The newest jobs that ended `failed` or `dead_letter` since `since`, ids and codes only
    (never payloads or reports). A send the marketplace refused ends `failed`, so the dead letters
    alone miss it. Cross-tenant: run it only in `platform_scope()` (the staff CLI)."""
    stmt = (
        select(
            JobRun.finished_at,
            Tenant.slug,
            JobRun.kind,
            JobRun.status,
            JobRun.listing_id,
            JobRun.error_code,
            JobRun.id,
        )
        .join(Tenant, Tenant.id == JobRun.tenant_id)
        .where(JobRun.status.in_(("failed", "dead_letter")), JobRun.finished_at >= since)
        .order_by(JobRun.finished_at.desc(), JobRun.id)
        .limit(limit)
    )
    return [EndedJob(*row) for row in (await session.execute(stmt)).all()]


async def expired_running(session: Any, *, limit: int = 500) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """`(id, tenant_id)` of every `running` row whose lease has expired, oldest lease first.
    Cross-tenant: run it only in `platform_scope()` (the reaper, DATABASE.md:1028)."""
    stmt = (
        select(JobRun.id, JobRun.tenant_id)
        .where(JobRun.status == "running", JobRun.lease_expires_at < func.now())
        .order_by(JobRun.lease_expires_at)
        .limit(limit)
    )
    return [(row.id, row.tenant_id) for row in (await session.execute(stmt)).all()]


# The orphan sweep's read of the queue's own table (raw SQL, as every queue-table statement here:
# `procrastinate_jobs` has no tenant column; the ids come from this tenant's own rows): each
# entry's status, worker and seconds since it was last fetched (its newest `started` event).
_ENTRY_STATES: Final = text(
    "SELECT j.id, j.status::text, j.worker_id, EXTRACT(EPOCH FROM now() - ("
    "SELECT max(e.at) FROM procrastinate_events e WHERE e.job_id = j.id AND e.type = 'started'"
    ")) FROM procrastinate_jobs j WHERE j.id = ANY(:ids)"
)
# An entry in one of these states never runs again (`aborting` is legacy, unused since 3.0).
QUEUE_FINAL: Final = frozenset({"succeeded", "failed", "cancelled", "aborted"})
ORPHANED: Final = "orphaned"
LOST: Final = "lost"


# Audit JOBS-4: the `doing` entries of `job_runs` jobs (a periodic task's entry carries no
# `job_run_id`), with the seconds since each was last fetched (its newest `started` event), for
# the reaper's sweep of entries whose job already ended. Read and written on an engine connection
# as `app_rw`: the queue tables have no tenant column and no RLS, and `app_platform_ro` has no
# grant on them. Only queue ids, job ids and ages are read, never a payload.
_DOING_JOB_ENTRIES: Final = text(
    "SELECT j.id, j.args->>'job_run_id', EXTRACT(EPOCH FROM now() - ("
    "SELECT max(e.at) FROM procrastinate_events e WHERE e.job_id = j.id AND e.type = 'started'"
    ")) FROM procrastinate_jobs j WHERE j.status = 'doing' AND j.args ? 'job_run_id' "
    "ORDER BY j.id LIMIT :limit"
)
_RETIRE_DOING: Final = text(
    "UPDATE procrastinate_jobs SET status = 'failed', abort_requested = false "
    "WHERE id = ANY(:ids) AND status = 'doing' RETURNING id"
)


async def doing_job_entries(*, limit: int = 500) -> list[tuple[int, str | None, float | None]]:
    """`(queue job id, job_run_id arg, seconds since fetched)` of every `doing` job entry, oldest
    first (the reaper's lost-finish sweep, audit JOBS-4). Not tenant data: ids and ages only."""
    async with get_engine().connect() as connection:
        rows = (await connection.execute(_DOING_JOB_ENTRIES, {"limit": limit})).all()
    return [(int(r[0]), r[1], None if r[2] is None else float(r[2])) for r in rows]


async def retire_doing(queue_job_ids: list[int]) -> list[int]:
    """Finish the given entries as `failed` if they are still `doing`; the ids retired. Their
    jobs already ended in `job_runs`, so this only releases the entry (and its lock)."""
    if not queue_job_ids:
        return []
    async with get_engine().begin() as connection:
        rows = (await connection.execute(_RETIRE_DOING, {"ids": queue_job_ids})).all()
    return [int(r[0]) for r in rows]


def queue_drift(kind: str, entry: Any) -> str | None:
    """How a `queued` row's queue entry (an `_ENTRY_STATES` row, or None when it is gone) has
    drifted from it, or None when it will still run:

    - `orphaned`: the entry is `doing` with no worker (a pruned worker's, KNOWN-ISSUES §E), or
      `doing` for longer than the kind's lease (a lost `retry_job` under a live worker, audit
      JOBS-4): no delivery is running the row, so it gets a new entry.
    - `lost`: the entry is final or gone (the queue gave up after `INFRA_RETRY_CAP`
      infrastructure errors, audit JOBS-2): nothing will ever run the row, so it is ended."""
    if entry is None:
        return LOST
    status, worker_id, fetched_s = entry[1], entry[2], entry[3]
    if status in QUEUE_FINAL:
        return LOST
    if status != "doing":
        return None
    if worker_id is None:
        return ORPHANED
    lease = kind_lease_s(POLICIES[JobKind(kind)])
    return ORPHANED if fetched_s is not None and float(fetched_s) > lease else None


async def finished_jobs(session: Any, job_ids: list[uuid.UUID], *, grace_s: int) -> set[uuid.UUID]:
    """Of `job_ids`, those whose row is terminal and finished over `grace_s` seconds ago, or
    that no longer exist (audit JOBS-4: a queue entry still `doing` for such a job lost its
    `finish_job`). Cross-tenant: run it only in `platform_scope()` (the reaper)."""
    if not job_ids:
        return set()
    stmt = select(
        JobRun.id,
        JobRun.status.in_(TERMINAL)
        & (JobRun.finished_at < func.now() - timedelta(seconds=grace_s)),
    ).where(JobRun.id.in_(job_ids))
    rows = {row[0]: bool(row[1]) for row in (await session.execute(stmt)).all()}
    return {job_id for job_id in job_ids if rows.get(job_id, True)}


async def tenants_with_queued(session: Any, *, limit: int = 500) -> list[uuid.UUID]:
    """Every tenant holding a `queued` row, for the orphan sweep (KNOWN-ISSUES §E, S13a).
    Cross-tenant: only in `platform_scope()` (the reaper). The queue table itself is read in
    each tenant's own unit of work (`JobRunRepository.drifted_queued`)."""
    stmt = select(JobRun.tenant_id).where(JobRun.status == "queued").distinct().limit(limit)
    return [row.tenant_id for row in (await session.execute(stmt)).all()]


PHOTO_READ_STATUSES: Final = frozenset({"read", "unchanged", "failed", "not_read"})


@dataclass(frozen=True, slots=True)
class PhotoReadRow:
    """SI9 B7: the newest recorded photo read of a product (the job's `result_json`)."""

    status: str
    at: datetime
    written: int
    asked: int


def _photo_read(raw: object, at: datetime | None) -> PhotoReadRow | None:
    if not isinstance(raw, dict) or at is None or raw.get("status") not in PHOTO_READ_STATUSES:
        return None
    counts = [raw.get("written"), raw.get("asked")]
    if not all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 16 for n in counts):
        return None
    return PhotoReadRow(str(raw["status"]), at, int(raw["written"]), int(raw["asked"]))


def _photo_pairs(raw: object) -> tuple[tuple[str, str], ...] | None:
    if not isinstance(raw, list):
        return None
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if not (
            isinstance(item, list) and len(item) == 2 and all(isinstance(v, str) for v in item)
        ):
            return None
        pairs.append((item[0], item[1]))
    return tuple(pairs)


def _tenant_running() -> ColumnElement[bool]:
    """The job's tenant is `trial` or `active` (PLAN D14), correlated on `job_runs.tenant_id`."""
    return exists(
        select(Tenant.id).where(Tenant.id == JobRun.tenant_id, Tenant.status.in_(RUNNING_TENANT))
    )


def _waiting() -> ColumnElement[bool]:
    """B19: a waiting job: `queued` with no queue entry yet (module docstring)."""
    return and_(JobRun.status == "queued", JobRun.queue_job_id.is_(None))


def _holds_slot() -> ColumnElement[bool]:
    """A live job that holds a slot: `running`, or `queued` with its queue entry."""
    return or_(
        JobRun.status == "running",
        and_(JobRun.status == "queued", JobRun.queue_job_id.is_not(None)),
    )


async def tenants_with_waiting_generations(session: Any, *, limit: int = 500) -> list[uuid.UUID]:
    """B19: every tenant holding a waiting `listing_generate` job, for the reaper's promotion
    sweep. Cross-tenant: only in `platform_scope()` (the reaper)."""
    stmt = (
        select(JobRun.tenant_id)
        .where(JobRun.kind == JobKind.LISTING_GENERATE.value, _waiting())
        .distinct()
        .limit(limit)
    )
    return [row.tenant_id for row in (await session.execute(stmt)).all()]


def _payload_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def _iso_time(raw: object) -> datetime | None:
    """A stored ISO time (UTC when it names no zone), or None for anything else."""
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


class JobRunRepository(TenantScopedRepository[JobRun]):
    model = JobRun

    def _own_session(self) -> None:
        """Core DML skips the flush guard, so name the session's tenant here: a repository
        for tenant A inside tenant B's unit of work is refused before any statement."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("job_runs write for another tenant's unit of work")

    def _where(self, job_id: uuid.UUID, *extra: ColumnElement[bool]) -> list[ColumnElement[bool]]:
        if not isinstance(job_id, uuid.UUID):
            raise ValueError("job_id must be a UUID")
        return [JobRun.id == job_id, self._tenant_criterion(include_platform=False), *extra]

    async def _update_returning(
        self, job_id: uuid.UUID, where: list[ColumnElement[bool]], values: dict[str, Any]
    ) -> JobRun | None:
        self._own_session()
        stmt = self._scoped_write(update(JobRun).where(*where).values(**values)).returning(JobRun)
        row = (
            await self.db.execute(stmt, execution_options={"populate_existing": True})
        ).scalar_one_or_none()
        return row

    async def latest_for_entity(self, entity_type: str, entity_id: uuid.UUID) -> JobRun | None:
        """The newest job (by `queued_at`, then id) on one entity of this tenant (S17b D8)."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        stmt = (
            self._select()
            .where(JobRun.entity_type == entity_type, JobRun.entity_id == entity_id)
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def with_payload(
        self, entity_type: str, entity_id: uuid.UUID, payload_key: str, *, limit: int
    ) -> builtins.list[JobRun]:
        """The newest jobs of one entity whose payload has `payload_key`, newest first."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.entity_type == entity_type,
                JobRun.entity_id == entity_id,
                JobRun.payload_json.has_key(payload_key),
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def count_with_payload(
        self,
        entity_type: str,
        payload_key: str,
        *,
        since: datetime | None = None,
        where: tuple[str, str] | None = None,
    ) -> int:
        """How many jobs about `entity_type` carry `payload_key`, queued since `since` and with
        the text field `where` (name, value) inside it, whatever became of them."""
        filters = [JobRun.entity_type == entity_type, JobRun.payload_json.has_key(payload_key)]
        if since is not None:
            filters.append(JobRun.queued_at >= since)
        if where is not None:
            filters.append(JobRun.payload_json[payload_key][where[0]].astext == where[1])
        stmt = self._select().where(*filters).with_only_columns(func.count())
        return int((await self.db.execute(stmt)).scalar_one())

    async def live_among(self, job_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """The ids among `job_ids` of this tenant's jobs still `queued` or `running`, in one
        SELECT (V1.1: a photo match still `checking` reads as running while its job is live)."""
        ids = [i for i in job_ids if isinstance(i, uuid.UUID)]
        if not ids:
            return set()
        stmt = (
            self._select()
            .where(JobRun.id.in_(ids), JobRun.status.in_(LIVE))
            .with_only_columns(JobRun.id)
        )
        return set((await self.db.execute(stmt)).scalars().all())

    async def _newest_photo_record(
        self, product_id: uuid.UUID, key: str
    ) -> tuple[uuid.UUID, Any, datetime | None] | None:
        """(job id, `result_json[key]`, finished_at) of the product's newest finished photo read
        that recorded `key`: a `listing_generate` job of one of its listings (SI3), or, since
        V1.1, a photo read on upload (an `image_compliance` job about a `photo_facts_read`,
        entity = the product). Ties go to the larger job id, as before."""
        if not isinstance(product_id, uuid.UUID):
            raise ValueError("product_id must be a UUID")
        # The join follows the generate job's entity (`entity_type 'listing'`, `entity_id` = the
        # listing, as `enqueue_generate` writes it), so the plan is the product's listings
        # (`uq_listings_product_id_marketplace`) then `ix_job_runs_entity` probes, never a scan of
        # the tenant's finished jobs (no index on finished rows leads with `listing_id`).
        generated = (
            select(JobRun.id, JobRun.result_json[key], JobRun.finished_at)
            .select_from(JobRun)
            .join(
                Listing,
                and_(
                    Listing.tenant_id == JobRun.tenant_id,
                    JobRun.entity_type == "listing",
                    JobRun.entity_id == Listing.id,
                    JobRun.listing_id == Listing.id,
                ),
            )
            .where(
                self._criterion_for(JobRun),
                self._criterion_for(Listing),
                Listing.product_id == product_id,
                JobRun.kind == JobKind.LISTING_GENERATE.value,
                JobRun.finished_at.is_not(None),
                JobRun.result_json.has_key(key),
            )
            .order_by(JobRun.finished_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        uploaded = (  # `ix_job_runs_entity` on (entity_type, entity_id)
            select(JobRun.id, JobRun.result_json[key], JobRun.finished_at)
            .where(
                self._criterion_for(JobRun),
                JobRun.entity_type == PHOTO_FACTS_READ_ENTITY,
                JobRun.entity_id == product_id,
                JobRun.kind == JobKind.IMAGE_COMPLIANCE.value,
                JobRun.finished_at.is_not(None),
                JobRun.result_json.has_key(key),
            )
            .order_by(JobRun.finished_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        rows = [
            row
            for stmt in (generated, uploaded)
            if (row := (await self.db.execute(self._scoped_read(stmt))).first()) is not None
        ]
        if not rows:
            return None
        newest = max(rows, key=lambda r: (r[2], r[0]))
        return newest[0], newest[1], newest[2]

    async def latest_photo_set(self, product_id: uuid.UUID) -> tuple[tuple[str, str], ...] | None:
        """SI3 skip rule (CP-D2): the `photo_set` of the product's newest finished photo read that
        recorded one (`_newest_photo_record`: a generation of one of its listings, or a read on
        upload); None when there is none. A malformed record reads as None (logged by job id),
        so the next run calls vision again."""
        found = await self._newest_photo_record(product_id, "photo_set")
        if found is None:
            return None
        job_id, raw, _ = found
        parsed = _photo_pairs(raw)
        if parsed is None:
            log.warning("jobs.photo_set_malformed", job_run_id=str(job_id))
        return parsed

    async def latest_photo_read(self, product_id: uuid.UUID) -> PhotoReadRow | None:
        """SI9 B7: the `photo_read` of the product's newest finished photo read that recorded one
        (`_newest_photo_record`); None when there is none. A malformed record reads as None,
        logged by job id."""
        found = await self._newest_photo_record(product_id, "photo_read")
        if found is None:
            return None
        job_id, raw, finished_at = found
        parsed = _photo_read(raw, finished_at)
        if parsed is None:
            log.warning("jobs.photo_read_malformed", job_run_id=str(job_id))
        return parsed

    # ---- enqueue (DW1, AC1-2) ----

    async def enqueue(self, spec: EnqueueSpec) -> Enqueued:
        refused = _ENQUEUE_REFUSED.get()
        if refused is not None:
            log.error("job.enqueue_refused", kind=str(spec.kind), reason=refused)
            raise EnqueueRefused(f"no job may be enqueued here ({refused})")
        self._own_session()
        kind = JobKind(spec.kind)
        if spec.entity_type not in ENTITY_TYPES:
            raise ValueError(f"unknown entity_type {spec.entity_type!r}")
        payload = dict(spec.payload or {})
        if _payload_bytes(payload) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"payload exceeds {MAX_PAYLOAD_BYTES} bytes")
        if spec.job_key is not None and spec.http_key is not None:
            raise ValueError("a job is keyed by an HTTP key or its own key, not both")
        key = (
            job_idempotency_key(
                spec.http_key, kind.value, spec.listing_id, await self._key_began(spec.http_key)
            )
            if spec.http_key is not None
            else spec.job_key
        )
        values: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "kind": kind.value,
            "entity_type": spec.entity_type,
            "entity_id": spec.entity_id,
            "listing_id": spec.listing_id,
            "idempotency_key": key,
            "payload_json": payload,
            "correlation_id": uuid.uuid4(),
            "parent_job_id": spec.parent_job_id,
            "created_by": spec.created_by,
            "batch_id": spec.batch_id,
            "max_attempts": (
                POLICIES[kind].max_attempts if spec.max_attempts is None else spec.max_attempts
            ),
        }
        insert = pg_insert(JobRun).values(**values)
        if key is not None:
            insert = insert.on_conflict_do_nothing(
                index_elements=[JobRun.tenant_id, JobRun.idempotency_key],
                index_where=JobRun.idempotency_key.is_not(None),
            )
        stmt = insert.returning(JobRun)
        try:
            job = (await self.db.execute(stmt)).scalar_one_or_none()
        except IntegrityError as exc:  # S21: ux_job_runs_live → 409 LISTING_BUSY
            raise to_conflict(exc) from exc
        except DBAPIError as exc:  # S21: a 0004 guard (the publish gate) → its DomainError
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        if job is None:
            existing = await self.db.execute(self._select().where(JobRun.idempotency_key == key))
            return Enqueued(existing.scalar_one(), created=False)
        if spec.defer:
            await self._defer(job, spec.lock)
        return Enqueued(job, created=True)

    async def _defer(self, job: JobRun, lock: str | None = None, *, promoted: bool = False) -> None:
        """The job's queue entry, in the caller's transaction, and its `queue_job_id`. A promoted
        job (B19) also restarts its `queued_at`: it counts the time on the queue, so the queue-age
        alert and the admin's oldest-queued age never read the backlog wait as a stalled queue."""
        queue_job_id = await defer_on_session(
            self.db,
            kind=job.kind,
            queue=job.queue,
            job_run_id=job.id,
            lock=lock or lock_for(job.kind, job.entity_type, self.tenant_id),
            priority=priority_for(job.kind, job.entity_type),
        )
        values: dict[str, Any] = {"queue_job_id": queue_job_id}
        if promoted:
            values["queued_at"] = func.now()
        stmt = (
            update(JobRun).where(*self._where(job.id)).values(**values).returning(JobRun.queued_at)
        )
        queued_at = (await self.db.execute(self._scoped_write(stmt))).scalar_one()
        set_committed_value(job, "queue_job_id", queue_job_id)
        set_committed_value(job, "queued_at", queued_at)

    # ---- S21 status-sync helpers (CP4) ----

    async def _key_began(self, http_key: str) -> datetime | None:
        """The start of the HTTP key's current lifetime (`begin()` sets it on a first use and on
        the reuse of an expired key), or None when the caller stored no key."""
        began = await self.db.execute(_KEY_BEGAN, {"t": self.tenant_id, "k": http_key})
        value = began.scalar_one_or_none()
        return value if isinstance(value, datetime) else None

    async def live_for_entity(
        self, kind: JobKind, entity_type: str, entity_id: uuid.UUID
    ) -> JobRun | None:
        """v2-1 T18 (B4): the newest live (`queued`/`running`) job of `kind` on one entity, for a
        job whose `listing_id` is NULL (the `ux_job_runs_live` index cannot hold it). Callers
        take `lock_entity` first, in the same transaction."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind(kind).value,
                JobRun.entity_type == entity_type,
                JobRun.entity_id == entity_id,
                JobRun.status.in_(LIVE),
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def live_listings(
        self, kind: JobKind, listing_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        """V2 week 2 T48: the listings among `listing_ids` with a live (`queued`/`running`) job of
        `kind`, in one query over `ux_job_runs_live`."""
        ids = sorted(set(listing_ids))
        if not ids:
            return set()
        stmt = (
            self._select()
            .where(
                JobRun.listing_id.in_(ids),
                JobRun.kind == JobKind(kind).value,
                JobRun.status.in_(LIVE),
            )
            .with_only_columns(JobRun.listing_id)
        )
        return {i for i in (await self.db.execute(stmt)).scalars() if i is not None}

    async def newest_for_entity(
        self, kind: JobKind, entity_type: str, entity_id: uuid.UUID
    ) -> JobRun | None:
        """The newest job of `kind` on one entity, whatever its status."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind(kind).value,
                JobRun.entity_type == entity_type,
                JobRun.entity_id == entity_id,
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def last_succeeded_at(
        self,
        kind: JobKind,
        entity_type: str,
        entity_id: uuid.UUID,
        *,
        free_stops: Sequence[str] = (),
        free_results: Mapping[str, Sequence[str]] = MappingProxyType({}),
    ) -> datetime | None:
        """v2-1 T18 (B9): the `finished_at` of the newest `succeeded` job of `kind` on one entity
        (the catalog import's per-account cooldown); a failed or live job never counts, and
        neither does a succeeded job whose `result_json.stopped` is one of `free_stops` (an
        import that stopped before reading, or on an account that left `active`) or whose
        `result_json` holds, under a key of `free_results`, one of that key's values (as text)."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        stops = sorted({str(s) for s in free_stops})
        free = (
            [func.coalesce(JobRun.result_json["stopped"].astext, "").not_in(stops)] if stops else []
        )
        free += [
            func.coalesce(JobRun.result_json[name].astext, "").not_in(sorted(values))
            for name, values in sorted(free_results.items())
        ]
        stmt = self._scoped_read(
            select(func.max(JobRun.finished_at)).where(
                self._criterion_for(JobRun),
                JobRun.kind == JobKind(kind).value,
                JobRun.entity_type == entity_type,
                JobRun.entity_id == entity_id,
                JobRun.status == "succeeded",
                *free,
            )
        )
        found = (await self.db.execute(stmt)).scalar_one_or_none()
        return found if isinstance(found, datetime) else None

    async def last_unsuccessful_at(
        self,
        kind: JobKind,
        entity_type: str,
        entity_id: uuid.UUID,
        *,
        stops: Sequence[str] = (),
        results: Mapping[str, Sequence[str]] = MappingProxyType({}),
    ) -> datetime | None:
        """W3CA-28: the `finished_at` of the newest job of `kind` on one entity that failed
        (`failed`, `dead_letter`) or succeeded with `result_json.stopped` in `stops`, or with one
        of a key's values (as text) under that key of `results` (the competitor refresh's short
        failure cooldown). A live or cancelled job never counts."""
        if not isinstance(entity_id, uuid.UUID):
            raise ValueError("entity_id must be a UUID")
        ended: ColumnElement[bool] = JobRun.status.in_(("failed", "dead_letter"))
        wanted = {"stopped": stops, **results}
        named = [
            JobRun.result_json[name].astext.in_(sorted({str(v) for v in values}))
            for name, values in sorted(wanted.items())
            if values
        ]
        if named:
            ended = or_(ended, and_(JobRun.status == "succeeded", or_(*named)))
        stmt = self._scoped_read(
            select(func.max(JobRun.finished_at)).where(
                self._criterion_for(JobRun),
                JobRun.kind == JobKind(kind).value,
                JobRun.entity_type == entity_type,
                JobRun.entity_id == entity_id,
                ended,
            )
        )
        found = (await self.db.execute(stmt)).scalar_one_or_none()
        return found if isinstance(found, datetime) else None

    async def count_live_entity_type(self, kind: JobKind, entity_type: str) -> int:
        """W3CA-28: the tenant's live (`queued`/`running`) jobs of `kind` about `entity_type`
        (the competitor refresh's per-tenant cap). Callers take a tenant `lock_entity` first."""
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind(kind).value,
                JobRun.entity_type == entity_type,
                JobRun.status.in_(LIVE),
            )
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def lock_entity(self, name: str) -> None:
        """v2-1 T18 (B4): a transaction advisory lock on `name` (for example
        `catalog_import:<account id>`), held until the transaction ends: the
        `imports.lock_tenant_imports` statement, parameterised."""
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("lock name must be 1-200 characters")
        self._own_session()
        await self.db.execute(_ENTITY_LOCK, {"k": name})

    async def live_for_listing(self, listing_id: uuid.UUID, kind: JobKind) -> JobRun | None:
        """The listing's live (`queued`/`running`) job of `kind`, if any."""
        stmt = self._select().where(
            JobRun.listing_id == listing_id,
            JobRun.kind == JobKind(kind).value,
            JobRun.status.in_(LIVE),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest_preview(self, listing_id: uuid.UUID, version_id: uuid.UUID) -> JobRun | None:
        """The newest marketplace dry run (`listing_status_sync`, `op = "preview"`) of one
        listing version (SI11 fix round 3)."""
        stmt = (
            self._select()
            .where(
                JobRun.listing_id == listing_id,
                JobRun.kind == JobKind.LISTING_STATUS_SYNC.value,
                JobRun.payload_json["op"].astext == "preview",
                JobRun.payload_json["version_id"].astext == str(version_id),
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def user_request_wait_s(
        self, listing_id: uuid.UUID, kind: JobKind, seconds: int
    ) -> int | None:
        """None when no job of `kind` a member requested (`created_by` set) was queued in the last
        `seconds`; else the whole seconds (at least 1) until the newest one leaves that window."""
        window = timedelta(seconds=seconds)
        newest = func.max(JobRun.queued_at)
        stmt = (
            self._select()
            .where(
                JobRun.listing_id == listing_id,
                JobRun.kind == JobKind(kind).value,
                JobRun.created_by.is_not(None),
                JobRun.queued_at > func.now() - window,
            )
            .with_only_columns(func.ceil(func.extract("epoch", newest + window - func.now())))
        )
        wait = (await self.db.execute(stmt)).scalar_one_or_none()
        return None if wait is None else max(1, int(wait))

    # ---- S16 brand_embed helpers (T9; CP6) ----

    async def count_live(self, kind: JobKind, *, source: str) -> int:
        """Live (`queued`/`running`) jobs of `kind` whose payload `source` is `source`."""
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind(kind).value,
                JobRun.status.in_(LIVE),
                JobRun.payload_json["source"].astext == source,
            )
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def has_queued(self, kind: JobKind, *, entity_id: uuid.UUID, source: str) -> bool:
        """A `queued` job of `kind` for `entity_id` and payload `source`, row-locked (FOR UPDATE)
        so a worker's claim CAS on it waits for the caller's transaction (CP6)."""
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind(kind).value,
                JobRun.status == "queued",
                JobRun.entity_id == entity_id,
                JobRun.payload_json["source"].astext == source,
            )
            .with_only_columns(JobRun.id)
            .limit(1)
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    # ---- v2-2 bulk draft reads (T13) ----

    async def sent_in_batch(self, batch_id: uuid.UUID) -> set[uuid.UUID]:
        """B3: the listings a bulk draft run already sent: `listing_id` of this tenant's
        `listing_generate` jobs carrying `batch_id` (`ix_job_runs_batch`)."""
        stmt = (
            self._select()
            .where(
                JobRun.batch_id == batch_id,
                JobRun.kind == JobKind.LISTING_GENERATE.value,
                JobRun.listing_id.is_not(None),
            )
            .with_only_columns(JobRun.listing_id)
            .distinct()
        )
        return {row[0] for row in (await self.db.execute(stmt)).all()}

    async def batch_state_counts(self, batch_id: uuid.UUID) -> dict[str, int]:
        """The batch's jobs by state, a waiting generation (`queued` with no queue entry) counted
        as `waiting`, apart from `queued`. Only the states found are keys."""
        state = case((_waiting(), literal("waiting")), else_=JobRun.status)
        stmt = (
            self._select()
            .where(JobRun.batch_id == batch_id)
            .with_only_columns(state, func.count())
            .group_by(state)
        )
        return {str(row[0]): int(row[1]) for row in (await self.db.execute(stmt)).all()}

    async def count_unstarted_reserving(self) -> dict[tuple[str, str], int]:
        """B5: this tenant's jobs of a drafting reserving kind (`DRAFTING_KINDS`: a queued scan
        draws on the scan budget, never the drafting one) that are `queued` and not yet started
        (waiting ones included), per `(kind, entity_type)`."""
        stmt = (
            self._select()
            .where(
                JobRun.kind.in_(DRAFTING_KINDS),
                JobRun.status == "queued",
                JobRun.started_at.is_(None),
            )
            .with_only_columns(JobRun.kind, JobRun.entity_type, func.count())
            .group_by(JobRun.kind, JobRun.entity_type)
        )
        return {(row[0], row[1]): int(row[2]) for row in (await self.db.execute(stmt)).all()}

    async def live_draft_run(self) -> JobRun | None:
        """D2: this tenant's live bulk draft driver (`bulk_import` on `import_draft`), if any."""
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind.BULK_IMPORT.value,
                JobRun.entity_type == DRAFT_ENTITY,
                JobRun.status.in_(LIVE),
            )
            .order_by(JobRun.queued_at, JobRun.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock_generate_enqueue(self) -> None:
        """The tenant's generate-enqueue advisory lock (transaction scope), so two concurrent
        generate requests, and the promotion of waiting ones, count the live jobs one after the
        other."""
        self._own_session()
        await self.db.execute(select(func.pg_advisory_xact_lock(self._generate_lock_key())))

    async def try_lock_generate_enqueue(self) -> bool:
        """The same lock without waiting (B19: a terminal transaction already holds the job's and
        its listing's rows, so waiting there could deadlock against a generate request that holds
        the lock and waits for that listing); False when another transaction holds it."""
        self._own_session()
        got = await self.db.execute(
            select(func.pg_try_advisory_xact_lock(self._generate_lock_key()))
        )
        return bool(got.scalar_one())

    def _generate_lock_key(self) -> ColumnElement[int]:
        return func.hashtextextended(f"listing_generate:{self.tenant_id}", 0)

    async def count_live_generations(self) -> int:
        """The tenant's `listing_generate` jobs that are `running`, or `queued` on the queue (a
        waiting one, with no queue entry yet, holds no slot)."""
        stmt = (
            self._select()
            .where(JobRun.kind == JobKind.LISTING_GENERATE.value, _holds_slot())
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def promote_waiting_generations(self, limit: int) -> list[JobRun]:
        """B19: up to `limit` of the tenant's waiting generations, oldest first (`queued_at`,
        then id), get their queue entries; the ones promoted. The caller holds the generate
        lock and computes `limit` from `count_live_generations` under it. A row another
        transaction holds (a cancel in flight) is skipped, never waited on."""
        if limit <= 0:
            return []
        self._own_session()
        stmt = (
            self._select()
            .where(JobRun.kind == JobKind.LISTING_GENERATE.value, _waiting())
            .order_by(JobRun.queued_at, JobRun.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        promoted = list((await self.db.execute(stmt)).scalars().all())
        for job in promoted:
            await self._defer(job, promoted=True)
        return promoted

    async def lock_brand_upload(self) -> None:
        """The tenant's brand-upload advisory lock (transaction scope; like S13 Q10)."""
        self._own_session()
        await self.db.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"brand_upload:{self.tenant_id}", 0)
                )
            )
        )

    # ---- the worker's claim and terminal writes (A5, A6) ----

    async def claim(
        self, job_id: uuid.UUID, lease_s: int, *, request_id: str | None = None
    ) -> Claimed | None:
        """`queued → running`, `attempt + 1`, a lease of `lease_s` seconds, only while the
        tenant is `trial` or `active`; a row with no `request_id` takes the worker's (so the
        job envelope always names one). None: a duplicate or stale delivery, or a stopped
        tenant."""
        job = await self._update_returning(
            job_id,
            self._where(
                job_id,
                JobRun.status == "queued",
                JobRun.attempt < JobRun.max_attempts,
                _tenant_running(),
            ),
            {
                "status": "running",
                "attempt": JobRun.attempt + 1,
                "started_at": func.now(),
                "lease_expires_at": func.now() + timedelta(seconds=lease_s),
                "request_id": func.coalesce(JobRun.request_id, request_id),
            },
        )
        return None if job is None else Claimed(job, job.attempt)

    async def cancel_non_running(self, job_id: uuid.UUID) -> JobRun | None:
        """A queued job of a tenant that is not `trial|active` → `cancelled` (PLAN D14)."""
        return await self._update_returning(
            job_id,
            self._where(job_id, JobRun.status == "queued", ~_tenant_running()),
            {"status": "cancelled", "finished_at": func.now()},
        )

    def _fence(self, job_id: uuid.UUID, attempt: int) -> list[ColumnElement[bool]]:
        return self._where(job_id, JobRun.status == "running", JobRun.attempt == attempt)

    async def finish(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        status: str,
        result_json: dict[str, Any] | None = None,
        error_report_json: dict[str, Any] | None = None,
        error_code: str | None = None,
        zero_reservation: bool = False,
    ) -> JobRun | None:
        """The terminal write of the claimed attempt; None when the fence drops it. A terminal
        row is immutable, so the budget reservation is zeroed here or never (S18 K2, CP10)."""
        if status not in TERMINAL:
            raise ValueError(f"{status!r} is not a terminal status")
        values: dict[str, Any] = {
            "status": status,
            # SQL NULL, not JSON `null`: the JSONB columns would store 'null' for None
            "result_json": null() if result_json is None else result_json,
            "error_report_json": null() if error_report_json is None else error_report_json,
            "error_code": error_code,
            "lease_expires_at": None,
            "finished_at": func.now(),
        }
        if zero_reservation:
            values["cost_reserved_usd"] = 0
        return await self._update_returning(job_id, self._fence(job_id, attempt), values)

    async def lock_running(self, job_id: uuid.UUID, attempt: int) -> JobRun | None:
        """The claimed attempt's row `FOR UPDATE`, or None when the fence no longer holds (the
        lease was reaped and a newer attempt owns the row): S18's terminal persist runs only
        after this check."""
        stmt = (
            self._select()
            .where(*self._fence(job_id, attempt))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def reserve_cost(self, job_id: uuid.UUID, attempt: int, amount: Any) -> bool:
        """Set the claimed attempt's budget reservation (S18 D10); False when fenced out."""
        row = await self._update_returning(
            job_id, self._fence(job_id, attempt), {"cost_reserved_usd": amount}
        )
        return row is not None

    async def release_retry(self, job_id: uuid.UUID, attempt: int) -> bool:
        """A retryable failure with attempts left: back to `queued`, the attempt kept."""
        row = await self._update_returning(
            job_id,
            self._fence(job_id, attempt),
            {"status": "queued", "lease_expires_at": None, "started_at": None},
        )
        return row is not None

    async def release_shutdown(self, job_id: uuid.UUID, attempt: int) -> bool:
        """A shutdown abort is not an attempt (s8 D6): back to `queued`, `attempt - 1`."""
        row = await self._update_returning(
            job_id,
            self._fence(job_id, attempt),
            {
                "status": "queued",
                "attempt": JobRun.attempt - 1,
                "lease_expires_at": None,
                "started_at": None,
            },
        )
        return row is not None

    async def set_result(self, job_id: uuid.UUID, attempt: int, result: dict[str, Any]) -> bool:
        """Progress on a running attempt (`result_json`, e.g. import progress); fenced."""
        row = await self._update_returning(
            job_id, self._fence(job_id, attempt), {"result_json": result}
        )
        return row is not None

    async def set_node(self, job_id: uuid.UUID, node: str, *, attempt: int | None = None) -> bool:
        """The transient pipeline stage of a running job (`emit_node_event`, BA:1536; S14b T5).
        Only a `running` row moves; a queued, terminal or foreign row is left as it is (False).
        With `attempt` (the pipeline's), it is fenced on that attempt too, so a reaped attempt
        never overwrites the node of the attempt that replaced it (KNOWN-ISSUES §E, S14b)."""
        where = (
            self._fence(job_id, attempt)
            if attempt is not None
            else self._where(job_id, JobRun.status == "running")
        )
        row = await self._update_returning(job_id, where, {"node": node})
        return row is not None

    # ---- product delete: the live jobs of one product ----

    async def live_for_product(
        self,
        *,
        listing_ids: list[uuid.UUID],
        image_ids: list[uuid.UUID],
        candidate_ids: list[uuid.UUID],
        product_ids: list[uuid.UUID],
    ) -> list[JobRun]:
        """The `queued` and `running` jobs of one product, locked `FOR UPDATE NOWAIT` in id order
        (a worker's claim CAS waits for the caller): its listings' jobs, its images' checks and
        size-chart reads, its image candidates and its classification. Another tenant's ids
        match nothing. The caller already holds the product and its listings, so a job row a
        worker holds is 409 `LISTING_BUSY` rather than a wait that could deadlock."""
        matches: list[ColumnElement[bool]] = []
        if listing_ids:
            matches.append(JobRun.listing_id.in_(listing_ids))
        if image_ids:
            matches.append(
                and_(
                    JobRun.entity_type.in_(("image", "size_chart_read")),
                    JobRun.entity_id.in_(image_ids),
                )
            )
        if candidate_ids:
            matches.append(
                and_(JobRun.entity_type == "image_candidate", JobRun.entity_id.in_(candidate_ids))
            )
        if product_ids:
            matches.append(
                and_(
                    JobRun.entity_type.in_(("category_suggestion", "photo_links")),
                    JobRun.entity_id.in_(product_ids),
                )
            )
        if not matches:
            return []
        stmt = (
            self._select()
            .where(JobRun.status.in_(LIVE), or_(*matches))
            .order_by(JobRun.id)
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )
        try:
            return list((await self.db.execute(stmt)).scalars())
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55P03":
                raise ConflictError(ErrorCode.LISTING_BUSY, "listings") from exc
            raise

    # ---- API cancel (A14) ----

    async def cancel_queued(self, job_id: uuid.UUID) -> JobRun | None:
        """`queued → cancelled`; None when the job is not queued (any other status is 409)."""
        return await self._update_returning(
            job_id,
            self._where(job_id, JobRun.status == "queued"),
            {"status": "cancelled", "finished_at": func.now()},
        )

    # ---- the reaper (A9; DATABASE.md:1028) ----

    async def reap(self, job_id: uuid.UUID, report_json: Any) -> Reaped:
        """One expired `running` row, locked `FOR UPDATE SKIP LOCKED` (a concurrent reaper skips
        it): a stopped tenant's job is `cancelled`; with attempts left it goes back to `queued`
        and is re-deferred (a new queue entry); exhausted, it is `dead_letter` with
        `report_json(job)` (`JOB_TIMEOUT`). The dead entry is retired in every case, so it can
        never run. A reaped attempt counts (s8 D6): the next claim takes `attempt + 1`."""
        self._own_session()
        locked = await self.db.execute(
            self._select()
            .where(
                JobRun.id == job_id,
                JobRun.status == "running",
                JobRun.lease_expires_at < func.now(),
            )
            .with_for_update(skip_locked=True)
        )
        job = locked.scalar_one_or_none()
        if job is None:
            return Reaped("skipped")
        if job.queue_job_id is not None:
            await retire_on_session(self.db, job.queue_job_id)
        fence = self._fence(job_id, job.attempt)
        stopped = await self._update_returning(
            job_id,
            [*fence, ~_tenant_running()],
            {"status": "cancelled", "lease_expires_at": None, "finished_at": func.now()},
        )
        if stopped is not None:
            return Reaped("cancelled", stopped)
        if job.attempt < job.max_attempts:
            done = await self._update_returning(
                job_id, fence, {"status": "queued", "lease_expires_at": None, "started_at": None}
            )
            if done is None:
                return Reaped("skipped")
            queue_job_id = await defer_on_session(
                self.db,
                kind=done.kind,
                queue=done.queue,
                job_run_id=done.id,
                lock=lock_for(done.kind, done.entity_type, done.tenant_id),
                priority=priority_for(done.kind, done.entity_type),
            )
            await self.db.execute(
                self._scoped_write(
                    update(JobRun).where(*self._where(job_id)).values(queue_job_id=queue_job_id)
                )
            )
            set_committed_value(done, "queue_job_id", queue_job_id)
            return Reaped("requeued", done)
        report = report_json(job)
        done = await self._update_returning(
            job_id,
            fence,
            {
                "status": "dead_letter",
                "lease_expires_at": None,
                "finished_at": func.now(),
                "error_report_json": report,
                "error_code": report.get("error_code"),
            },
        )
        return Reaped("dead_letter", done)

    async def _entry_states(self, queue_job_ids: list[int]) -> dict[int, Any]:
        found = await self.db.execute(_ENTRY_STATES, {"ids": queue_job_ids})
        return {int(row[0]): row for row in found.all()}

    async def drifted_queued(self, *, limit: int = 100) -> dict[str, list[uuid.UUID]]:
        """This tenant's `queued` rows whose queue entry drifted (`queue_drift`), oldest first:
        `{"orphaned": [...], "lost": [...]}`."""
        stmt = (
            self._select()
            .where(JobRun.status == "queued", JobRun.queue_job_id.is_not(None))
            .order_by(JobRun.queued_at)
            .limit(limit)
        )
        queued = [
            job
            for job in (await self.db.execute(stmt)).scalars().all()
            if job.queue_job_id is not None and job.queue_job_id.isdigit()
        ]
        drifted: dict[str, list[uuid.UUID]] = {ORPHANED: [], LOST: []}
        if not queued:
            return drifted
        states = await self._entry_states([int(job.queue_job_id or 0) for job in queued])
        for job in queued:
            found = queue_drift(job.kind, states.get(int(job.queue_job_id or 0)))
            if found is not None:
                drifted[found].append(job.id)
        return drifted

    async def _lock_drifted(self, job_id: uuid.UUID, want: str) -> JobRun | None:
        """The `queued` row locked `FOR UPDATE SKIP LOCKED` (a concurrent reaper skips it), if
        its entry still drifts as `want` under the lock; else None."""
        self._own_session()
        locked = await self.db.execute(
            self._select()
            .where(JobRun.id == job_id, JobRun.status == "queued")
            .with_for_update(skip_locked=True)
        )
        job = locked.scalar_one_or_none()
        if job is None or job.queue_job_id is None or not job.queue_job_id.isdigit():
            return None
        entry = (await self._entry_states([int(job.queue_job_id)])).get(int(job.queue_job_id))
        return job if queue_drift(job.kind, entry) == want else None

    async def redefer_orphan(self, job_id: uuid.UUID) -> JobRun | None:
        """A `queued` row whose queue entry is orphaned gets a new entry (the old one retired,
        so it can never run); the attempt is unchanged. Re-checked under the row lock, so a
        concurrent reaper never doubles it. None when the row no longer qualifies."""
        job = await self._lock_drifted(job_id, ORPHANED)
        if job is None or job.queue_job_id is None:
            return None
        await retire_on_session(self.db, job.queue_job_id)
        queue_job_id = await defer_on_session(
            self.db,
            kind=job.kind,
            queue=job.queue,
            job_run_id=job.id,
            lock=lock_for(job.kind, job.entity_type, job.tenant_id),
            priority=priority_for(job.kind, job.entity_type),
        )
        await self.db.execute(
            self._scoped_write(
                update(JobRun).where(*self._where(job_id)).values(queue_job_id=queue_job_id)
            )
        )
        set_committed_value(job, "queue_job_id", queue_job_id)
        return job

    async def end_lost(self, job_id: uuid.UUID, report_json: Any) -> Reaped:
        """A `queued` row whose queue entry is final or gone (audit JOBS-2) is ended, so the row
        matches the queue: a stopped tenant's job is `cancelled`, any other `dead_letter` with
        `report_json(job)` (`INTERNAL_ERROR`; staff may requeue it). The status guard has no
        `queued -> dead_letter` edge, so the reaper takes the row (`queued -> running`, the
        claim's edge, without counting an attempt) and dead-letters it (`running ->
        dead_letter`, its lease edge) in one transaction. Re-checked under the row lock;
        `skipped` when the row no longer qualifies."""
        job = await self._lock_drifted(job_id, LOST)
        if job is None:
            return Reaped("skipped")
        queued = self._where(job_id, JobRun.status == "queued")
        stopped = await self._update_returning(
            job_id,
            [*queued, ~_tenant_running()],
            {"status": "cancelled", "finished_at": func.now()},
        )
        if stopped is not None:
            return Reaped("cancelled", stopped)
        report = report_json(job)
        taken = await self._update_returning(
            job_id, queued, {"status": "running", "lease_expires_at": func.now()}
        )
        if taken is None:
            return Reaped("skipped")
        done = await self._update_returning(
            job_id,
            self._fence(job_id, taken.attempt),
            {
                "status": "dead_letter",
                "lease_expires_at": None,
                "finished_at": func.now(),
                "error_report_json": report,
                "error_code": report.get("error_code"),
            },
        )
        return Reaped("skipped") if done is None else Reaped("dead_letter", done)

    # ---- the staff requeue (A15; DATABASE.md:312; BACKEND-ARCHITECTURE:990-1031) ----

    async def requeue(self, old_id: uuid.UUID) -> tuple[JobRun, JobRun]:
        """A NEW row for a `dead_letter` or `failed` job (CANON.md:61): the same kind, entity,
        listing, payload, `created_by` and `max_attempts`, `parent_job_id` = the old row, a fresh
        `correlation_id`, no idempotency key, and a new queue entry. The old row is untouched
        (it is terminal). Returns (old, new); `NotEligibleError` otherwise."""
        self._own_session()
        old = (
            await self.db.execute(self._select().where(JobRun.id == old_id).with_for_update())
        ).scalar_one_or_none()
        if old is None:
            raise NotEligibleError("unknown job")
        if old.status not in ("dead_letter", "failed"):
            raise NotEligibleError("only a dead_letter or failed job is requeued")
        tenant_ok = (
            await self.db.execute(
                self._select()
                .where(JobRun.id == old_id, _tenant_running())
                .with_only_columns(JobRun.id)
            )
        ).scalar_one_or_none()
        if tenant_ok is None:
            raise NotEligibleError("the tenant is not trial or active")
        child = (
            await self.db.execute(
                self._select().where(JobRun.parent_job_id == old_id).with_only_columns(JobRun.id)
            )
        ).scalar_one_or_none()
        if child is not None:
            raise NotEligibleError("the job was already requeued")
        new = await self.enqueue(
            EnqueueSpec(
                kind=JobKind(old.kind),
                entity_type=old.entity_type,
                entity_id=old.entity_id,
                created_by=old.created_by,
                listing_id=old.listing_id,
                payload=dict(old.payload_json or {}),
                batch_id=old.batch_id,
                parent_job_id=old.id,
                max_attempts=old.max_attempts,
            )
        )
        return old, new.job

    # ---- v2-4 (T5; CD1, D6, B4): the monitor's job reads ----

    async def publishes_between(
        self, pairs: Sequence[tuple[uuid.UUID, datetime, datetime]]
    ) -> set[tuple[uuid.UUID, datetime, datetime]]:
        """The `(listing_id, start, end)` pairs in which a live-content write of the listing ended
        well: a `listing_publish` job (`MONITOR_PUBLISH_KINDS`) in `MONITOR_PUBLISH_DONE` whose
        `finished_at` is in `(start, end]`. One query over the pairs' listings and their widest
        span; each pair is matched in Python."""
        wanted = [p for p in pairs if isinstance(p[0], uuid.UUID)]
        if not wanted:
            return set()
        listing_ids = sorted({p[0] for p in wanted})
        stmt = (
            self._select()
            .where(
                JobRun.kind.in_(MONITOR_PUBLISH_KINDS),
                JobRun.status.in_(MONITOR_PUBLISH_DONE),
                JobRun.listing_id.in_(listing_ids),
                JobRun.finished_at > min(p[1] for p in wanted),
                JobRun.finished_at <= max(p[2] for p in wanted),
            )
            .with_only_columns(JobRun.listing_id, JobRun.finished_at)
        )
        finished: dict[uuid.UUID, list[datetime]] = {}
        for listing_id, at in (await self.db.execute(stmt)).all():
            finished.setdefault(listing_id, []).append(at)
        return {
            (lid, start, end)
            for lid, start, end in wanted
            if any(start < at <= end for at in finished.get(lid, ()))
        }

    async def last_publish_at(
        self, listing_ids: Sequence[uuid.UUID], *, until: datetime | None = None
    ) -> dict[uuid.UUID, datetime]:
        """The newest `finished_at` of a well-ended live-content write of each listing (the
        monitor's drift close and same-pass skip, CODE-PLAN B1), up to `until` when given (T50);
        a listing with none is absent."""
        wanted = sorted({i for i in listing_ids if isinstance(i, uuid.UUID)})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(
                JobRun.kind.in_(MONITOR_PUBLISH_KINDS),
                JobRun.status.in_(MONITOR_PUBLISH_DONE),
                JobRun.listing_id.in_(wanted),
                JobRun.finished_at.is_not(None),
            )
            .with_only_columns(JobRun.listing_id, func.max(JobRun.finished_at))
            .group_by(JobRun.listing_id)
        )
        if until is not None:
            stmt = stmt.where(JobRun.finished_at <= until)
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def db_now(self) -> datetime:
        """The database's `now()` (the transaction's start): the clock of `created_at`,
        `last_seen_at` and `finished_at`, so the monitor's window and freshness rules never mix
        it with the app clock."""
        value = (await self.db.execute(select(func.now()))).scalar_one()
        if not isinstance(value, datetime):  # pragma: no cover - the driver returns a datetime
            raise TypeError("now() did not return a timestamp")
        return value

    async def latest_monitor_pending(self, account_id: uuid.UUID) -> Any:
        """v2-4 (PLAN `MonitorPassResult.pending_rescans`): the raw `pending_rescans` of the same
        pass `latest_monitor_watermark` reads (the account's newest `succeeded` pass that stored
        a watermark); None when there is none. The caller parses it (`rescore.pending_in`)."""
        if not isinstance(account_id, uuid.UUID):
            raise ValueError("account_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind.MONITOR_PASS.value,
                JobRun.entity_type == MONITOR_ENTITY,
                JobRun.entity_id == account_id,
                JobRun.status == "succeeded",
                JobRun.result_json.has_key(MONITOR_WATERMARK),
            )
            .with_only_columns(JobRun.result_json[MONITOR_PENDING])
            .order_by(JobRun.finished_at.desc().nulls_last(), JobRun.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest_monitor_watermark(self, account_id: uuid.UUID) -> datetime | None:
        """CD1: the `watermark` of the account's newest `succeeded` monitor pass that stored one
        (a stopped pass stores none, so it never moves the window). None when there is none or
        the stored value is not an ISO time."""
        if not isinstance(account_id, uuid.UUID):
            raise ValueError("account_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind.MONITOR_PASS.value,
                JobRun.entity_type == MONITOR_ENTITY,
                JobRun.entity_id == account_id,
                JobRun.status == "succeeded",
                JobRun.result_json.has_key(MONITOR_WATERMARK),
            )
            .with_only_columns(JobRun.result_json[MONITOR_WATERMARK].astext)
            .order_by(JobRun.finished_at.desc().nulls_last(), JobRun.id.desc())
            .limit(1)
        )
        return _iso_time((await self.db.execute(stmt)).scalar_one_or_none())

    async def monitor_watermarks(self, account_id: uuid.UUID, *, since: datetime) -> list[datetime]:
        """V2 week 2 T52: the `watermark` of each `succeeded` monitor pass of the account that
        finished at or after `since`, so an old alert's own window can be read again."""
        if not isinstance(account_id, uuid.UUID):
            raise ValueError("account_id must be a UUID")
        stmt = (
            self._select()
            .where(
                JobRun.kind == JobKind.MONITOR_PASS.value,
                JobRun.entity_type == MONITOR_ENTITY,
                JobRun.entity_id == account_id,
                JobRun.status == "succeeded",
                JobRun.finished_at >= since,
                JobRun.result_json.has_key(MONITOR_WATERMARK),
            )
            .with_only_columns(JobRun.result_json[MONITOR_WATERMARK].astext)
        )
        found = [_iso_time(raw) for (raw,) in (await self.db.execute(stmt)).all()]
        return [at for at in found if at is not None]
