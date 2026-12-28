"""Periodic tasks (S13 PLAN D4, D12; DATABASE.md:952, :1028), registered on the queue app by the
worker. procrastinate's periodic deferrer runs in every worker, and `procrastinate_periodic_defers`
plus a `queueing_lock` per task make each schedule slot fire once across all workers. A periodic
queue entry carries only `{"timestamp"}`, never tenant data.

- `reaper` (every minute): `reap_once()`. It lists expired `running` rows through
  `platform_scope()` (the read-only cross-tenant session; repo rule R5 allows this module), then
  handles each job in its own tenant's `unit_of_work`: a stopped tenant's job is cancelled, one
  with attempts left is re-queued and re-deferred, an exhausted one is `dead_letter` +
  `JOB_TIMEOUT`; the dead queue entry is retired and the kind's terminal hook runs for the two
  terminal moves. A job whose reap raises rolls back alone, is logged `job.reap_failed` and
  skipped, and the pass goes on. Then stale worker rows are pruned (spike REPORT §4 gotcha 5).
  Then the queue is reconciled with `job_runs` (audit JOBS-2, JOBS-4):
  - a `doing` entry whose job ended over `ENTRY_GRACE_S` ago (or whose row is gone) lost its
    `finish_job`; it is retired, so it never holds a kind's lock (`image_compliance`) forever;
  - a `queued` row whose entry is `doing` with no worker, or for longer than the kind's lease
    (a lost `retry_job`), gets a new entry (`redeferred`);
  - a `queued` row whose entry is final or gone (the queue gave up after `INFRA_RETRY_CAP`
    infrastructure errors) is ended: `dead_letter` + `INTERNAL_ERROR`, or `cancelled` for a
    stopped tenant, and the kind's terminal hook runs.
  Last (B19), every tenant holding a waiting generation (past its live cap, no queue entry yet)
  gets its free slots filled, oldest first, under its generate lock in its own unit of work
  (`generation_backlog.promote_tenant`), so a promotion lost to a crash waits at most one pass.
  Then (Week 1 item 5) every batch with a bulk draft row whose retry time has come gets a new
  driver run (`bulk_draft.resume.resume_due`), or its retries are parked when it cannot run.
  One tenant's failure is logged and the pass goes on.
- `prune_rate_limits` (every 5 min): counters whose window started over 5 minutes ago.
- `prune_idempotency_keys` (hourly): expired HTTP keys, tenant by tenant.
- `expire_trials` (hourly): `expire_trials()` (trials past their end → `suspended`).
- `retention_daily` (03:00): per tenant, in batches of 1,000, children first: `import_rows`,
  `imports`, then `job_runs` chains, then `refresh_tokens` 7 days past expiry, `invitations` 30
  days after they closed and inactive `brand_chunks` 30 days after deactivation
  (`app.repositories.retention`, audit DB-3); then the queue's own
  finished entries (succeeded after 7 days, every other final state after 90); then the image
  orphan sweep (S17b, below). A sweep failure is logged and never undoes the steps before it.
- `sweep_image_orphans` (inside `retention_daily`, S17b PLAN D9, CP11): per tenant, every object
  under `<tenant_id>/` older than 24 h whose key parses as that tenant's image key and has no
  `images` row (deleted rows count: replaced versions are kept) is deleted, one `list_objects_v2`
  page, one `registered_keys` query and one `delete_many` at a time, until the keys run out or the
  run budget is spent. Each run starts every tenant at a date-derived key and wraps, and visits
  tenants in a date-rotated order, so a run cut short reaches other ranges on later days. Logs
  carry counts and ids only.
- `refresh_marketplace_tokens` (every 5 min, S15): the `active` accounts whose token expires
  within 15 minutes, in `trial`/`active` tenants, oldest expiry first, at most 500 a pass, each
  through `refresh_account` (its own lock and short transactions), one after another. One
  account's failure is logged and the pass goes on.
- `prune_oauth_states` (hourly, S15): expired OAuth state and pending rows, tenant by tenant.
- `retention_daily` also deletes the trusted browsers past their fixed expiry
  (`app_prune_trusted_devices`, ADR-0023).
- `purge_disconnected_accounts` (daily, in the maintenance job only, Amazon DPP 1.7): every
  account revoked or disconnected for 20 days goes through `purge_marketplace_account` (migration
  0011b) as `migrator`, one account per transaction; its submission objects are deleted before
  that transaction commits (a retry is safe: a missing key counts as deleted). One account's failure is logged and the pass goes on. Not a worker
  slot: the worker has no migrator URL, and `app.workers.maintenance` runs it with the other
  daily steps.
- `prune_listing_health` (daily, in the maintenance job only, readiness Q7): the tenants with a
  listing-health row past its retention window, each through `health_retention.prune_tenant` as
  `migrator` (keyword sets, then scans with their results and issues, then snapshots; batches of
  1,000 in short transactions). Not a worker slot, for the same reason. Off unless
  `LISTING_HEALTH_PRUNE_ENABLED` is true: off, it logs `periodic.listing_health_prune_skipped`
  and reads or deletes nothing.
- `schedule_status_sync` (every minute, S21 T22; DATABASE.md:770): the due listings through
  `platform_scope()` (ids only), then per listing in its tenant's `unit_of_work`: re-check under
  `FOR UPDATE SKIP LOCKED`, enqueue a `listing_status_sync` job (no user) and set `next_sync_at`
  NULL in the same transaction, so a slow job is never enqueued twice and two workers never
  enqueue one slot twice. A listing that already has a live sync job is skipped. Then
  `fill_watch_slots` (V2 week 2, T40): at most `WATCH_BATCH` watched listings (live once, now
  edited, refused or blocked; `services.status_sync.watched`) with no next read, of the brands the
  listing snapshots are on for, get one at a moment in the next 24 hours; a failure there is
  logged and never stops the scheduler.
- `schedule_error_diagnosis` (every 10 min, SI13 T13; off unless
  `MARKETPLACE_ERROR_DIAGNOSIS_ENABLED`): up to 5 unmapped `unknown` marketplace codes with no
  proposal (or a retryable failed one) through `platform_scope()` (codes and ids only), each with
  its newest sample issue; per code the sample tenant's admission (`budget.admission`, a refusal
  skips the code and writes nothing), then in that tenant's unit of work `claim` and one
  `brand_embed` job (`entity_type 'error_proposal'`, one attempt, key
  `diagnose:<id>:<tries>:<pass time>`; a key that names an old job rolls the claim back).
  One code's failure is logged and the pass goes on.
- `schedule_photo_matches` (every 5 min, F4; off unless `PHOTO_MATCH_ENABLED`): tenant by tenant,
  `app.services.photo_match.queue_never_matched` queues the photo match of each recent product
  photo that passed its checks and was never matched (uploaded while the switch was off). One
  tenant's failure is logged and the pass goes on.
- `schedule_photo_links` (every 2 min, G2; off unless `SHEET_PHOTOS_ENABLED`): tenant by tenant,
  first puts back to `queued` any `fetching` link whose claiming job is finished (a lost
  terminal hook), then queues one sheet photo download job for each product with a `queued` link
  and no queued download (a job that ran out of time or upload room, or a crash). One tenant's
  failure is logged and the pass goes on.
- `signup_admin_digest` (every 5 min, ADR-0019 amendment of 16 Dec 2026; off unless
  `EMAIL_ENABLED`, `RESEND_API_KEY` and `EMAIL_ADMIN_NOTIFY_TO`): one mail to the platform admin
  naming the brands whose sign-up request was created in the slot's window `[slot - 6 min,
  slot - 1 min)` and still waits. Windows meet end to end, so a request is mailed at most once
  and nothing is stored; the public sign-up form itself never sends a mail.
- `refresh_ai_credit` (every 5 min, SI10 D3): only under `LLM_GATEWAY=openrouter` with a key, one
  `GET /key` (`app.adapters.openrouter.key`). A 200, in one transaction, first runs the CP-D3
  auto-clear against the stored previous check (`app_ai_credit_auto_clear`), then records the
  numbers; then `llm_credit` (50/80/95 % of the key's limit used, once a day each) and an
  error-level `llm_provider_refused` below the USD 0.50 floor (once a day). A 401/403 pauses AI
  `key_invalid` (`budget.pause_ai`, one alert an hour); anything else leaves the row stale.
"""

from __future__ import annotations

import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

import httpx
import procrastinate
from mkos_schemas.codes import ErrorCode

from app.adapters.openrouter.key import KeyRefused, KeyUnavailable, fetch_key
from app.adapters.storage import get_storage, images_bucket, submissions_bucket
from app.core.alerts import (
    DEAD_LETTER_CAP,
    DEAD_LETTER_CAP_WINDOW,
    AlertKind,
    day_window,
    floor_window,
)
from app.core.config import Settings, get_settings
from app.core.flags import enabled_marketplaces, v2_feature_on, v2_pilot_tenants
from app.core.logging import get_logger
from app.core.model_prices import is_usable_openai_key
from app.core.request_context import new_request_id, request_context
from app.db.session import platform_scope, unit_of_work
from app.repositories import account_purge, health_retention, rate_limits, retention
from app.repositories.ai_credit import AiCreditRepository
from app.repositories.idempotency import IdempotencyKeyRepository
from app.repositories.identity import new_pending_signups, pending_signup_count
from app.repositories.images import ImageRepository
from app.repositories.jobs import (
    LOST,
    ORPHANED,
    JobRunRepository,
    doing_job_entries,
    expired_running,
    finished_jobs,
    retire_doing,
    tenants_with_queued,
    tenants_with_waiting_generations,
)
from app.repositories.login_flows import LoginFlowRepository
from app.repositories.marketplace_accounts import due_accounts
from app.repositories.oauth_states import OAuthStateRepository, tenants_with_expired
from app.repositories.transactions import identity_session
from app.repositories.trusted_devices import TrustedDeviceRepository
from app.services.ai_credit import CREDIT_ALERT_PCTS, CREDIT_FLOOR_USD
from app.services.generation_backlog import promote_tenant
from app.services.image_keys import parse_image_key
from app.services.job_hooks import run_terminal_hook
from app.services.monitoring.events import MONITOR_PUBLISH_GRACE_S
from app.workers import rollup
from app.workers.alerting import alert
from app.workers.budget import pause_ai
from app.workers.errors import system_report
from app.workers.policy import LEASE_GRACE_S
from app.workers.settings import PERIODIC_QUEUE, STALLED_WORKER_S
from app.workers.token_refresh import REFRESH_MARGIN, refresh_account
from app.workers.wrapper import alert_dead_letter, last_line

log = get_logger(__name__)
REAPER_ID: Final = "reaper"
RATE_LIMIT_KEEP: Final = timedelta(minutes=5)
# How long after a job's terminal write its queue entry may still be `doing` before the reaper
# calls the `finish_job` lost (the worker writes it right after the wrapper returns).
ENTRY_GRACE_S: Final = LEASE_GRACE_S


@dataclass
class ReapResult:
    requeued: list[UUID] = field(default_factory=list)
    dead_lettered: list[UUID] = field(default_factory=list)
    cancelled: list[UUID] = field(default_factory=list)
    skipped: list[UUID] = field(default_factory=list)
    pruned_workers: list[int] = field(default_factory=list)
    redeferred: list[UUID] = field(default_factory=list)
    retired_entries: list[int] = field(default_factory=list)
    promoted: list[UUID] = field(default_factory=list)
    bulk_retries: dict[str, int] = field(default_factory=dict)


def _timeout_report(job: Any, request_id: str) -> dict[str, Any]:
    report = system_report(
        ErrorCode.JOB_TIMEOUT,
        "the job's lease expired with no attempts left (its worker stopped)",
        attempt=job.attempt,
        max_attempts=job.max_attempts,
        request_id=job.request_id or request_id,
    )
    return report.model_dump(mode="json")


async def reap_once(job_manager: Any | None = None) -> ReapResult:
    """One reaper pass. `job_manager` (the open queue app's) prunes stale worker rows."""
    result = ReapResult()
    with request_context(new_request_id()) as ctx:
        async with platform_scope() as session:
            expired = await expired_running(session)
        for job_id, tenant_id in expired:
            try:
                async with unit_of_work(tenant_id) as session:
                    reaped = await JobRunRepository(session, tenant_id).reap(
                        job_id, lambda job: _timeout_report(job, ctx.request_id)
                    )
                    if reaped.action in ("dead_letter", "cancelled") and reaped.job is not None:
                        await run_terminal_hook(session, reaped.job, None)
            except Exception as exc:
                # this job's transaction rolled back alone; it stays expired and is retried next
                # pass, and one bad row never blocks another tenant's recovery (S13 fix F1)
                log.exception(
                    "job.reap_failed",
                    job_run_id=str(job_id),
                    tenant_id=str(tenant_id),
                    error_class=type(exc).__name__,
                )
                result.skipped.append(job_id)
                continue
            if reaped.action == "dead_letter" and reaped.job is not None:
                # S23 T23: after the commit; JOB_TIMEOUT, deduped against the wrapper by job id
                await alert_dead_letter(tenant_id, job_id, reaped.job.kind, reaped.job.error_code)
            bucket = {
                "requeued": result.requeued,
                "dead_letter": result.dead_lettered,
                "cancelled": result.cancelled,
            }.get(reaped.action, result.skipped)
            bucket.append(job_id)
            facts = {} if reaped.job is None else last_line(reaped.job)
            log.info("job.reaped", job_run_id=str(job_id), action=reaped.action, **facts)
        if job_manager is not None:
            result.pruned_workers = list(await job_manager.prune_stalled_workers(STALLED_WORKER_S))
        await _retire_finished_entries(result)
        await _reconcile_queued(result, ctx.request_id)
        await _promote_waiting(result)
        await _resume_bulk_retries(result)
    return result


def _lost_report(job: Any, request_id: str) -> dict[str, Any]:
    report = system_report(
        ErrorCode.INTERNAL_ERROR,
        "the queue gave up on the job after repeated infrastructure errors",
        attempt=job.attempt,
        max_attempts=job.max_attempts,
        request_id=job.request_id or request_id,
    )
    return report.model_dump(mode="json")


async def _retire_finished_entries(result: ReapResult) -> None:
    """Audit JOBS-4: a queue entry left `doing` after its job ended (its `finish_job` was lost to
    a DB blip or a kill) is retired, so it never holds the kind's lock or a slot forever."""
    try:
        entries = await doing_job_entries()
        by_job: dict[UUID, tuple[int, float | None]] = {}
        for queue_job_id, job_run_id, fetched_s in entries:
            try:
                by_job[UUID(str(job_run_id))] = (queue_job_id, fetched_s)
            except ValueError:
                continue
        if not by_job:
            return
        async with platform_scope() as session:
            ended = await finished_jobs(session, list(by_job), grace_s=ENTRY_GRACE_S)
        stale = [
            by_job[job_id][0]
            for job_id in ended
            # a row that is gone gives no finish time: the entry's own age stands in for it
            if (by_job[job_id][1] or 0.0) > ENTRY_GRACE_S
        ]
        for queue_job_id in await retire_doing(stale):
            result.retired_entries.append(queue_job_id)
            log.info("job.entry_retired", queue_job_id=queue_job_id)
    except Exception as exc:
        log.exception("job.entry_retire_failed", error_class=type(exc).__name__)


async def _reconcile_queued(result: ReapResult, request_id: str) -> None:
    """KNOWN-ISSUES §E (S13a), audit JOBS-2/JOBS-4: a `queued` row whose queue entry drifted is
    re-deferred (orphaned) or ended (lost), one unit of work per tenant (a failure skips only
    that tenant)."""
    async with platform_scope() as session:
        tenants = await tenants_with_queued(session)
    for tenant_id in tenants:
        ended: list[tuple[UUID, Any]] = []
        try:
            async with unit_of_work(tenant_id) as session:
                repo = JobRunRepository(session, tenant_id)
                drifted = await repo.drifted_queued()
                for job_id in drifted[ORPHANED]:
                    if await repo.redefer_orphan(job_id) is not None:
                        result.redeferred.append(job_id)
                        log.info("job.redeferred", job_run_id=str(job_id))
                for job_id in drifted[LOST]:
                    reaped = await repo.end_lost(job_id, lambda job: _lost_report(job, request_id))
                    if reaped.job is None:
                        continue
                    await run_terminal_hook(session, reaped.job, None)
                    ended.append((job_id, reaped))
        except Exception as exc:
            log.exception(
                "job.redefer_failed", tenant_id=str(tenant_id), error_class=type(exc).__name__
            )
            continue
        for job_id, reaped in ended:
            if reaped.action == "dead_letter":
                result.dead_lettered.append(job_id)
                await alert_dead_letter(tenant_id, job_id, reaped.job.kind, reaped.job.error_code)
            else:
                result.cancelled.append(job_id)
            facts = last_line(reaped.job)
            log.info("job.queue_lost", job_run_id=str(job_id), action=reaped.action, **facts)


async def _promote_waiting(result: ReapResult) -> None:
    """B19: each tenant's waiting generations take its free slots (module docstring)."""
    try:
        async with platform_scope() as session:
            tenants = await tenants_with_waiting_generations(session)
    except Exception as exc:
        log.exception("job.promote_sweep_failed", error_class=type(exc).__name__)
        return
    for tenant_id in tenants:
        result.promoted.extend(await promote_tenant(tenant_id))


async def _resume_bulk_retries(result: ReapResult, now: datetime | None = None) -> None:
    """Week 1 item 5: each batch with a bulk draft row whose retry time has come gets a new
    driver run (`bulk_draft.resume.resume_due`: one live run per tenant; a batch it cannot run is
    parked). A read failure is logged; the next pass tries again."""
    from app.repositories.batch_items import due_batches
    from app.services.bulk_draft.resume import resume_due

    try:
        async with platform_scope() as session:
            due = await due_batches(session, now or datetime.now(UTC))
    except Exception as exc:
        log.exception("bulk_draft.retry_sweep_read_failed", error_class=type(exc).__name__)
        return
    for tenant_id, batch_id in due:
        outcome = await resume_due(tenant_id, batch_id)
        result.bulk_retries[outcome] = result.bulk_retries.get(outcome, 0) + 1


async def prune_rate_limits(now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    # S23 C3: alert dedupe/cap rows stay 25 h (a day-long dedupe window holds all day)
    pruned = await rate_limits.prune(
        current - RATE_LIMIT_KEEP, alert_before=current - rate_limits.ALERT_KEEP
    )
    log.info("periodic.rate_limits_pruned", rows=pruned)
    return pruned


async def prune_idempotency_keys() -> int:
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    total = 0
    for tenant_id in tenants:
        async with unit_of_work(tenant_id) as session:
            total += await IdempotencyKeyRepository(session, tenant_id).prune_expired()
    log.info("periodic.idempotency_keys_pruned", rows=total)
    return total


async def run_expire_trials() -> int:
    expired = await retention.expire_trials()
    log.info("periodic.trials_expired", tenants=expired)
    return expired


REFRESH_BATCH: Final = 500


async def refresh_marketplace_tokens() -> dict[str, int]:
    """One refresh pass over the due accounts; the count per outcome."""
    async with platform_scope() as session:
        due = await due_accounts(
            session,
            margin=REFRESH_MARGIN,
            limit=REFRESH_BATCH,
            marketplaces=enabled_marketplaces(get_settings()),
        )
    counts: dict[str, int] = {}
    for tenant_id, account_id in due:
        try:
            outcome: str = await refresh_account(tenant_id, account_id)
        except Exception as exc:
            # this account's transactions rolled back alone; it is retried next pass, and one bad
            # row never blocks another tenant's refresh (the reaper's rule, S13 fix F1)
            log.exception(
                "marketplace.token_refresh_errored",
                tenant_id=str(tenant_id),
                account_id=str(account_id),
                error_class=type(exc).__name__,
            )
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
    log.info("periodic.marketplace_tokens_refreshed", accounts=len(due), **counts)
    return counts


async def prune_oauth_states() -> int:
    async with platform_scope() as session:
        tenants = await tenants_with_expired(session)
    total = 0
    for tenant_id in tenants:
        async with unit_of_work(tenant_id) as session:
            total += await OAuthStateRepository(session, tenant_id).prune_expired()
    log.info("periodic.oauth_states_pruned", rows=total)
    return total


# ADR-0020: a sign-up backlog worth a look (an admin approves each one)
PENDING_SIGNUPS_WARN: Final = 200


async def prune_login_flows() -> int:
    """ADR-0020: delete the expired Google sign-in flows (a row is deleted on use, so only the
    abandoned ones are left), then warn (log and Sentry) when more than 200 sign-up requests
    wait for a platform admin. Counts only."""
    import sentry_sdk

    async with identity_session() as session:
        total = await LoginFlowRepository(session).prune()
    async with platform_scope() as session:
        pending = await pending_signup_count(session)
    log.info("periodic.login_flows_pruned", rows=total)
    if pending > PENDING_SIGNUPS_WARN:
        log.warning("signup.pending_backlog", count=pending)
        sentry_sdk.capture_message("signup.pending_backlog", level="warning")
    return total


# ADR-0019 amendment (16 Dec 2026): the platform admin's new sign-up mail. Each 5-minute slot
# mails the requests created in [slot - 6 min, slot - 1 min): the windows meet end to end, so a
# request falls in exactly one slot and is mailed at most once, with no "notified" state. The
# minute of lag covers a sign-up's transaction (argon2 and up to a 5 s lock wait), whose
# `created_at` is its start time. Best effort: a worker that starts again catches up only the
# latest missed slot, and only within 10 minutes (procrastinate's periodic deferrer), so a slot
# no worker ran mails nothing; the admin queue still lists the request.
SIGNUP_DIGEST_EVERY: Final = timedelta(minutes=5)
SIGNUP_DIGEST_LAG: Final = timedelta(minutes=1)


async def signup_admin_digest(
    timestamp: int, *, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    """One mail to `EMAIL_ADMIN_NOTIFY_TO` naming the brands that signed up in this slot's
    window and still wait (module docstring); the count named. Off (no read, no mail) unless
    `EMAIL_ENABLED`, a key and a recipient. Brand names only: never an email, phone or password
    detail. A failed send is logged by the sender, raises the `email_failed` alert, and the slot
    is not retried."""
    from app.core.email import sender_from_settings
    from app.services import signup_mail

    settings = get_settings()
    recipients = signup_mail.admin_recipients(settings.email_admin_notify_to)
    sender = sender_from_settings(transport=transport)
    if not recipients or not sender.enabled:
        return 0
    until = datetime.fromtimestamp(timestamp, UTC) - SIGNUP_DIGEST_LAG
    async with platform_scope() as session:
        brands = await new_pending_signups(
            session,
            since=until - SIGNUP_DIGEST_EVERY,
            until=until,
            limit=signup_mail.DIGEST_MAX_BRANDS + 1,
        )
    if not brands:
        return 0
    message = signup_mail.admin_digest(
        brands,
        more=len(brands) > signup_mail.DIGEST_MAX_BRANDS,
        slot=timestamp,
        to=recipients,
        base_url=settings.dashboard_base_url.rstrip("/"),
    )
    failure = await sender.deliver(message)
    log.info("periodic.signup_admin_digest", count=len(brands), sent=failure is None)
    if failure is not None:
        await signup_mail.alert_unsent(message.kind, failure)
    return len(brands)


async def _signup_digest(timestamp: int) -> None:
    with request_context(new_request_id()):
        await signup_admin_digest(timestamp)


SYNC_BATCH: Final = 500


async def schedule_status_sync() -> int:
    """One scheduler pass (module docstring); the count of sync jobs enqueued."""
    from mkos_schemas.enums import JobKind

    from app.core.errors import ConflictError
    from app.repositories.jobs import EnqueueSpec
    from app.repositories.listings import ListingRepository, due_for_sync
    from app.workers.payloads import StatusSyncPayload, dump

    async with platform_scope() as session:
        due = await due_for_sync(
            session, limit=SYNC_BATCH, marketplaces=enabled_marketplaces(get_settings())
        )
    enqueued = 0
    for tenant_id, listing_id in due:
        try:
            async with unit_of_work(tenant_id) as session:
                listings = ListingRepository(session, tenant_id)
                listing = await listings.lock_due_for_sync(listing_id)
                if listing is None:
                    continue
                await JobRunRepository(session, tenant_id).enqueue(
                    EnqueueSpec(
                        kind=JobKind.LISTING_STATUS_SYNC,
                        entity_type="listing",
                        entity_id=listing_id,
                        listing_id=listing_id,
                        created_by=None,
                        payload=dump(StatusSyncPayload(listing_id=listing_id, reason="scheduled")),
                    )
                )
                await listings.set_columns(listing_id, next_sync_at=None)
                enqueued += 1
        except ConflictError:  # a live sync job of the listing already exists
            log.info("sync.schedule_skipped_live_job", listing_id=str(listing_id))
        except Exception as exc:  # one listing's failure never blocks another tenant's sync
            log.exception(
                "sync.schedule_failed", listing_id=str(listing_id), error_class=type(exc).__name__
            )
    log.info("periodic.status_sync_scheduled", due=len(due), enqueued=enqueued)
    try:
        await fill_watch_slots()
    except Exception as exc:  # the due reads above are queued; the next minute tries again
        log.exception("sync.watch_sweep_failed", error_class=type(exc).__name__)
    return enqueued


WATCH_BATCH: Final = 50


async def fill_watch_slots() -> int:
    """Give a watched listing with no next read one (module docstring); the count given. Nothing
    is read from a marketplace and no job is queued here."""
    from app.repositories.listings import DbNow, ListingRepository, watched_without_slot
    from app.services.monitoring.gate import ANY_TENANT
    from app.services.status_sync import any_time_today

    settings = get_settings()
    tenants: frozenset[Any] | None = None
    if not v2_feature_on("LISTING_HEALTH_ENABLED", ANY_TENANT, settings):
        tenants = frozenset(
            t
            for t in v2_pilot_tenants(settings)
            if v2_feature_on("LISTING_HEALTH_ENABLED", t, settings)
        )
        if not tenants:
            return 0
    async with platform_scope() as session:
        found = await watched_without_slot(
            session,
            limit=WATCH_BATCH,
            marketplaces=enabled_marketplaces(settings),
            tenants=tenants,
        )
    given = 0
    for tenant_id, listing_id in found:
        try:
            async with unit_of_work(tenant_id) as session:
                listings = ListingRepository(session, tenant_id)
                if await listings.lock_watched_without_slot(listing_id) is None:
                    continue
                await listings.set_columns(listing_id, next_sync_at=DbNow(any_time_today()))
                given += 1
        except Exception as exc:  # one listing's failure never stops the others
            log.exception(
                "sync.watch_slot_failed", listing_id=str(listing_id), error_class=type(exc).__name__
            )
    if found:
        log.info("periodic.watch_slots_filled", found=len(found), given=given)
    return given


DIAGNOSIS_BATCH: Final = 5


class _NotEnqueuedError(Exception):
    """The pass's job key already named a job: the claim is rolled back, nothing is counted."""


async def schedule_error_diagnosis(now: datetime | None = None) -> int:
    """One diagnosis scheduler pass (module docstring); the count of jobs enqueued."""
    import hashlib

    from mkos_schemas.enums import JobKind

    from app.repositories.error_catalog import newest_sample, unmapped_codes
    from app.repositories.error_proposals import ErrorProposalRepository
    from app.repositories.jobs import EnqueueSpec
    from app.workers import budget
    from app.workers.error_diagnosis import DIAGNOSIS_RESERVATION_USD
    from app.workers.payloads import DiagnosisPayload

    if not get_settings().marketplace_error_diagnosis_enabled:
        return 0
    at = now or datetime.now(UTC)
    async with platform_scope() as session:
        codes = await unmapped_codes(session, limit=DIAGNOSIS_BATCH)
        samples = {c: await newest_sample(session, *c) for c in codes}
    enqueued = 0
    for (marketplace, code), sample in samples.items():
        if sample is None:
            continue
        issue_id, tenant_id = sample
        try:
            refusal = await budget.admission(tenant_id, at, amount=DIAGNOSIS_RESERVATION_USD)
            if refusal is not None:
                log.info("diagnosis.admission_refused", code=code, scope=str(refusal))
                continue
            async with unit_of_work(tenant_id) as session:
                proposals = ErrorProposalRepository(session)
                proposal_id = await proposals.claim(marketplace, code, issue_id)
                if proposal_id is None:
                    continue
                row = await proposals.get(proposal_id)
                tries = 0 if row is None else int(row.tries)
                # one key per pass: a budget refusal keeps `tries`, so `<id>:<tries>` alone would
                # hand back the finished job of the last pass. `claim` already stops two passes.
                key = hashlib.sha256(
                    f"diagnose:{proposal_id}:{tries}:{at.isoformat()}".encode()
                ).hexdigest()
                payload = DiagnosisPayload(proposal_id=proposal_id, sample_issue_id=issue_id)
                job = await JobRunRepository(session, tenant_id).enqueue(
                    EnqueueSpec(
                        kind=JobKind.BRAND_EMBED,
                        entity_type="error_proposal",
                        entity_id=proposal_id,
                        created_by=None,
                        payload=payload.model_dump(mode="json"),
                        max_attempts=1,
                        job_key=key,
                    )
                )
                if not job.created:  # roll the claim back: a pending row with no job is stuck
                    raise _NotEnqueuedError(str(job.job.id))
                await proposals.set_job(proposal_id, job.job.id)
                enqueued += 1
        except _NotEnqueuedError as same:
            log.warning("diagnosis.schedule_job_exists", code=code, job_run_id=str(same))
        except Exception as exc:  # one code's failure never blocks the others
            log.exception("diagnosis.schedule_failed", code=code, error_class=type(exc).__name__)
    log.info("periodic.error_diagnosis_scheduled", codes=len(codes), enqueued=enqueued)
    return enqueued


async def schedule_photo_matches(now: datetime | None = None) -> int:
    """One never-checked photo match pass (module docstring); the count of checks queued."""
    from app.repositories.uow import tenant_uow
    from app.services.photo_match import queue_never_matched

    if not get_settings().photo_match_enabled:
        return 0
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    queued = 0
    for tenant_id in tenants:
        try:
            async with tenant_uow(tenant_id) as uow:
                queued += await queue_never_matched(uow, now=now)
        except Exception as exc:  # one tenant's failure never blocks another's checks
            log.exception(
                "photo_match.schedule_failed",
                tenant_id=str(tenant_id),
                error_class=type(exc).__name__,
            )
    log.info("periodic.photo_matches_scheduled", queued=queued)
    return queued


async def schedule_photo_links() -> int:
    """One sheet photo sweep (module docstring); the count of download jobs queued."""
    from app.repositories.uow import tenant_uow
    from app.services.photo_links import enqueue_fetch

    if not get_settings().sheet_photos_enabled:
        return 0
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    queued = 0
    for tenant_id in tenants:
        try:
            async with tenant_uow(tenant_id) as uow:
                stranded = await uow.photo_links.release_finished()
                if stranded:
                    log.info("photo_links.stranded_released", links=len(stranded))
                for product_id in await uow.photo_links.products_with_queued():
                    latest = await uow.job_runs.latest_for_entity("photo_links", product_id)
                    if latest is not None and latest.status in ("queued", "running"):
                        continue
                    await enqueue_fetch(uow, product_id, created_by=None)
                    queued += 1
        except Exception as exc:  # one tenant's failure never blocks another's photos
            log.exception(
                "photo_links.schedule_failed",
                tenant_id=str(tenant_id),
                error_class=type(exc).__name__,
            )
    log.info("periodic.photo_links_scheduled", queued=queued)
    return queued


QUEUE_SUCCEEDED_HOURS: Final = 7 * 24
QUEUE_OTHER_HOURS: Final = 90 * 24


ORPHAN_AGE: Final = timedelta(hours=24)
SWEEP_RUN_BUDGET_S: Final = 300


@dataclass
class _Sweep:
    deadline: float
    deleted: int = 0
    pages: int = 0
    stopped: bool = False


def _sweep_start(tenant_id: UUID, run_date: Any) -> str:
    """The date-derived key a tenant's listing starts after (CP11): no stored resume state."""
    pick = random.Random(run_date.toordinal()).getrandbits(128)  # noqa: S311 - not a secret
    return f"{tenant_id}/{UUID(int=pick)}"


async def _sweep_range(
    sweep: _Sweep,
    tenant_id: UUID,
    cutoff: datetime,
    *,
    start_after: str | None,
    stop_after: str | None,
) -> None:
    storage = get_storage()
    prefix = f"{tenant_id}/"
    async for page in storage.iter_older_than(
        images_bucket(), prefix, cutoff, start_after=start_after
    ):
        sweep.pages += 1
        keys = []
        past_stop = False
        for info in page:
            if stop_after is not None and info.key > stop_after:
                past_stop = True
                break
            parsed = parse_image_key(info.key)
            if parsed is not None and parsed.tenant_id == tenant_id:
                keys.append(info.key)
        if keys:
            async with unit_of_work(tenant_id) as session:
                registered = await ImageRepository(session, tenant_id).registered_keys(keys)
            orphans = [k for k in keys if k not in registered]
            if orphans:
                await storage.delete_many(images_bucket(), orphans)
                sweep.deleted += len(orphans)
        if past_stop:
            return
        if time.monotonic() >= sweep.deadline:
            sweep.stopped = True
            last = parse_image_key(page[-1].key) if page else None
            log.info(
                "periodic.image_orphans_more_pending",
                tenant_id=str(tenant_id),
                product_id=None if last is None else str(last.product_id),
                image_id=None if last is None else str(last.image_id),
            )
            return


async def sweep_image_orphans(now: datetime | None = None) -> int:
    """The orphan sweep over every tenant's image prefix; returns the objects deleted."""
    now = now or datetime.now(UTC)
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    if tenants:
        shift = now.date().toordinal() % len(tenants)
        tenants = tenants[shift:] + tenants[:shift]
    sweep = _Sweep(deadline=time.monotonic() + SWEEP_RUN_BUDGET_S)
    cutoff = now - ORPHAN_AGE
    for tenant_id in tenants:
        start = _sweep_start(tenant_id, now.date())
        await _sweep_range(sweep, tenant_id, cutoff, start_after=start, stop_after=None)
        if not sweep.stopped:
            await _sweep_range(sweep, tenant_id, cutoff, start_after=None, stop_after=start)
        if sweep.stopped:
            break
    log.info("periodic.image_orphans", deleted=sweep.deleted, pages=sweep.pages, more=sweep.stopped)
    return sweep.deleted


DELETED_IMAGE_BATCH: Final = 500


async def sweep_deleted_image_objects() -> dict[str, int]:
    """SI1 decision 21: per tenant, at most `DELETED_IMAGE_BATCH` soft-deleted images that still
    have a public copy or derivatives: delete the objects, then clear the markers (the public
    name stays as a tombstone, CP16). A store failure leaves the row for the next run."""
    from app.adapters.storage import get_storage
    from app.repositories.uow import tenant_uow
    from app.services.image_objects import delete_image_objects

    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    cleared = failed = 0
    storage = None
    for tenant_id in tenants:
        async with tenant_uow(tenant_id) as uow:
            rows = await uow.images.deleted_with_objects(DELETED_IMAGE_BATCH)
        for row in rows:
            storage = storage or get_storage()
            if not await delete_image_objects(storage, tenant_id, row):
                failed += 1
                continue
            async with tenant_uow(tenant_id) as uow:
                await uow.images.clear_objects(row.id)
            cleared += 1
    log.info("periodic.deleted_image_objects", cleared=cleared, failed=failed)
    return {"cleared": cleared, "failed": failed}


CANDIDATE_DAYS: Final = 30
CANDIDATE_BATCH: Final = 500


async def sweep_image_candidates(*, now: datetime | None = None) -> dict[str, int]:
    """SI7 (AC16): per tenant, at most `CANDIDATE_BATCH` candidates older than `CANDIDATE_DAYS`
    that were never accepted (an accepted one stays as provenance): delete the object at its
    candidate key (whether or not the row names it, CODE-PLAN §12 LOW 8), then the row. A store
    failure leaves the row for the next run. Logs carry counts only."""
    from app.adapters.storage import StorageUnavailable
    from app.repositories.uow import tenant_uow
    from app.services.image_keys import candidate_key

    cut = (now or datetime.now(UTC)) - timedelta(days=CANDIDATE_DAYS)
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    deleted = failed = 0
    storage = None
    for tenant_id in tenants:
        async with tenant_uow(tenant_id) as uow:
            rows = await uow.image_candidates.expired(cut, CANDIDATE_BATCH)
        for row in rows:
            storage = storage or get_storage()
            keys = {candidate_key(tenant_id, row.product_id, row.id)}
            if row.storage_key:
                keys.add(row.storage_key)
            try:
                for key in sorted(keys):
                    await storage.delete(images_bucket(), key)
            except StorageUnavailable:
                failed += 1
                continue
            async with tenant_uow(tenant_id) as uow:
                if await uow.image_candidates.delete(row.id):
                    deleted += 1
    log.info("periodic.image_candidates", deleted=deleted, failed=failed)
    return {"deleted": deleted, "failed": failed}


async def retention_daily(job_manager: Any | None = None) -> dict[str, int]:
    """The daily retention pass; returns the rows deleted per table across tenants (and the
    image orphans deleted). V1 hardening #16: each tenant prunes in its own transaction under
    its own try, so one tenant's error (counted in `tenants_failed`, logged by class) never
    skips the tenants after it or the sweeps; the queue and trusted-browser prunes are isolated
    the same way. The next daily run retries whatever failed."""
    async with platform_scope() as session:
        tenants = await retention.tenant_ids(session)
    totals: dict[str, int] = dict.fromkeys(retention.PRUNED_TABLES, 0)
    totals["tenants_failed"] = 0
    for tenant_id in tenants:
        try:
            async with unit_of_work(tenant_id) as session:
                counts = await retention.prune_tenant(session, tenant_id)
        except Exception as exc:  # this tenant's prune rolled back alone
            log.exception(
                "periodic.retention_tenant_failed",
                tenant_id=str(tenant_id),
                error_class=type(exc).__name__,
            )
            totals["tenants_failed"] += 1
            continue
        for table, (rows, _batches) in counts.items():
            totals[table] += rows
    if job_manager is not None:
        try:
            await job_manager.delete_old_jobs(nb_hours=QUEUE_SUCCEEDED_HOURS)
            await job_manager.delete_old_jobs(
                nb_hours=QUEUE_OTHER_HOURS,
                include_failed=True,
                include_cancelled=True,
                include_aborted=True,
            )
        except Exception as exc:
            log.exception("periodic.queue_prune_failed", error_class=type(exc).__name__)
    # ADR-0023: trusted browsers past their fixed expiry (a sign-in already refuses them)
    try:
        async with identity_session() as session:
            totals["trusted_devices"] = await TrustedDeviceRepository(session).prune()
    except Exception as exc:
        log.exception("periodic.trusted_devices_failed", error_class=type(exc).__name__)
        totals["trusted_devices"] = 0
    try:
        totals["image_orphans"] = await sweep_image_orphans()
    except Exception as exc:
        # the object store is down or refused a delete: the row pruning above is committed and
        # stays; the sweep runs again tomorrow from another start key
        log.exception("periodic.image_orphans_failed", error_class=type(exc).__name__)
        totals["image_orphans"] = 0
    try:
        swept = await sweep_deleted_image_objects()
        totals["deleted_image_objects"] = swept["cleared"]
    except Exception as exc:  # the store is down: the rows keep their markers for tomorrow
        log.exception("periodic.deleted_image_objects_failed", error_class=type(exc).__name__)
        totals["deleted_image_objects"] = 0
    try:  # SI7: candidates past 30 days that were never accepted
        totals["image_candidates"] = (await sweep_image_candidates())["deleted"]
    except Exception as exc:
        log.exception("periodic.image_candidates_failed", error_class=type(exc).__name__)
        totals["image_candidates"] = 0
    log.info("periodic.retention", **totals)
    return totals


ACCOUNT_PURGE_BATCH: Final = 100


async def purge_disconnected_accounts() -> dict[str, int]:
    """Purge every account revoked or disconnected for 20 days (DPP 1.7); counts per outcome.
    Logs carry ids and counts only, never a seller id or an object key."""
    async with platform_scope() as session:
        due = await account_purge.due_accounts(session, limit=ACCOUNT_PURGE_BATCH)
    counts = {"purged": 0, "failed": 0, "objects": 0}
    if not due:
        log.info("periodic.accounts_purged", **counts)
        return counts
    storage = get_storage()
    bucket = submissions_bucket()

    async def delete_objects(keys: Sequence[str]) -> None:
        for key in keys:
            await storage.delete(bucket, key)

    async with account_purge.purger() as purger:
        for tenant_id, account_id in due:
            try:
                result = await purger.purge(tenant_id, account_id, delete_objects)
            except Exception as exc:
                # this account's rows rolled back alone; objects already deleted stay deleted,
                # and the retry counts their missing keys as deleted. The next daily run retries
                # it, and one bad account never blocks another
                log.exception(
                    "marketplace.account_purge_failed",
                    tenant_id=str(tenant_id),
                    account_id=str(account_id),
                    error_class=type(exc).__name__,
                )
                counts["failed"] += 1
                continue
            counts["purged"] += 1
            counts["objects"] += result.objects
            log.info(
                "marketplace.account_purged",
                tenant_id=str(tenant_id),
                account_id=str(account_id),
                rows=sum(result.row_counts.values()),
                objects=result.objects,
            )
    log.info("periodic.accounts_purged", **counts)
    return counts


async def prune_listing_health() -> dict[str, int]:
    """Readiness Q7: the listing-health retention prune (`app.repositories.health_retention`),
    in the maintenance job only (it needs the migrator URL). The tenants with a row past its
    window are read through `platform_scope()` (ids only); nothing due opens no migrator
    connection. Each tenant prunes on its own, so one tenant's failure (logged, counted in
    `tenants_failed`) never stops the others; the next daily run retries it. Logs carry counts
    and ids only. Off unless `LISTING_HEALTH_PRUNE_ENABLED` is true: off, it logs a skip and
    returns zero counts before any read, so nothing is opened or deleted."""
    totals: dict[str, int] = dict.fromkeys(health_retention.PRUNED_TABLES, 0)
    totals["tenants_failed"] = 0
    if not get_settings().listing_health_prune_enabled:
        log.info("periodic.listing_health_prune_skipped", reason="switch_off")
        return totals
    windows = health_retention.windows_from_settings(MONITOR_PUBLISH_GRACE_S)
    async with platform_scope() as session:
        due = await health_retention.due_tenants(session, windows)
    if due:
        async with health_retention.pruner() as begin:
            for tenant_id in due:
                try:
                    counts = await health_retention.prune_tenant(begin, tenant_id, windows)
                except Exception as exc:  # this tenant's open batch rolled back alone
                    log.exception(
                        "periodic.listing_health_prune_failed",
                        tenant_id=str(tenant_id),
                        error_class=type(exc).__name__,
                    )
                    totals["tenants_failed"] += 1
                    continue
                for table, rows in counts.items():
                    totals[table] += rows
    log.info("periodic.listing_health_prune", tenants=len(due), **totals)
    return totals


# ---- S23 T24: the alert checks (AC11; D7, C8, C9) ----

ERROR_RATE_MIN_TERMINAL: Final = 20
ERROR_RATE_THRESHOLD: Final = Decimal("0.25")
QUEUE_LATENCY_S: Final = 600
BUDGET_THRESHOLDS: Final = (80, 100)
SLOT_WINDOW: Final = timedelta(minutes=30)
SUMMARY_LOOKBACK: Final = timedelta(hours=25)
CAP_PREFIX: Final = "alert:job_dead_lettered:cap:"
# W4-M04 (Q33): an account monitoring is on for, with no real pass in this long, is a missed pass.
# The pass runs once a day (21:00 UTC), so this leaves 2 h for a slow or retried pass.
MONITOR_PASS_MISSED_AFTER: Final = timedelta(hours=26)
# The daily `schedule_monitor_pass` run: its cron is "0 21 * * *" (`PERIODIC` below; a test pins
# the two equal). A pass queued up to `MONITOR_RUN_GRACE` before that time counts as the run's.
MONITOR_PASS_HOUR_UTC: Final = 21
MONITOR_PASS_EVERY: Final = timedelta(days=1)
MONITOR_RUN_GRACE: Final = timedelta(minutes=10)


def latest_monitor_run(current: datetime) -> datetime:
    """W4-A1: the time of the most recent daily monitor run at or before `current` (21:00 UTC)."""
    at = current.astimezone(UTC)
    run = at.replace(hour=MONITOR_PASS_HOUR_UTC, minute=0, second=0, microsecond=0)
    return run if run <= at else run - MONITOR_PASS_EVERY


async def check_alerts(now: datetime | None = None) -> dict[str, int]:
    """Every 5 minutes (one slot across workers): the job error rate per kind (at least 20
    terminal jobs in 15 min and a failed share of 25 % or more), the LLM spend of today per tenant
    and in total (spend plus live reservations, as the kill switch counts) against 80 % and 100 %
    of its daily budget (a tenant's own `llm_daily_budget_usd`, else the default), the oldest
    queued job per queue (10 minutes or more), one summary per closed over-cap dead-letter
    window, (W4-M03) the scan spend against the scan caps (`_check_scan_budgets`) and (W4-M04)
    the accounts whose monitor pass is missed (`_check_monitor_passes`). Each
    condition is deduped by its window; one failing emit never stops the others.
    Returns the events sent per kind."""
    current = now or datetime.now(UTC)
    async with rollup.rollup_session() as session:
        outcomes = await rollup.job_outcomes(session, current)
        spend = await rollup.spend_today(session, current)
        queues = await rollup.oldest_queued(session, current)
    settings = get_settings()
    slot = floor_window(current, SLOT_WINDOW)
    today = day_window(current)
    sent: dict[str, int] = {}

    async def emit(kind: AlertKind, **kwargs: Any) -> None:
        try:
            if await alert(kind, now=current, **kwargs):
                sent[kind] = sent.get(kind, 0) + 1
        except Exception as exc:  # one condition's failure never stops the others
            log.error("alert.check_failed", kind=kind, error_class=type(exc).__name__)

    for row in outcomes:
        if row.terminal < ERROR_RATE_MIN_TERMINAL:
            continue
        share = Decimal(row.failed) / Decimal(row.terminal)
        if share >= ERROR_RATE_THRESHOLD:
            await emit(
                "job_error_rate",
                key=row.kind,
                window_start=slot,
                job_kind=row.kind,
                count=row.failed,
                total=row.terminal,
                rate=share.quantize(Decimal("0.0001")),
            )
    # what the kill switch enforces (app/workers/budget.py::reserve): spend plus live
    # reservations against the tenant's own cap (else the default) and the platform cap
    global_limit = Decimal(str(settings.llm_daily_budget_usd))
    budgets: list[tuple[str, UUID | None, Decimal, Decimal, Decimal]] = [
        ("tenant", tenant, b.spent, b.used, b.cap) for tenant, b in sorted(spend.budgets.items())
    ]
    budgets.append(("global", None, spend.global_usd, spend.global_used, global_limit))
    for scope, tenant, usd, used, limit in budgets:
        for pct in BUDGET_THRESHOLDS:
            if limit <= 0 or used < limit * pct / 100:
                continue
            ids: dict[str, Any] = {} if tenant is None else {"tenant_id": tenant}
            await emit(
                "llm_budget",
                key=f"{scope}:{tenant or 'all'}:{pct}",
                window_start=today,
                scope=scope,
                threshold_pct=pct,
                spend_usd=usd,
                limit_usd=limit,
                **ids,
            )
    for queue in queues:
        if queue.oldest_s is not None and queue.oldest_s >= QUEUE_LATENCY_S:
            await emit(
                "queue_latency",
                key=queue.queue,
                window_start=slot,
                queue=queue.queue,
                oldest_s=queue.oldest_s,
            )
    cap_window = DEAD_LETTER_CAP_WINDOW
    closed = floor_window(current, cap_window)
    for bucket, window, n in await rate_limits.over_cap(
        CAP_PREFIX, DEAD_LETTER_CAP, closed_before=closed, since=current - SUMMARY_LOOKBACK
    ):
        job_kind = bucket.removeprefix(CAP_PREFIX)
        await emit(
            "job_dead_lettered",
            key=f"summary:{job_kind}",
            window_start=window,
            summary=True,
            job_kind=job_kind,
            count=n - DEAD_LETTER_CAP,
            total=n,
        )
    await _check_scan_budgets(current, settings, today, emit)
    await _check_monitor_passes(current, settings, today, emit)
    log.info("periodic.alerts_checked", **sent)
    return sent


async def _check_scan_budgets(
    current: datetime,
    settings: Settings,
    today: datetime,
    emit: Callable[..., Awaitable[None]],
) -> None:
    """W4-M03: the scan spend of today per tenant and in total (spend plus live scan
    reservations, as the scan budget counts) against 80 % and 100 % (`BUDGET_THRESHOLDS`) of the
    tenant's scan cap (`HEALTH_SCAN_TENANT_DAILY_BUDGET_USD`, or its own lower cap override) and
    of `HEALTH_SCAN_DAILY_BUDGET_USD`, deduped per day. Its own read, so a failure here is logged and never stops
    the checks above or the heartbeat line."""
    try:
        async with rollup.rollup_session() as session:
            scans = await rollup.scan_spend_today(
                session, current, tenant_cap=settings.health_scan_tenant_daily_budget_usd
            )
    except Exception as exc:
        log.error("alert.check_failed", kind="scan_budget", error_class=type(exc).__name__)
        return
    rows: list[tuple[str, UUID | None, Decimal, Decimal, Decimal]] = [
        ("tenant", tenant, b.spent, b.used, b.cap) for tenant, b in sorted(scans.budgets.items())
    ]
    rows.append(
        (
            "global",
            None,
            scans.global_spent,
            scans.global_used,
            Decimal(str(settings.health_scan_daily_budget_usd)),
        )
    )
    for scope, tenant, usd, used, limit in rows:
        for pct in BUDGET_THRESHOLDS:
            if limit <= 0 or used < limit * pct / 100:
                continue
            ids: dict[str, Any] = {} if tenant is None else {"tenant_id": tenant}
            await emit(
                "scan_budget",
                key=f"{scope}:{tenant or 'all'}:{pct}",
                window_start=today,
                scope=scope,
                threshold_pct=pct,
                spend_usd=usd,
                limit_usd=limit,
                **ids,
            )


async def _check_monitor_passes(
    current: datetime,
    settings: Settings,
    today: datetime,
    emit: Callable[..., Awaitable[None]],
) -> None:
    """W4-M04: one `monitor_pass_missed` a day while any account monitoring is on for (the
    `schedule_monitor_pass` targets, `monitoring_on`) has had no real pass for
    `MONITOR_PASS_MISSED_AFTER`: counted from its last real pass, or from its first queued pass
    when none has succeeded yet. An account with no pass queued yet is waiting for its first
    daily run and is not counted. While the scheduler is alive (some pass was queued within the
    window), an account the latest 21:00 UTC run did not queue has not missed a pass yet (it was
    out of monitoring, for example switched off), and its newest pass gets the same 2 h slack
    (`MONITOR_PASS_MISSED_AFTER - MONITOR_PASS_EVERY`) as a daily pass, so an account coming back
    after a pause is not alerted before its first pass could finish. When no pass was queued
    anywhere within the window, every account is counted as before (a stopped scheduler). One
    event for all accounts (`count` missed of `total` watched, `oldest_s` the longest gap), so a
    stopped scheduler is one alert, not one per account. With monitoring off everywhere it reads
    nothing. Its own read, so a failure here is logged and never stops the other checks or the
    heartbeat line."""
    from app.repositories.listing_health import monitor_targets
    from app.services.monitoring.gate import monitoring_on, monitoring_possible

    if not monitoring_possible(settings):
        return
    try:
        async with rollup.rollup_session() as session:
            targets = await monitor_targets(session, enabled_marketplaces(settings))
            seen = await rollup.monitor_passes(session) if targets else {}
    except Exception as exc:
        log.error("alert.check_failed", kind="monitor_pass_missed", error_class=type(exc).__name__)
        return
    watched = [target for target in targets if monitoring_on(target[0], settings)]
    newest = max((passes.last_queued for passes in seen.values()), default=None)
    scheduler_alive = newest is not None and current - newest < MONITOR_PASS_MISSED_AFTER
    run_from = latest_monitor_run(current) - MONITOR_RUN_GRACE
    slack = MONITOR_PASS_MISSED_AFTER - MONITOR_PASS_EVERY
    gaps: list[timedelta] = []
    for target in watched:
        passes = seen.get(target)
        if passes is None:
            continue
        if scheduler_alive and (
            passes.last_queued < run_from or current - passes.last_queued < slack
        ):
            continue  # not queued by the latest run, or its newest pass is still within the slack
        gap = current - (passes.last_ok or passes.first_queued)
        if gap >= MONITOR_PASS_MISSED_AFTER:
            gaps.append(gap)
    if gaps:
        await emit(
            "monitor_pass_missed",
            key="all",
            window_start=today,
            count=len(gaps),
            total=len(watched),
            oldest_s=int(max(gaps).total_seconds()),
        )


async def _retention(context: procrastinate.JobContext, timestamp: int) -> None:
    with request_context(new_request_id()):
        await retention_daily(context.app.job_manager)


async def _reaper(context: procrastinate.JobContext, timestamp: int) -> None:
    await reap_once(context.app.job_manager)


async def refresh_ai_credit(
    now: datetime | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """The OpenRouter key check (module docstring). Returns what it did."""
    settings = get_settings()
    key = settings.openrouter_api_key
    if settings.llm_gateway != "openrouter" or key is None or not is_usable_openai_key(key):
        return "skipped"
    at = now or datetime.now(UTC)
    try:
        info = await fetch_key(key, transport=transport)
    except KeyRefused:
        await pause_ai("key_invalid", now=at)
        return "refused"
    except KeyUnavailable as exc:
        log.warning("ai_credit.check_failed", error_class=type(exc).__name__)
        return "unavailable"
    async with identity_session() as session:
        credit = AiCreditRepository(session)
        # the clear compares against the stored previous check, so it runs before the record
        cleared = await credit.auto_clear(info.remaining)
        await credit.record_check(
            limit=info.limit, usage=info.usage, remaining=info.remaining, at=at
        )
    if cleared:
        log.info("ai_credit.cleared")
    day = day_window(at)
    if info.limit is not None and info.limit > 0 and info.remaining is not None:
        used_pct = (info.limit - info.remaining) * 100 / info.limit
        for pct in CREDIT_ALERT_PCTS:
            if used_pct >= pct:
                await alert(
                    "llm_credit",
                    key=str(pct),
                    window_start=day,
                    now=at,
                    threshold_pct=pct,
                    spend_usd=info.usage,
                    limit_usd=info.limit,
                )
    if info.remaining is not None and info.remaining < CREDIT_FLOOR_USD:
        await alert(
            "llm_provider_refused",
            key="low",
            window_start=day,
            now=at,
            level="error",
            remaining_usd=info.remaining,
        )
    return "cleared" if cleared else "recorded"


async def schedule_monitor_pass(now: datetime | None = None) -> int:
    """v2-4: one `monitor_pass` job per `(tenant, account)` of `monitor_targets` (ids only, read
    in `platform_scope()`) for which monitoring is on (`monitoring_on`: both switches), keyed by
    account and UTC day, so a second run the same day queues nothing; the count enqueued. With
    monitoring off for every tenant (`monitoring_possible`) it returns 0 before any read."""
    from mkos_schemas.enums import JobKind

    from app.repositories.jobs import MONITOR_ENTITY, EnqueueSpec
    from app.repositories.listing_health import monitor_targets
    from app.services.monitoring.gate import monitoring_on, monitoring_possible
    from app.workers.monitor_jobs import monitor_job_key

    settings = get_settings()
    if not monitoring_possible(settings):
        return 0
    day = (now or datetime.now(UTC)).astimezone(UTC).date().isoformat()
    async with platform_scope() as session:
        targets = await monitor_targets(session, enabled_marketplaces(settings))
    enqueued = 0
    for tenant_id, account_id in targets:
        if not monitoring_on(tenant_id, settings):
            continue
        try:
            async with unit_of_work(tenant_id) as session:
                made = await JobRunRepository(session, tenant_id).enqueue(
                    EnqueueSpec(
                        kind=JobKind.MONITOR_PASS,
                        entity_type=MONITOR_ENTITY,
                        entity_id=account_id,
                        created_by=None,
                        payload={"marketplace_account_id": str(account_id)},
                        job_key=monitor_job_key(account_id, day),
                    )
                )
                enqueued += int(made.created)
        except Exception as exc:  # one account's failure never blocks another tenant's pass
            log.exception(
                "monitor.schedule_failed",
                account_id=str(account_id),
                error_class=type(exc).__name__,
            )
    log.info("periodic.monitor_pass_scheduled", targets=len(targets), enqueued=enqueued)
    return enqueued


def _plain(fn: Callable[[], Awaitable[Any]]) -> Callable[[int], Awaitable[None]]:
    async def task(timestamp: int) -> None:
        with request_context(new_request_id()):
            await fn()

    return task


# periodic_id -> (cron, the task function, pass_context); cron fields: minute hour dom month dow
PERIODIC: Final[dict[str, tuple[str, Any, bool]]] = {
    REAPER_ID: ("* * * * *", _reaper, True),
    "prune_rate_limits": ("*/5 * * * *", _plain(prune_rate_limits), False),
    "prune_idempotency_keys": ("0 * * * *", _plain(prune_idempotency_keys), False),
    "expire_trials": ("15 * * * *", _plain(run_expire_trials), False),
    "retention_daily": ("0 3 * * *", _retention, True),
    "marketplace_token_refresh": ("*/5 * * * *", _plain(refresh_marketplace_tokens), False),
    "oauth_states_prune": ("30 * * * *", _plain(prune_oauth_states), False),
    "schedule_status_sync": ("* * * * *", _plain(schedule_status_sync), False),
    "check_alerts": ("*/5 * * * *", _plain(check_alerts), False),
    "refresh_ai_credit": ("*/5 * * * *", _plain(refresh_ai_credit), False),  # SI10
    "schedule_error_diagnosis": ("*/10 * * * *", _plain(schedule_error_diagnosis), False),  # SI13
    "schedule_photo_matches": ("*/5 * * * *", _plain(schedule_photo_matches), False),  # F4
    "schedule_photo_links": ("*/2 * * * *", _plain(schedule_photo_links), False),  # G2
    # v2-4: one monitoring pass per account a day (02:30 IST), only where monitoring is on
    "schedule_monitor_pass": ("0 21 * * *", _plain(schedule_monitor_pass), False),
    # ADR-0019 amendment (16 Dec 2026): the admin's new sign-up mail, off unless EMAIL_* is set
    "signup_admin_digest": ("*/5 * * * *", _signup_digest, False),
}


def register_periodic(app: procrastinate.App) -> None:
    """Register every periodic task on `app` (queue `periodic`, its own worker slots, so business
    jobs on `default` never delay the reaper or the token refresh; `queueing_lock` = its id, so
    a slot never queues twice); a second call is a no-op."""

    for periodic_id, (cron, fn, pass_context) in PERIODIC.items():
        name = f"periodic_{periodic_id}"
        if name in app.tasks:
            continue
        if pass_context:
            task: Any = app.task(name=name, queue=PERIODIC_QUEUE, pass_context=True)(fn)
        else:
            task = app.task(name=name, queue=PERIODIC_QUEUE, pass_context=False)(fn)
        app.periodic(cron=cron, periodic_id=periodic_id, queueing_lock=periodic_id)(task)
