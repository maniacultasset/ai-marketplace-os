"""The budget reservation a generation job takes at claim (DATABASE.md:997-998; S18 T7, D10, CP9),
and the AI credit admission and pause (SI10 D4, D5).

`reserve(tenant_id, job_id, attempt)` runs one tenant transaction A:
0. the AI credit row (`ai_credit_state`, revision 0021): a pause, or a fresh `/key` check below
   the floor, refuses at once as `BudgetRefused("credit", reason)`, before any lock or write;
1. `pg_advisory_xact_lock(hashtext('budget:' || tenant_id))`, then the `budget:global` lock;
   always in this order, so two claims never deadlock;
2. the tenant's spend plus reservations of today (UTC) plus `amount` against its cap (its
   drafting day, `tenant_state`); a scan (`health_scan=`) is checked against the brand's own
   scan budget instead (`health_scan_refusal`: its scan spend against
   `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD`, or the brand's cap override when lower), never the
   drafting cap (Week 1 item 7);
3. every tenant's spend plus reservations plus `amount` against `LLM_DAILY_BUDGET_USD`, read in a
   separate read-only `platform_scope()` session B opened and closed while A holds both locks (B
   cannot share A, CANON-ADDENDUM.md:181); each earlier claim committed before it released the
   global lock, so B sees it;
4. `cost_reserved_usd = GENERATION_RESERVATION_USD` on the claimed attempt (fenced);
5. the commit, which releases both locks.

Rules 0-3 are `app.services.ai_credit.admission_refusal`, the same predicate `admission()` runs
for the API precheck and for any other AI spend path before it enqueues (D4), so the two cannot
disagree.

A `brand_embed` job reserves the same way before each paid embedding call, with `amount` the
call's upper-bound cost (`app.services.brand_embed.reservation_usd`), and `release` settles it to
zero once the call's `agent_runs` row holds the real spend.

Every terminal path zeroes the reservation (DATABASE.md `agent_runs` "Budget reservation", SI10):
the job's own `agent_runs` replace it, or the job failed, timed out or was refused. A crash before
the terminal write keeps it until the reaper settles the row.

`pause_ai(reason)` sets the platform pause (first wins) and raises one error-level
`llm_provider_refused` alert; `confirm_key_refusal()` asks OpenRouter's `/key` whether an
upstream 401/403 means the key itself is bad (one call per process per 60 s, shared).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

import httpx

from app.adapters.openrouter.key import KeyRefused, KeyUnavailable, fetch_key
from app.core.alerts import floor_window
from app.core.config import Settings, classify_on_vision, get_settings
from app.core.logging import get_logger
from app.core.model_prices import is_usable_openai_key
from app.db.session import platform_scope, unit_of_work
from app.repositories.ai_credit import AiCreditRepository
from app.repositories.budget import (
    ZERO,
    BudgetRepository,
    BudgetState,
    global_health_scan_spend,
    global_queued_health_scans,
    global_state,
    global_unstarted,
    image_edit_spend,
)
from app.repositories.image_candidates import ImageCandidateRepository
from app.repositories.jobs import JobRunRepository
from app.repositories.transactions import identity_session
from app.services.ai_credit import (
    REASON_CODE,
    CreditRow,
    PauseReason,
    Refusal,
    admission_refusal,
    credit_refusal,
)
from app.services.budget import platform_cap, tenant_default_cap
from app.workers.alerting import alert

log = get_logger(__name__)

# About 10x the real cost of one generation (USD 0.002, V1-RELEASE-CHECKLIST.md:5-7; SI10).
GENERATION_RESERVATION_USD: Final = Decimal("0.02")
KEY_CONFIRM_FOR: Final = timedelta(seconds=60)
PAUSE_ALERT_WINDOW: Final = timedelta(hours=1)

# SI7 (CP-D6; live check D17, 2026-11-07): image output tokens are not bounded by `max_tokens`
# (1290 to 2582 seen with google/gemini-2.5-flash-image), so one edit cost USD 0.039 to 0.078;
# the reservation covers the top of that range.
IMAGE_EDIT_RESERVATION_USD: Final = Decimal("0.10")
# SI12 (PLAN D5): one vision read of a size-chart photo; the same as a generation reservation
# (one call costs well under it). It counts toward the brand and platform daily caps.
SIZE_CHART_READ_RESERVATION_USD: Final = Decimal("0.02")
# SI14 (PLAN D7): one classification (text, up to 6 photos) and one column map (the leftover
# headers, text only). Both count toward the brand and platform daily caps. A classification on
# the vision route is 2 or 3 gpt-4o samples with up to 6 low-detail photos (about USD 0.008, up
# to 0.013); on the text route (`CATEGORY_SUGGEST_MODEL=text`) about USD 0.0002.
CLASSIFY_RESERVATION_USD: Final = Decimal("0.005")
CLASSIFY_VISION_RESERVATION_USD: Final = Decimal("0.02")
COLUMN_MAP_RESERVATION_USD: Final = Decimal("0.002")
# V1.1: one photo-facts read on upload (up to 4 photos at low detail, about USD 0.004); the same
# hold as a generation. It counts toward the brand and platform daily caps.
PHOTO_READ_RESERVATION_USD: Final = Decimal("0.02")
# V1.1 (client feedback item 9): one photo match (the photo and the product's main photo at low
# detail, about USD 0.001). It counts toward the brand and platform daily caps.
PHOTO_MATCH_RESERVATION_USD: Final = Decimal("0.01")
# V2 (v2-3 T12, D17): one listing-health judge call (well under a cent on the stub's budget); it
# counts toward the scan caps (HEALTH_SCAN_*) and the platform daily cap, never the brand's
# drafting cap (Week 1 item 7: a scan has its own per-brand budget).
HEALTH_SCAN_RESERVATION_USD: Final = Decimal("0.005")
# Week 1 item 7 (M4-02 Done-when, M4 gate): the listings one brand's fresh scan day must fit,
# HEALTH_SCAN_TENANT_DAILY_BUDGET_USD >= SCAN_BATCH_FIT x HEALTH_SCAN_RESERVATION_USD (a unit
# test pins it). Today 100 x 0.005 = 0.50 exactly: no headroom if a scan costs more than its
# reservation, so re-derive the cap from the engine's real per-scan cost before the gate run.
SCAN_BATCH_FIT: Final = 100
ImageScope = Literal["image_tenant", "image_global"]
ScanScope = Literal["scan_tenant", "scan_global"]
Scope = Literal[
    "tenant", "global", "credit", "image_tenant", "image_global", "scan_tenant", "scan_global"
]


class BudgetRefused(Exception):  # noqa: N818 - the name the plan uses
    def __init__(self, scope: Scope, reason: PauseReason | None = None) -> None:
        super().__init__(f"budget refused ({scope})")
        self.scope = scope
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PlatformView:
    """The admin read (SI10 T13): the credit row and the platform's aggregate day, no tenant."""

    credit: CreditRow
    everyone: BudgetState


def _day(now: datetime) -> date:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC).date()


async def admission(
    tenant_id: UUID, now: datetime, *, amount: Decimal = GENERATION_RESERVATION_USD
) -> Refusal | None:
    """The one admission read (D4): the credit row and the tenant's day in a short tenant read,
    then the platform sum only when those pass. Nothing is written."""
    async with unit_of_work(tenant_id) as session:
        credit, own = await _admission_reads(session, tenant_id, _day(now))
    return await _admission_rest(credit, own, now, amount)


async def admission_on(
    session: Any,
    tenant_id: UUID,
    now: datetime,
    *,
    amount: Decimal = GENERATION_RESERVATION_USD,
) -> Refusal | None:
    """`admission` for a caller already inside a tenant transaction (SI11: the resolution
    executor in a terminal hook): the credit row and the tenant's day read on `session`, the
    platform sum in a separate read-only `platform_scope()` session only when those pass (as
    `reserve` reads it while it holds the tenant transaction). Nothing is written."""
    credit, own = await _admission_reads(session, tenant_id, _day(now))
    return await _admission_rest(credit, own, now, amount)


async def _admission_reads(
    session: Any, tenant_id: UUID, day: date
) -> tuple[CreditRow, BudgetState]:
    credit = await AiCreditRepository(session).read()
    own = await BudgetRepository(session, tenant_id).tenant_state(
        day, default_cap=tenant_default_cap()
    )
    return credit, own


async def _admission_rest(
    credit: CreditRow, own: BudgetState, now: datetime, amount: Decimal
) -> Refusal | None:
    refusal = admission_refusal(credit, own, None, amount=amount, now=now)
    if refusal is not None:
        return refusal
    async with platform_scope() as platform:
        everyone = await global_state(platform, _day(now), cap=platform_cap())
    return admission_refusal(credit, own, everyone, amount=amount, now=now)


async def platform_view(day: date) -> PlatformView:
    async with platform_scope() as platform:
        credit = await AiCreditRepository(platform).read()
        everyone = await global_state(platform, day, cap=platform_cap())
    return PlatformView(credit=credit, everyone=everyone)


async def global_room(now: datetime) -> tuple[BudgetState, dict[tuple[str, str], int]]:
    """v2-2 (B5): the platform's spend and reservations of today, and every tenant's unstarted
    jobs of a reserving kind per `(kind, entity_type)` (counts only, no ids), in one short
    read-only `platform_scope()` session, for the bulk draft driver's platform allowance. This
    module is the one non-admin place R5 lets open `platform_scope` for the budget."""
    async with platform_scope() as platform:
        everyone = await global_state(platform, _day(now), cap=platform_cap())
        unstarted = await global_unstarted(platform)
    return everyone, unstarted


@dataclass(frozen=True, slots=True)
class ImageEditLimits:
    """PLAN D21: at most `tenant_daily_limit` AI candidates per tenant per UTC day, and at most
    `platform_share` of `LLM_DAILY_BUDGET_USD` spent on edits by the whole platform. `exclude_id`
    is the candidate being checked (it is already queued and must not count itself)."""

    tenant_daily_limit: int
    platform_share: Decimal
    exclude_id: UUID | None = None

    @classmethod
    def from_settings(cls, settings: Settings, exclude_id: UUID | None = None) -> ImageEditLimits:
        return cls(
            tenant_daily_limit=settings.image_edit_tenant_daily_limit,
            platform_share=settings.image_edit_platform_daily_share,
            exclude_id=exclude_id,
        )


async def platform_scan_committed(day: date, reservation: Decimal) -> Decimal:
    """V2-W2 monitoring: every tenant's scan spend today plus open reservations, plus
    `reservation` per queued scan, in one short read-only platform session (the monitor pass's
    platform share, `monitor_jobs.platform_scan_committed`)."""
    async with platform_scope() as platform:
        spent = await global_health_scan_spend(platform, day)
        queued = await global_queued_health_scans(platform)
    return spent + reservation * queued


async def platform_image_spend(day: date) -> Decimal:
    """Today's image-edit spend of the whole platform, in its own short read-only session."""
    async with platform_scope() as platform:
        return await image_edit_spend(platform, day)


async def image_edit_refusal(
    session: Any,
    tenant_id: UUID,
    day: date,
    limits: ImageEditLimits,
    amount: Decimal,
    *,
    platform_spent: Decimal | None = None,
) -> ImageScope | None:
    """The D21 checks, in the caller's tenant transaction under the budget locks: the tenant's
    count of today's AI candidates, then the platform's image spend plus `amount` against its
    share of the platform cap. The worker's claim reads that spend in a separate read-only
    platform session while it holds the locks; the API passes `platform_spent`, read before
    its transaction, so a request never holds two pooled connections (the claim re-checks)."""
    count = await ImageCandidateRepository(session, tenant_id).count_ai_today(
        day, exclude_id=limits.exclude_id
    )
    if count >= limits.tenant_daily_limit:
        return "image_tenant"
    spent = platform_spent if platform_spent is not None else await platform_image_spend(day)
    if spent + amount > limits.platform_share * platform_cap():
        return "image_global"
    return None


async def scan_admission(tenant_id: UUID, now: datetime, *, amount: Decimal) -> Refusal | None:
    """The API pre-check of a scan request (Week 1 item 7): the AI credit row, then the platform
    cap for `amount` (every target's reservation). Never the brand's drafting cap: a scan has its
    own per-brand budget, which `request_scans` checks under its lock and the claim re-checks
    (`health_scan_refusal`). Nothing is written."""
    at = now
    async with unit_of_work(tenant_id) as session:
        credit = await AiCreditRepository(session).read()
    reason = credit_refusal(credit, at)
    if reason is not None:
        return reason
    async with platform_scope() as platform:
        everyone = await global_state(platform, _day(at), cap=platform_cap())
    if everyone.used + amount > everyone.cap:
        return "global"
    return None


@dataclass(frozen=True, slots=True)
class HealthScanLimits:
    """v2-3 T12 (D17): the scan budget, USD per UTC day: one tenant's and the platform's."""

    tenant_daily_usd: Decimal
    platform_daily_usd: Decimal

    @classmethod
    def from_settings(cls, settings: Settings) -> HealthScanLimits:
        return cls(
            tenant_daily_usd=settings.health_scan_tenant_daily_budget_usd,
            platform_daily_usd=settings.health_scan_daily_budget_usd,
        )


async def platform_scan_spend(day: date) -> Decimal:
    """Today's scan spend of the whole platform, in its own short read-only session."""
    async with platform_scope() as platform:
        return await global_health_scan_spend(platform, day)


async def health_scan_refusal(
    session: Any,
    tenant_id: UUID,
    day: date,
    limits: HealthScanLimits,
    amount: Decimal,
    *,
    platform_spent: Decimal | None = None,
) -> ScanScope | None:
    """The scan caps, in the caller's tenant transaction under the budget locks: the tenant's
    scan spend (records of its `health_scan` jobs plus their open reservations) plus `amount`
    against its scan cap (the brand's cap override when that is lower: an override of 0 stops
    scans too), then the platform's against the platform scan cap."""
    budget = BudgetRepository(session, tenant_id)
    own = await budget.health_scan_spend(day)
    if own + amount > await budget.scan_cap(limits.tenant_daily_usd):
        return "scan_tenant"
    spent = platform_spent if platform_spent is not None else await platform_scan_spend(day)
    if spent + amount > limits.platform_daily_usd:
        return "scan_global"
    return None


def outside_drafting_cap(amount: Decimal) -> BudgetState:
    """The brand-side state of a spend the drafting cap does not govern (a scan): it always has
    room for `amount`, so `admission_refusal` can only answer the credit or platform rule."""
    return BudgetState(spent=ZERO, reserved=ZERO, cap=amount)


async def lock_budget(session: Any, tenant_id: UUID) -> None:
    """The two budget locks in their one order (tenant, then global), held to the commit."""
    budget = BudgetRepository(session, tenant_id)
    await budget.lock_tenant()
    await budget.lock_global()


async def reserve(
    tenant_id: UUID,
    job_id: UUID,
    attempt: int,
    *,
    now: datetime | None = None,
    amount: Decimal = GENERATION_RESERVATION_USD,
    image_edit: ImageEditLimits | None = None,
    health_scan: HealthScanLimits | None = None,
) -> bool:
    """Reserve `amount` for the claimed attempt; False when the fence no longer holds. With
    `image_edit` (SI7), the D21 limits are checked first, under the same locks; with
    `health_scan` (v2-3 T12), the scan caps likewise. A scan is admitted against its own
    per-brand scan budget instead of the brand's drafting cap (Week 1 item 7; `tenant_state`
    leaves scans out), and still against the platform cap."""
    at = now or datetime.now(UTC)
    day = _day(at)
    async with unit_of_work(tenant_id) as session:
        credit = await AiCreditRepository(session).read()
        reason = credit_refusal(credit, at)
        if reason is not None:
            log.info(
                "budget.refused",
                scope="credit",
                reason=reason,
                job_id=str(job_id),
                tenant_id=str(tenant_id),
            )
            raise BudgetRefused("credit", reason)
        budget = BudgetRepository(session, tenant_id)
        await budget.lock_tenant()
        await budget.lock_global()
        if image_edit is not None:
            refused = await image_edit_refusal(session, tenant_id, day, image_edit, amount)
            if refused is not None:
                log.info(
                    "budget.refused", scope=refused, job_id=str(job_id), tenant_id=str(tenant_id)
                )
                raise BudgetRefused(refused)
        if health_scan is not None:
            scan_refused = await health_scan_refusal(session, tenant_id, day, health_scan, amount)
            if scan_refused is not None:
                log.info(
                    "budget.refused",
                    scope=scan_refused,
                    job_id=str(job_id),
                    tenant_id=str(tenant_id),
                )
                raise BudgetRefused(scan_refused)
        if health_scan is None:
            own = await budget.tenant_state(day, default_cap=tenant_default_cap())
        else:
            # the scan budget above stands in for the brand's drafting cap: only the platform
            # rule below applies to a scan
            own = outside_drafting_cap(amount)
        if admission_refusal(credit, own, None, amount=amount, now=at) == "tenant":
            log.info("budget.refused", scope="tenant", job_id=str(job_id), tenant_id=str(tenant_id))
            raise BudgetRefused("tenant")
        async with platform_scope() as platform:
            everyone = await global_state(platform, day, cap=platform_cap())
        if admission_refusal(credit, own, everyone, amount=amount, now=at) == "global":
            log.info("budget.refused", scope="global", job_id=str(job_id), tenant_id=str(tenant_id))
            raise BudgetRefused("global")
        return await JobRunRepository(session, tenant_id).reserve_cost(job_id, attempt, amount)


async def release(tenant_id: UUID, job_id: UUID, attempt: int) -> bool:
    """Settle the claimed attempt's reservation to zero (its `agent_runs` now hold the spend);
    False when the fence no longer holds."""
    async with unit_of_work(tenant_id) as session:
        return await JobRunRepository(session, tenant_id).reserve_cost(job_id, attempt, Decimal(0))


async def pause_ai(
    reason: PauseReason, *, job_id: UUID | None = None, now: datetime | None = None
) -> bool:
    """Pause AI for every tenant (first wins) and, when this call set it, raise one error-level
    `llm_provider_refused` alert after the commit. A failure to write is logged at ERROR and
    swallowed (P:§2 D5): the caller's job outcome stands either way. True when this call set it."""
    at = now or datetime.now(UTC)
    try:
        async with identity_session() as session:
            changed = await AiCreditRepository(session).pause(reason, at)
    except Exception as exc:
        log.error("ai_credit.pause_failed", reason=reason, error_class=type(exc).__name__)
        return False
    if not changed:
        return False
    log.warning("ai_credit.paused", reason=reason)
    fields: dict[str, Any] = {"error_code": REASON_CODE[reason].value}
    if job_id is not None:
        fields["job_id"] = job_id
    await alert(
        "llm_provider_refused",
        key=reason,
        window_start=floor_window(at, PAUSE_ALERT_WINDOW),
        now=at,
        level="error",
        **fields,
    )
    return True


# One `/key` confirmation per process per KEY_CONFIRM_FOR; concurrent callers share it.
_key_answer: tuple[datetime, bool] | None = None
_key_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _confirm_lock() -> asyncio.Lock:
    global _key_lock
    loop = asyncio.get_running_loop()
    if _key_lock is None or _key_lock[0] is not loop:
        _key_lock = (loop, asyncio.Lock())
    return _key_lock[1]


def reset_key_confirmation() -> None:
    """Forget the cached `/key` answer (tests, and a new process)."""
    global _key_answer
    _key_answer = None


async def confirm_key_refusal(
    *, now: datetime | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> bool:
    """True only when OpenRouter's `/key` answers 401/403 (D5, CP-D15): an upstream 401/403 may
    be a moderation refusal of tenant text, so only the key check proves a bad key. A 200, an
    unavailable check, another gateway or no key → False. Worker-only: the API holds no key."""
    global _key_answer
    async with _confirm_lock():
        at = now or datetime.now(UTC)
        if _key_answer is not None and timedelta(0) <= at - _key_answer[0] < KEY_CONFIRM_FOR:
            return _key_answer[1]
        settings = get_settings()
        answer = False
        if settings.llm_gateway == "openrouter" and is_usable_openai_key(
            settings.openrouter_api_key
        ):
            key = settings.openrouter_api_key or ""
            try:
                await fetch_key(key, transport=transport)
            except KeyRefused:
                answer = True
            except KeyUnavailable as exc:
                log.warning("ai_credit.key_confirm_unavailable", error_class=type(exc).__name__)
        log.info("ai_credit.key_confirmed", refused=answer)
        _key_answer = (at, answer)
        return answer


def classify_reservation_usd(settings: Settings) -> Decimal:
    """The reservation of one classification on its route (`CATEGORY_SUGGEST_MODEL`)."""
    return (
        CLASSIFY_VISION_RESERVATION_USD
        if classify_on_vision(settings)
        else CLASSIFY_RESERVATION_USD
    )
