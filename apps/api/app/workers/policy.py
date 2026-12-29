"""The per-kind job policy (ADR-0004 §5-§6; DATABASE.md:937, :944; PLAN Decision 5).

One literal row per `JobKind`: the queue (it matches the `job_runs_set_queue` trigger; the V2
scan kinds run on `scan`, migration 0042), the body
timeout, `max_attempts` (generation 1, the rest 3) and whether transport, 5xx and 429 failures are
retried. The lease a claim takes is the timeout plus `LEASE_GRACE_S`. Backoff between transport
retries is 1 s doubling with jitter, capped at 60 s (BACKEND-ARCHITECTURE §8.3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from mkos_schemas.enums import JobKind

LEASE_GRACE_S: Final = 60
BACKOFF_CAP_S: Final = 60


@dataclass(frozen=True, slots=True)
class JobPolicy:
    kind: JobKind
    queue: str
    timeout_s: int
    max_attempts: int
    retry_transport: bool


def _row(kind: JobKind, queue: str, timeout_s: int, max_attempts: int, retry: bool) -> JobPolicy:
    return JobPolicy(kind, queue, timeout_s, max_attempts, retry)


POLICIES: Final[Mapping[JobKind, JobPolicy]] = MappingProxyType(
    {
        JobKind.LISTING_GENERATE: _row(JobKind.LISTING_GENERATE, "default", 300, 1, False),
        JobKind.LISTING_PUBLISH: _row(JobKind.LISTING_PUBLISH, "publish", 600, 3, True),
        JobKind.LISTING_STATUS_SYNC: _row(JobKind.LISTING_STATUS_SYNC, "publish", 120, 3, True),
        JobKind.BULK_IMPORT: _row(JobKind.BULK_IMPORT, "default", 1800, 3, True),
        JobKind.IMAGE_COMPLIANCE: _row(JobKind.IMAGE_COMPLIANCE, "default", 300, 3, True),
        JobKind.BRAND_EMBED: _row(JobKind.BRAND_EMBED, "default", 300, 3, True),
        # V2 (v2-0 CODE-PLAN B4): both on their own `scan` queue so scans never starve drafting.
        # A health scan is one paid judge call, so generation's rule: one attempt, no transport
        # retry. A monitor pass reads the marketplace only and retries like a status sync.
        JobKind.HEALTH_SCAN: _row(JobKind.HEALTH_SCAN, "scan", 300, 1, False),
        JobKind.MONITOR_PASS: _row(JobKind.MONITOR_PASS, "scan", 900, 3, True),
    }
)


# V1 hardening #8: procrastinate fetches the highest priority first within a queue. A publish
# (always human-approved) shares the `publish` slots with the status syncs, so it jumps any
# queued burst of daily syncs instead of waiting behind them. Every defer (enqueue, the reaper's
# requeue, the orphan re-defer) derives the priority from the kind and entity here.
PUBLISH_PRIORITY: Final = 10
# A generation waits for its Front photo's check (`app.workers.photo_wait`), and both run on the
# `default` queue's few slots: the check goes first, so waiting generations never starve it. Its
# tenant's AI lock follows the priority too, so it passes that tenant's other queued AI image jobs.
PHOTO_MATCH_PRIORITY: Final = 5
_PRIORITIES: Final[Mapping[JobKind, int]] = MappingProxyType(
    {JobKind.LISTING_PUBLISH: PUBLISH_PRIORITY}
)


def priority_for(kind: JobKind | str, entity_type: str | None = None) -> int:
    """The procrastinate priority of a queue entry of `kind` about an `entity_type` (0 unless
    listed above)."""
    known = JobKind(kind)
    if known is JobKind.IMAGE_COMPLIANCE and entity_type == PHOTO_MATCH_ENTITY:
        return PHOTO_MATCH_PRIORITY
    return _PRIORITIES.get(known, 0)


# S17b: image_compliance jobs run under a procrastinate queueing lock. V1 hardening #9: the lock
# is per tenant (`image_compliance:<tenant_id>`), so one brand's upload batch no longer holds up
# every other brand's checks; the per-tenant cap of live image jobs (`LIVE_IMAGE_JOB_CAP`) and
# the per-process child semaphore (`app.services.image_runner`) stay. S26: every defer (enqueue,
# the lease reaper's requeue, the orphan re-defer, the staff requeue) derives the lock from the
# kind and tenant here, so a re-deferred job never runs unlocked beside its tenant's other ones.
IMAGE_LOCK_PREFIX: Final = "image_compliance:"


def image_job_lock(tenant_id: object) -> str:
    """The lock of a tenant's upload image job."""
    if tenant_id is None:
        raise ValueError("an image job's lock needs its tenant")
    return f"{IMAGE_LOCK_PREFIX}{tenant_id}"


# SI7 (design §2.2): a candidate job is an `image_compliance` job about an `image_candidate`. It
# runs under its tenant's own lock, so a slow model call never holds up uploads, and one tenant
# runs one candidate at a time (PLAN D19).
CANDIDATE_ENTITY: Final = "image_candidate"
CANDIDATE_LOCK_PREFIX: Final = "image_candidate:"
# SI12 (PLAN D4): a size-chart read is an `image_compliance` job about a `size_chart_read`; it takes
# the same per-tenant AI image lock, so one AI image call runs per brand and uploads never wait.
SIZE_CHART_READ_ENTITY: Final = "size_chart_read"
# SI14 (PLAN D5): a classification and a column map are `image_compliance` jobs about a
# `category_suggestion` and a `column_map`; they take the same per-tenant AI lock.
CATEGORY_SUGGESTION_ENTITY: Final = "category_suggestion"
# Client feedback 11 Nov: a draft classification (before the product is saved) is a
# `category_suggestion` job on a fresh entity id whose payload names this key.
CATEGORY_DRAFT_PAYLOAD: Final = "category_draft"
COLUMN_MAP_ENTITY: Final = "column_map"
# V1.1: a photo read on upload is an `image_compliance` job about a `photo_facts_read` (entity =
# the product); it takes the same per-tenant AI lock, so one AI image call runs per brand.
PHOTO_FACTS_READ_ENTITY: Final = "photo_facts_read"
# V1.1 (client feedback item 9): a photo match is an `image_compliance` job about a `photo_match`
# (entity = the image); it takes the same per-tenant AI lock.
PHOTO_MATCH_ENTITY: Final = "photo_match"
# The same check before the product is saved is a `photo_match` job on the image id the save will
# register, whose payload names this key (`app.services.photo_draft`).
PHOTO_DRAFT_PAYLOAD: Final = "photo_draft"
# G2: a sheet photo download is an `image_compliance` job about `photo_links` (entity = the target
# product). Every one runs under one platform-wide lock, so at most one download job runs at a
# time across all tenants (it holds one of the 4 `default` slots for at most 240 s), a waiting
# download holds no worker slot, and neither uploads nor the AI image jobs wait on it.
PHOTO_LINKS_ENTITY: Final = "photo_links"
PHOTO_LINK_LOCK: Final = "photo_link"
# V2 (v2-3 T13): a tenant's health scans run one at a time (the `scan` queue has one slot too)
SCAN_LOCK_PREFIX: Final = "scan:"
# V2 (v2-1 T22; D9): a catalog import is a `bulk_import` job about a `catalog_import` (entity = the
# marketplace account). Every one runs under one platform-wide lock, so at most one catalog
# import reads a marketplace at a time across all tenants; a waiting one holds no worker slot.
CATALOG_IMPORT_ENTITY: Final = "catalog_import"
CATALOG_IMPORT_LOCK: Final = "catalog_import"
# V2 (v2-6 W3CA-25; PLAN D6): a competitor refresh is a `bulk_import` job about a
# `competitor_refresh` (entity = the listing, or the product when it needs none, V2 Week 2 T15).
# Every one runs under one platform-wide lock, so at most one competitor refresh reads Amazon's
# catalog and pricing at a time across all tenants; a waiting one holds no worker slot. The body's
# own time budget bounds how long one holds it.
COMPETITOR_REFRESH_ENTITY: Final = "competitor_refresh"
MARKET_READ_LOCK: Final = "market_read"
TENANT_LOCKED_ENTITIES: Final = frozenset(
    {
        CANDIDATE_ENTITY,
        SIZE_CHART_READ_ENTITY,
        CATEGORY_SUGGESTION_ENTITY,
        COLUMN_MAP_ENTITY,
        PHOTO_FACTS_READ_ENTITY,
        PHOTO_MATCH_ENTITY,
    }
)


def lock_for(
    kind: JobKind | str, entity_type: str | None = None, tenant_id: object | None = None
) -> str | None:
    """The procrastinate lock every queue entry of `kind` carries, or None (unserialised). An
    upload image job takes `image_compliance:<tenant_id>`; a candidate job
    (`entity_type='image_candidate'`) and a size-chart read (`size_chart_read`, SI12) take
    `image_candidate:<tenant_id>`; a sheet photo download (`photo_links`, G2) takes the one
    platform-wide `photo_link`. A listing-health scan (v2-3 T13, V20:41) takes `scan:<tenant_id>`,
    so a tenant's scans run one at a time; a monitor pass takes none. A catalog import (a
    `bulk_import` about a `catalog_import`, v2-1 T22) takes the one platform-wide
    `catalog_import`; a competitor refresh (a `bulk_import` about a `competitor_refresh`, v2-6
    W3CA-25) takes the one platform-wide `market_read`; every other `bulk_import` takes none."""
    known = JobKind(kind)
    if known is JobKind.BULK_IMPORT:
        if entity_type == CATALOG_IMPORT_ENTITY:
            return CATALOG_IMPORT_LOCK
        return MARKET_READ_LOCK if entity_type == COMPETITOR_REFRESH_ENTITY else None
    if known is JobKind.HEALTH_SCAN:
        if tenant_id is None:
            raise ValueError("a health scan job's lock needs its tenant")
        return f"{SCAN_LOCK_PREFIX}{tenant_id}"
    if known is not JobKind.IMAGE_COMPLIANCE:
        return None
    if entity_type == PHOTO_LINKS_ENTITY:
        return PHOTO_LINK_LOCK
    if entity_type in TENANT_LOCKED_ENTITIES:
        if tenant_id is None:
            raise ValueError("a candidate or size-chart read job's lock needs its tenant")
        return f"{CANDIDATE_LOCK_PREFIX}{tenant_id}"
    return image_job_lock(tenant_id)


def lease_s(policy: JobPolicy) -> int:
    """The lease a claim takes: the body timeout plus the grace (DATABASE.md:944)."""
    return policy.timeout_s + LEASE_GRACE_S


def backoff_s(attempt: int, rand: float) -> float:
    """The wait before retry `attempt + 1`: `min(60, 2**(attempt-1))`, scaled into [50%, 100%]
    by `rand` in [0, 1] (the jitter)."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if not 0.0 <= rand <= 1.0:
        raise ValueError("rand must be in [0, 1]")
    base = min(BACKOFF_CAP_S, 1 << min(attempt - 1, 16))
    return base * (0.5 + rand / 2)
