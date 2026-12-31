"""The resolution read (SI11 T20; ADR-0028 proposed; P:B8; CP-D18): `GET /api/v1/listings/{id}/
resolution`, what Kuinn checked, changed and still needs for one listing, and the lane and cause
of each issue row the inbox shows.

- `labels(rows, ...)` (pure): an issue's lane and cause. A row a repair was written for, or one
  closed by a repair, is `auto_repair`; a row Kuinn's content fix closed (`deterministic_fix`) is
  `auto_content` and one its AI rewrite closed (`ai_correction`) `ai_field`; a row linked to a
  task takes the task's lane (a `permission_decision` is the marketplace's, a
  `marketplace_error_review` staff's, a fact or image question the seller's); an open row a live
  or succeeded fix job covers (`fix_lanes`: its payload's `issue_ids`, by `mode`) takes that
  job's lane; any other row the planner's own rules (`plan.label`). WARNINGs carry no lane. The
  read never re-runs the engine's content or AI checks: the lane is what Kuinn did. Client item
  20: an open row whose repair is held (a suggested fix, auto-fix off) is the seller's, and so,
  with auto-fix off, is a row the executor kept as a suggested content fix or AI rewrite
  (`waiting_fixes`).
- `state_of(facts)` (pure): the precedence `live` > `fixing` > `checking` > `resubmitted` >
  `stopped` > `needs_marketplace` > `needs_you` > `fix_ready` > `idle`. A generation that failed
  (`failed/generation_failed`) with blocking rows open is `stopped` too, after `needs_you` (its
  next step `regenerate`), so a fix job that ended with no version never reads `idle`. A family
  whose last send of a version still waits for an item is `needs_you` before `resubmitted`: no
  send of that version follows.
- `attempts(...)` (pure): one `precheck` per dry-run job and one per submission, newest first,
  at most 10. An attempt's window runs from its start to the next attempt's start: its failures
  are the ERROR rows first seen in it (the dry run's channel and version for a pre-check, the
  live channel for a submission), its changes the repairs written, the rows Kuinn closed and the
  seller answers given in it.
- `resolution_for(principal, listing_id)`: the read; another tenant's listing (or none) is 404.

The read never runs the engine and never writes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.adapters.base import MAX_ATTEMPTS as MAX_SENDS
from app.adapters.registry import adds_sizes
from app.core.errors import NotFoundError
from app.core.rbac import Principal
from app.core.seller_text import without_api_text
from app.repositories.resolution import FIX_JOB_STATUSES, LinkedTask, VersionRow
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.publish_rules import report_retryable
from app.services.resolution.plan import (
    ADAPTER_SOURCES,
    INERT_SOURCES,
    Cause,
    IssueView,
    Lane,
    PlanContext,
    cause_of,
    label,
)
from app.services.status_sync import MAX_POLLS, WAITING, only_parent_refused, stopped

MAX_CYCLES: Final = 3
MAX_ATTEMPTS: Final = 10
MAX_ITEMS: Final = 50
LIVE_TASK: Final = frozenset({"open", "answered"})
ANSWERED: Final = frozenset({"answered", "applied"})
LIVE_JOB: Final = frozenset({"queued", "running"})
SELLER_TASKS: Final = frozenset({"missing_fact", "conflicting_facts", "image_replacement"})
FIX_MODE_LANES: Final[Mapping[str, Lane]] = {"auto_fix": "auto_content", "ai_field": "ai_field"}
CLOSED_LANES: Final[Mapping[str, Lane]] = {
    "deterministic_fix": "auto_content",
    "ai_correction": "ai_field",
}
TASK_LANES: Final[Mapping[str, Lane]] = {
    "permission_decision": "marketplace",
    "marketplace_error_review": "staff",
    **dict.fromkeys(SELLER_TASKS, "seller"),
}
PRECHECK_VERDICTS: Final = frozenset({"clean", "issues", "failed"})
OPEN_SUBMISSION: Final = frozenset({"pending", "accepted", "partially_accepted"})
PREVIEW_SUFFIX: Final = "|preview"
# SI13 (CP-D8): the seller actions that open no inbox question, by the issue's code
ACTION_OF: Final[Mapping[str, str]] = {
    "CATEGORY_MISMATCH": "recategorize",
    "IDENTIFIER_DUPLICATE": "edit_identifier",
    "IDENTIFIER_INVALID": "edit_identifier",
    "IDENTIFIER_MISSING": "edit_identifier",
}
CONTENT_ROOTS: Final = ("content.", "keywords.")
SELLER_ACTION_TEXT: Final[Mapping[str, str]] = {
    "recategorize": "Amazon files this product under another category. Choose the matching "
    "category, then regenerate the listing.",
    "edit_identifier": "Amazon does not accept this product's barcode or GTIN exemption. Check the "
    "barcode on the product, or choose the exemption only if Amazon approved it for this brand "
    "and category.",
    "edit_content": "This text does not pass the marketplace's rules, for example a title that "
    "is too long. Edit the listing to fix it, then save a new version.",
}
BARCODE_KEPT_TEXT: Final = (
    "Amazon does not accept the barcode of this product, and Kuinn cannot send another one because "
    "Amazon already has the listing. Change the barcode in Seller Central."
)
BARCODE_STOPPED_TEXT: Final = (
    f"{BARCODE_KEPT_TEXT} Then edit the text and save it as a new version, so it can be sent again."
)
"""For a stopped listing: no read sees the change, and the refused version has no task to close."""
APPROVED_BEFORE_TEXT: Final = (
    "This version was approved before, so it cannot be approved again. Edit the text and save it "
    "as a new version."
)
PARTLY_SENT_TEXT: Final = (
    "The marketplace accepted only a part of this listing. Kuinn cannot send the rest again yet. "
    "Fix it in your seller account on the marketplace, or ask Kuinn support."
)
PARTLY_SENT_ADDS_TEXT: Final = (
    "The marketplace accepted only a part of this listing. Correct what it refused, then approve "
    "and send. Kuinn adds the missing sizes and sends changes for the others."
)
"""Where a later send can make a missing size (`registry.adds_sizes`)."""
SEND_WAITS_TEXT: Final = (
    "Kuinn does not have an answer for every item of this listing yet. Wait 5 minutes, then press "
    "Publish. Kuinn looks first and sends only what is missing."
)
LAST_SEND_OPEN_TEXT: Final = (
    "Kuinn does not have an answer for every item of this listing, and this version was sent 3 "
    "times, so it cannot be sent again. Edit the text and save it as a new version, then approve "
    "and send it. Kuinn looks first and adds what is missing."
)
LAST_SEND_CLOSED_TEXT: Final = (
    "This version was sent 3 times, so it cannot be sent again. Edit the text and save it as a new "
    "version, then approve and send it. Kuinn looks first and adds what is missing."
)
LAST_SEND_REFUSED_TEXT: Final = (
    "This version was sent 3 times, so it cannot be sent again. First correct what was refused. "
    "Then edit the text and save it as a new version, and approve and send it."
)
"""A corrected detail makes no version by itself any more, so the text is edited after it."""
MAIN_REFUSED_TEXT: Final = (
    "Amazon refused the main item of this listing, and no size is on sale now. {first} edit the "
    "text and save it as a new version, and approve and send it. Kuinn keeps looking."
)
"""The version Amazon has is never sent again as it is, so a new one is the step that works."""
MAIN_REFUSED_OPEN: Final = "First open the problem to see what is wrong. Then"
MAIN_REFUSED_TASK: Final = "First do what the open task says. Then"
MAIN_REFUSED_QUESTION: Final = "First answer the open question. Then"
MAIN_REFUSED_FIX: Final = "Kuinn has a fix ready. To send it,"
STOPPED_TEXT: Final = (
    "Amazon does not sell this listing now because of a problem. {step} The listing then comes back "
    "by itself when Amazon sells it again."
)
"""A listing that was on sale. A new version is read as every send is: while the stop stands, the
stop is its answer. So the step says to send only what can end it. At most 300 characters in all
(`NextStepOut.text`)."""
STOPPED_OPEN: Final = (
    "First open the problem. If the text is the cause, edit it and save it as a new version, then "
    "approve and send it. If not, send nothing and solve it in Seller Central."
)
STOPPED_TASK: Final = "First do what the open task says. Send nothing until the stop is over."
STOPPED_QUESTION: Final = (
    "First answer the question. If that is the cause, edit the text and save it as a new "
    "version, then approve and send it. If not, send nothing and solve it in Seller Central."
)
STOPPED_FIX: Final = (
    "Kuinn has a fix ready. To send it, edit the text and save it as a new version, then approve "
    "and send it."
)


# ---- labels ----


def _view(row: Any) -> IssueView:
    return IssueView(
        id=row.id,
        source=row.source,
        field_path=row.field_path,
        error_code=row.error_code,
        error_class=row.error_class,
        severity=row.severity,
        marketplace_code=row.marketplace_code,
        channel="preview" if row.dedupe_key.endswith(PREVIEW_SUFFIX) else "live",
    )


def held_issues(repairs: Iterable[Any]) -> frozenset[uuid.UUID]:
    """Client item 20: the issues whose live repair is held (a suggested fix, auto-fix off)."""
    return frozenset(
        r.source_issue_id
        for r in repairs
        if getattr(r, "held", False) and r.retired_at is None and r.source_issue_id is not None
    )


SUGGESTED_LANES: Final[frozenset[str]] = frozenset({"auto_content", "ai_field"})


def waiting_fixes(
    rows: Iterable[Any],
    *,
    repaired: Iterable[uuid.UUID] = (),
    fixing: Mapping[uuid.UUID, Lane] | None = None,
    critical_keys: frozenset[str] = frozenset(),
    locked: Mapping[uuid.UUID, frozenset[str]] | None = None,
) -> frozenset[uuid.UUID]:
    """Client item 20, with the brand's auto-fix off: the open adapter ERRORs the executor kept
    as a suggested content fix or AI rewrite (`approve_fix`, no repair row behind it). Such a row
    has no repair, no linked task (a staff or seller task would be its lane) and no fix job, and
    the planner's own rules give it `auto_content` or `ai_field` when the content fix and the AI
    may run. The read never re-runs the engine's checks, so this is the executor's own outcome:
    a content fix it could not make goes to a staff task, never here."""
    repaired_ids = set(repaired)
    covered = fixing or {}
    out: set[uuid.UUID] = set()
    for row in rows:
        if (
            row.status != "open"
            or row.severity != "error"
            or row.source not in ADAPTER_SOURCES
            or row.human_task_id is not None
            or row.id in repaired_ids
            or row.id in covered
            or (row.action_taken or "").startswith("repair:")
        ):
            continue
        owner = getattr(row, "listing_id", None)
        ctx = PlanContext(
            critical_keys=critical_keys,
            content_fixable=frozenset({row.id}),
            ai_allowed=True,
            locked_paths=(
                (locked or {}).get(owner, frozenset()) if owner is not None else frozenset()
            ),
        )
        found = label(_view(row), ctx)
        if found is not None and found[0] in SUGGESTED_LANES:
            out.add(row.id)
    return frozenset(out)


async def suggested_issues(
    uow: TenantUnitOfWork,
    listing: Any,
    issues: Sequence[Any],
    repairs: Sequence[Any],
    jobs: Sequence[Any],
) -> frozenset[uuid.UUID]:
    """Client item 20: one listing's issues whose fix waits for the seller's "Apply fixes": a
    held repair, and (auto-fix off) a suggested content fix or AI rewrite (`waiting_fixes`)."""
    held = held_issues(repairs)
    if await uow.tenants.auto_fix_enabled():
        return held
    return held | waiting_fixes(
        issues,
        repaired={r.source_issue_id for r in repairs if r.source_issue_id is not None},
        fixing=fix_lanes(jobs),
        critical_keys=await uow.product_facts.critical_keys(),
        locked={listing.id: frozenset(getattr(listing, "locked_paths", None) or ())},
    )


def fix_lanes(jobs: Iterable[Any]) -> dict[uuid.UUID, Lane]:
    """issue id -> the lane of the live or succeeded resolution fix job that covers it (the
    newest job wins: `jobs` come newest first)."""
    out: dict[uuid.UUID, Lane] = {}
    for job in jobs:
        payload = job.payload_json or {}
        if (
            job.kind != "listing_generate"
            or payload.get("trigger") != "resolution"
            or job.status not in FIX_JOB_STATUSES
        ):
            continue
        lane = FIX_MODE_LANES.get(str(payload.get("mode", "")))
        if lane is None:
            continue
        for raw in payload.get("issue_ids") or ():
            try:
                out.setdefault(uuid.UUID(str(raw)), lane)
            except ValueError:
                continue
    return out


def labels(
    rows: Iterable[Any],
    *,
    repaired: Iterable[uuid.UUID] = (),
    task_kinds: Mapping[uuid.UUID, str] | None = None,
    critical_keys: frozenset[str] = frozenset(),
    fixing: Mapping[uuid.UUID, Lane] | None = None,
    recategorizable: Iterable[uuid.UUID] = (),
    locked: Mapping[uuid.UUID, frozenset[str]] | None = None,
    held: Iterable[uuid.UUID] = (),
) -> dict[uuid.UUID, tuple[Lane, Cause]]:
    """issue id -> (lane, cause); WARNING rows are left out. `fixing` is `fix_lanes(jobs)`;
    `recategorizable` the listings the seller may still recategorise (SI13, CP-D7); `locked`
    each listing's locked paths (client feedback 14: a refusal on one is the seller's edit);
    `held` the issues whose repair waits for the seller to apply it (client item 20)."""
    held_ids = set(held)
    repaired_ids = set(repaired) - held_ids
    kinds = task_kinds or {}
    covered = fixing or {}
    ctx = PlanContext(critical_keys=critical_keys)
    movable = set(recategorizable)
    ctx_movable = PlanContext(critical_keys=critical_keys, recategorizable=True)
    out: dict[uuid.UUID, tuple[Lane, Cause]] = {}
    for row in rows:
        if row.severity != "error":
            continue
        view = _view(row)
        lane: Lane | None = None
        if row.status == "open" and row.id in held_ids:
            lane = "seller"  # client item 20: a suggested fix the seller applies
        elif row.id in repaired_ids or (row.action_taken or "").startswith("repair:"):
            lane = "auto_repair"
        elif row.status != "open" and row.resolution in CLOSED_LANES:
            lane = CLOSED_LANES[row.resolution]
        elif row.human_task_id is not None and kinds.get(row.human_task_id) in TASK_LANES:
            lane = TASK_LANES[kinds[row.human_task_id]]
        elif row.status == "open" and row.id in covered:
            lane = covered[row.id]
        if lane is not None:
            out[row.id] = (lane, cause_of(view, lane, {}))
            continue
        owner = getattr(row, "listing_id", None)
        use = ctx_movable if owner in movable else ctx
        locked_here = (locked or {}).get(owner) if owner is not None else None
        if locked_here:
            use = replace(use, locked_paths=locked_here)
        found = label(view, use)
        if found is not None:
            out[row.id] = found
    return out


async def recategorizable_listings(
    uow: TenantUnitOfWork, rows: Sequence[Any]
) -> frozenset[uuid.UUID]:
    """SI13: the listings of the open adapter CATEGORY_MISMATCH rows that the seller may still
    recategorise (the planner's rule 2 context, read only)."""
    from app.services.product_recategorize import recategorizable

    ids = sorted(
        {
            r.listing_id
            for r in rows
            if r.status == "open" and r.error_code == ErrorCode.CATEGORY_MISMATCH.value
        }
    )
    found: set[uuid.UUID] = set()
    for listing_id in ids[:MAX_ITEMS]:
        listing = await uow.listings.get(listing_id)
        if listing is not None and await recategorizable(uow, listing):
            found.add(listing_id)
    return frozenset(found)


def blocking_errors(rows: Iterable[Any]) -> list[Any]:
    """The open ERROR rows that can stop a listing: never an advisory `health` or `monitor`
    row (v2-3 AC11, v2-4 D8), so `state_of` shows a V1 seller the same state with or without
    them."""
    return [
        r
        for r in rows
        if r.status == "open" and r.severity == "error" and r.source not in INERT_SOURCES
    ]


def seller_action(rows: Iterable[Any], lanes: Mapping[uuid.UUID, tuple[Lane, Cause]]) -> str | None:
    """SI13 (CP-D8): the seller action an open ERROR asks for with no inbox question:
    `recategorize` (a category the marketplace refiled) before `edit_identifier` (a barcode
    Amazon refused, or no barcode and no approved GTIN exemption) before `edit_content` (text
    that failed Kuinn's own check)."""
    kinds: set[str] = set()
    for r in rows:
        if r.status != "open" or r.severity != "error" or lanes.get(r.id, ("",))[0] != "seller":
            continue
        if r.error_code in ACTION_OF:
            kinds.add(ACTION_OF[r.error_code])
        elif r.source not in ADAPTER_SOURCES and r.field_path.startswith(CONTENT_ROOTS):
            kinds.add("edit_content")  # QA: the seller's own text failed Kuinn's check
    for kind in ("recategorize", "edit_identifier", "edit_content"):
        if kind in kinds:
            return kind
    return None


async def labels_for(
    uow: TenantUnitOfWork, rows: Sequence[Any]
) -> dict[uuid.UUID, tuple[Lane, Cause]]:
    """`labels` with the repairs, the linked tasks and the critical keys read from the store."""
    errors = [r for r in rows if r.severity == "error"]
    if not errors:
        return {}
    repaired = await uow.resolution.repaired_issue_ids([r.id for r in errors])
    held = await uow.resolution.repaired_issue_ids([r.id for r in errors], held=True)
    tasks = await uow.resolution.task_kinds(
        sorted({r.human_task_id for r in errors if r.human_task_id is not None})
    )
    jobs = await uow.resolution.fix_jobs(
        sorted({r.listing_id for r in errors if r.status == "open"})
    )
    critical = await uow.product_facts.critical_keys()
    fixing = fix_lanes(jobs)
    if not await uow.tenants.auto_fix_enabled():
        # client item 20: a content fix or AI rewrite Kuinn only suggests is the seller's too
        held = held | waiting_fixes(
            errors, repaired=repaired, fixing=fixing, critical_keys=critical
        )
    return labels(
        errors,
        repaired=repaired,
        task_kinds={k: v[0] for k, v in tasks.items()},
        critical_keys=critical,
        fixing=fixing,
        recategorizable=await recategorizable_listings(uow, errors),
        held=held,
    )


# ---- state ----


@dataclass(frozen=True, slots=True)
class ReadFacts:
    status: str
    status_reason: str | None = None
    remote_check_status: str | None = None
    live_preview: bool = False
    live_status_sync: bool = False
    """A `listing_status_sync` job of any op is live: only then is a `pending` stamp a wait (a
    stamp left behind with no job, fix round 2, is not)."""
    live_fix_job: bool = False
    latest_submission: tuple[str, str] | None = None
    """(actor_type, outcome) of the newest submission."""
    cycles: int = 0
    open_blocking: bool = False
    marketplace_tasks: tuple[uuid.UUID, ...] = ()
    seller_tasks: tuple[uuid.UUID, ...] = ()
    fix_ready: bool = False
    """The current version came from an automatic fix job and is not approved."""
    waiting_repairs: tuple[str, ...] = ()
    """The fields of open `auto_repair` rows (a published listing's repairs wait, CP-D21)."""
    seller_action: str | None = None
    """SI13 (CP-D8): `recategorize` or `edit_identifier` when an open seller-lane ERROR asks
    for that action on the listing (no inbox question)."""
    answer_ready: bool = False
    """The current version is a seller's own fact answer or edit made after a refused or failed
    send, checked and not approved: a teammate approves and resends it."""
    approved_before: bool = False
    """The current version was approved once and that approval no longer stands (a detail changed
    before the send): no version is approved twice, so only a new one goes on."""
    partly_sent: bool = False
    """A `failed` family the marketplace accepted only a part of, with nothing Kuinn can retry."""
    last_send_open: bool = False
    """A `failed` family whose version had its last send, and that send still waits for an item:
    Publish is refused (`publish_gate`), and the send of a new version closes it."""
    send_waits: bool = False
    """A `failed` family whose newest send still waits for an item, and the version may be sent
    again: Publish looks first and goes on with that send."""
    last_send_closed: bool = False
    """A `blocked` family whose version had its last send, and that send ended with a part of it
    not taken: Publish is refused, and only a new version goes on."""
    last_send_refused: bool = False
    """That last send was refused in part, so the same content would be refused again."""
    adds_sizes: bool = False
    """A later send of the family makes the sizes the marketplace never took."""
    barcode_kept: bool = False
    """An open ERROR is about the barcode and Amazon has the listing: no send carries another."""
    main_refused: bool = False
    """A published family that is not for sale for its main item alone (`only_parent_refused`)."""
    stopped: bool = False
    """A published listing the marketplace stopped after it was on sale (`status_sync.stopped`)."""
    other_errors: bool = False
    """An open ERROR row Kuinn has no repair for."""
    unconfirmed_by: str | None = None
    """The marketplace's name, when a published listing had every counted read and the marketplace
    has not said yet that it is there or that it is refused."""
    only_skipped: bool = False
    """Every closed question behind the open ERROR rows was skipped: no answer to use."""


def state_of(f: ReadFacts) -> str:
    if f.status == "published":
        return "live"
    if f.live_fix_job:
        return "fixing"
    if f.live_preview or (f.remote_check_status == "pending" and f.live_status_sync):
        return "checking"
    if f.last_send_open:
        return "needs_you"  # also after Kuinn's own resend: nothing goes on by itself
    if f.last_send_closed and not _own_way(f):
        return "needs_you"
    if f.send_waits and not f.seller_tasks:
        return "idle"  # what an older send was refused for is in this one: no answer yet
    if (
        f.latest_submission is not None
        and f.latest_submission[0] == "system"
        and f.latest_submission[1] in OPEN_SUBMISSION
    ):
        return "resubmitted"
    if f.status_reason == "corrections_exhausted" or (f.cycles >= MAX_CYCLES and f.open_blocking):
        return "stopped"
    if (
        f.status == "blocked"
        and f.status_reason == "marketplace_action_required"
        and f.marketplace_tasks
    ):
        return "needs_marketplace"
    if f.seller_tasks or f.seller_action:
        return "needs_you"
    if f.status == "blocked" and f.status_reason == "human_task_open":
        return "needs_you"  # every question closed: a regenerate uses the answers, if any
    if f.status == "failed" and f.status_reason == "generation_failed" and f.open_blocking:
        return "stopped"  # a fix job ended with no version: never `idle` with nobody told
    if f.approved_before:
        return "needs_you"
    if f.fix_ready or f.answer_ready:
        return "fix_ready"
    return "idle"


def _own_way(f: ReadFacts) -> bool:
    """The seller's action of an open refusal makes the new version itself, or names that step."""
    return f.seller_action == "recategorize" or (
        f.seller_action == "edit_identifier" and f.barcode_kept
    )


def _main_refused_text(f: ReadFacts) -> str:
    first = MAIN_REFUSED_OPEN
    if f.seller_tasks:
        first = MAIN_REFUSED_QUESTION
    elif f.marketplace_tasks:
        first = MAIN_REFUSED_TASK
    elif f.waiting_repairs and not f.other_errors:
        first = MAIN_REFUSED_FIX
    return MAIN_REFUSED_TEXT.format(first=first)


def _stopped_text(f: ReadFacts) -> str:
    step = STOPPED_OPEN
    if f.marketplace_tasks:  # before a question: no answer ends what only the marketplace can lift
        step = STOPPED_TASK
    elif f.seller_tasks:
        step = STOPPED_QUESTION
    elif f.waiting_repairs and not f.other_errors:
        step = STOPPED_FIX
    return STOPPED_TEXT.format(step=step)


def next_step(state: str, f: ReadFacts) -> dict[str, Any]:
    if state == "live":
        if f.main_refused:
            return {"kind": "none", "text": _main_refused_text(f)}
        if f.stopped and not f.barcode_kept:
            return {"kind": "none", "text": _stopped_text(f)}
        if f.waiting_repairs:
            fields = ", ".join(sorted(set(f.waiting_repairs)))[:200]
            return {
                "kind": "none",
                "text": f"Kuinn's fix for {fields} goes out with the next update.",
            }
        if f.unconfirmed_by is not None:
            return {
                "kind": "none",
                "text": f"{f.unconfirmed_by} has not confirmed this yet. Kuinn checks once a day. "
                'Press "Check status now" to look sooner.',
            }
        if f.barcode_kept:
            return {"kind": "none", "text": BARCODE_KEPT_TEXT}
        return {"kind": "none"}
    if state == "fixing":
        return {"kind": "wait", "text": "Kuinn is preparing a fix for the listing."}
    if state == "checking":
        return {"kind": "wait", "text": "Kuinn is checking the listing with the marketplace."}
    if state == "resubmitted":
        return {
            "kind": "wait",
            "text": "Kuinn sent the fixed listing again; waiting for the marketplace.",
        }
    if state == "stopped" and f.status_reason == "generation_failed":
        return {
            "kind": "regenerate",
            "task_ids": list(f.marketplace_tasks)[:20],
            "text": "Kuinn could not fix the listing. Regenerate it or edit the field to try again.",
        }
    if state == "stopped":
        return {
            "kind": "resume",
            "task_ids": list(f.seller_tasks + f.marketplace_tasks)[:20],
            "text": "Kuinn tried 3 times. Edit the listing or answer the open question to try again.",
        }
    if state == "needs_marketplace":
        return {
            "kind": "marketplace",
            "task_ids": list(f.marketplace_tasks)[:20],
            "text": "This needs a step outside Kuinn first. The task says what to do.",
        }
    if state == "needs_you" and f.last_send_closed and not f.seller_tasks and not _own_way(f):
        text = LAST_SEND_REFUSED_TEXT if f.last_send_refused else LAST_SEND_CLOSED_TEXT
        return {"kind": "edit_content", "text": text}
    if state == "needs_you" and f.seller_action is not None and not f.seller_tasks:
        if f.seller_action == "edit_identifier" and f.barcode_kept:
            return {"kind": f.seller_action, "text": BARCODE_STOPPED_TEXT}
        return {"kind": f.seller_action, "text": SELLER_ACTION_TEXT[f.seller_action]}
    if state == "needs_you" and f.last_send_open and not f.seller_tasks:
        return {"kind": "edit_content", "text": LAST_SEND_OPEN_TEXT}
    if state == "needs_you" and not f.seller_tasks and f.status_reason == "human_task_open":
        if f.only_skipped:  # nothing was saved: a new text would cost and change nothing
            return {
                "kind": "edit_content",
                "text": "The question was skipped, so nothing changed. Edit the listing to go on. "
                "If the detail is still missing, the question comes back.",
            }
        return {
            "kind": "regenerate",
            "text": "Your answers are saved. Generate the listing again to use them.",
        }
    if state == "needs_you" and not f.seller_tasks and f.approved_before:
        return {"kind": "edit_content", "text": APPROVED_BEFORE_TEXT}
    if state == "needs_you":
        return {
            "kind": "answer",
            "task_ids": list(f.seller_tasks)[:20],
            "text": "Answer the open question so Kuinn can fix the listing.",
        }
    if state == "fix_ready" and not f.fix_ready:
        return {
            "kind": "approve",
            "text": "Your change is in a new version. A teammate who did not make it approves "
            "and resends it.",
        }
    if state == "fix_ready":
        return {
            "kind": "approve",
            "text": "Kuinn prepared a fix. Another team member approves and resends it.",
        }
    if f.send_waits:
        return {"kind": "none", "text": SEND_WAITS_TEXT}
    if f.partly_sent:
        return {"kind": "none", "text": PARTLY_SENT_ADDS_TEXT if f.adds_sizes else PARTLY_SENT_TEXT}
    return {"kind": "none"}


# ---- attempts ----


@dataclass(frozen=True, slots=True)
class _Attempt:
    kind: str
    start: datetime
    at: datetime
    number: int
    version_id: uuid.UUID | None
    actor: str
    outcome: str
    out: dict[str, Any] = field(default_factory=dict)


def _precheck(job: Any) -> _Attempt | None:
    payload = job.payload_json or {}
    if job.kind != "listing_status_sync" or payload.get("op") != "preview":
        return None
    verdict = (job.result_json or {}).get("remote_check")
    if verdict in PRECHECK_VERDICTS:
        outcome = str(verdict)
    else:
        outcome = "pending" if job.status in LIVE_JOB else "failed"
    raw = payload.get("version_id")
    try:
        version_id = uuid.UUID(str(raw)) if raw else None
    except ValueError:
        version_id = None
    return _Attempt(
        "precheck",
        start=job.queued_at,
        at=job.finished_at or job.queued_at,
        number=0,
        version_id=version_id,
        actor="system",
        outcome=outcome,
    )


def _submission(row: Any, number: int) -> _Attempt:
    return _Attempt(
        "submission",
        start=row.created_at,
        at=row.created_at,
        number=number,
        version_id=row.listing_version_id,
        actor="system" if row.actor_type == "system" else "user",
        outcome=row.outcome,
    )


def _numbered(submissions: Sequence[Any], total: int | None) -> list[_Attempt]:
    """Each send numbered by its order on the whole listing (QA: `attempt` restarts at 1 for
    every version, so a resend of version 2 read "Sent 1" again). `submissions` are the newest
    ones, newest first; `total` is the listing's count (None: the page is all of them)."""
    count = len(submissions) if total is None else max(total, len(submissions))
    return [_submission(row, min(count - index, 99)) for index, row in enumerate(submissions)]


def _within(at: datetime | None, start: datetime, end: datetime | None) -> bool:
    return at is not None and at >= start and (end is None or at < end)


def _text(value: str, limit: int) -> str:
    return value[:limit] if value else "-"


def attempts(
    *,
    jobs: Sequence[Any],
    submissions: Sequence[Any],
    issues: Sequence[Any],
    repairs: Sequence[Any],
    tasks: Sequence[LinkedTask],
    versions: Mapping[uuid.UUID, VersionRow],
    lanes: Mapping[uuid.UUID, tuple[Lane, Cause]],
    total_submissions: int | None = None,
) -> list[dict[str, Any]]:
    found = [a for a in (_precheck(j) for j in jobs) if a is not None]
    found += _numbered(submissions, total_submissions)
    found = [a for a in found if a.version_id in versions]
    found.sort(key=lambda a: (a.start, a.kind))
    by_issue = {i.id: i for i in issues}
    out: list[dict[str, Any]] = []
    for index, attempt in enumerate(found):
        end = found[index + 1].start if index + 1 < len(found) else None
        preview = attempt.kind == "precheck"
        failed = []
        for row in issues:
            if row.severity != "error" or not _within(row.first_seen_at, attempt.start, end):
                continue
            if row.dedupe_key.endswith(PREVIEW_SUFFIX) != preview:
                continue
            if preview and row.listing_version_id != attempt.version_id:
                continue
            lane, cause = lanes.get(row.id, ("staff", "unknown"))
            failed.append(
                {
                    "field": _text(row.field_path, 192),
                    "message": _text(without_api_text(row.plain_message or row.message), 1000),
                    "lane": lane,
                    "cause": cause,
                    "marketplace_code": (row.marketplace_code or None)
                    and row.marketplace_code[:64],
                }
            )
        changed: list[dict[str, Any]] = []
        for repair in sorted(repairs, key=lambda r: r.created_at):
            if _within(repair.created_at, attempt.start, end):
                changed.append(
                    {
                        "kind": "repair",
                        "field": _text(repair.field_path, 192),
                        "rule": repair.rule,
                        "summary": _text(
                            f"Kuinn set {repair.attribute} the way the marketplace accepts it.",
                            300,
                        ),
                    }
                )
        for row in issues:
            if row.resolution not in ("deterministic_fix", "ai_correction") or (
                row.action_taken or ""
            ).startswith("repair:"):
                continue
            if not _within(row.resolved_at, attempt.start, end):
                continue
            kind = "ai_correction" if row.resolution == "ai_correction" else "content_fix"
            changed.append(
                {
                    "kind": kind,
                    "field": _text(row.field_path, 192),
                    "summary": _text(
                        row.action_taken
                        or (
                            "Kuinn rewrote this field."
                            if kind == "ai_correction"
                            else "Kuinn fixed this field."
                        ),
                        300,
                    ),
                }
            )
        seen: set[uuid.UUID] = set()
        for task in tasks:
            if task.kind not in SELLER_TASKS or task.task_id in seen:
                continue
            if task.status not in ANSWERED or not task.has_value:
                continue  # still open, or skipped: nothing on the product changed
            if not _within(task.answered_at, attempt.start, end):
                continue
            seen.add(task.task_id)
            issue = by_issue.get(task.issue_id)
            path = task.target_path or (issue.field_path if issue is not None else "listing")
            changed.append(
                {
                    "kind": "seller_answer",
                    "field": _text(path, 192),
                    "summary": "The seller answered this question.",
                }
            )
        version = versions[attempt.version_id]  # type: ignore[index]
        out.append(
            {
                "kind": attempt.kind,
                "number": attempt.number,
                "version": version.version,
                "at": attempt.at,
                "actor": attempt.actor,
                "outcome": attempt.outcome,
                "failed": failed[:MAX_ITEMS],
                "changed": changed[:MAX_ITEMS],
            }
        )
    out.reverse()
    return out[:MAX_ATTEMPTS]


# ---- the read ----


async def _is_family(uow: TenantUnitOfWork, listing: Any) -> bool:
    return len(await uow.listing_items.for_listing(listing.id)) > 1


async def part_of_family_refused(uow: TenantUnitOfWork, listing: Any) -> bool:
    """A family (several items) the marketplace took only in part, now or at any send before it
    accepted the whole. Unless a later send can add a size (`registry.adds_sizes`), it is a change,
    and a change cannot make one the marketplace never made. Read from the submissions: the status
    sync puts an unseen size back to `processing`."""
    if not await _is_family(uow, listing):
        return False
    if listing.status_reason == "publish_partial":
        return True
    return listing.published_version_id is None and await uow.submissions.listing_has_outcome(
        listing.id, ("partially_accepted",)
    )


def _is_fix_job(job: Any) -> bool:
    return (
        job.kind == "listing_generate" and (job.payload_json or {}).get("trigger") == "resolution"
    )


async def _asked_action(
    uow: TenantUnitOfWork,
    listing: Any,
    rows: Sequence[Any],
    lanes: Mapping[uuid.UUID, tuple[Lane, Cause]],
    latest: Any,
) -> str | None:
    """`seller_action`, less a barcode the current version corrects and that is not sent yet, or
    one no version carries any more (`_barcode_kept`): a new version is then what goes on."""
    action = seller_action(rows, lanes)
    if action != "edit_identifier" or (
        latest is not None and latest.listing_version_id == listing.current_version_id
    ):
        return action
    version = await uow.listing_versions.current(listing)
    if version is None or not (
        "facts.identifier" in (version.changed_paths or ())
        or await _barcode_kept(uow, listing, rows)
    ):
        return action
    return seller_action([r for r in rows if ACTION_OF.get(r.error_code) != action], lanes)


async def _barcode_kept(uow: TenantUnitOfWork, listing: Any, rows: Sequence[Any]) -> bool:
    from app.services.listing_edit import about_barcode, keeps_its_barcode

    barcode = [r for r in rows if r.source in ADAPTER_SOURCES and about_barcode(r)]
    if not barcode:
        return False
    # an issue a read opened knows its item; of one a send opened the answers of the sends say which
    # sizes it is about. With neither it may be about any size
    verdicts = await uow.field_results.newest_on(listing.id, "facts.identifier")
    about = {sku for sku, status in verdicts.items() if status == "failed"}
    read = {getattr(r, "listing_item_id", None) for r in barcode}
    if read != {None} and (about or None not in read):
        items = await uow.listing_items.for_listing(listing.id)
        about |= {i.seller_sku for i in items if i.id in read}
    return await keeps_its_barcode(uow, listing, about or None)


async def _another_item(uow: TenantUnitOfWork, listing: Any) -> bool:
    """The listing's last publish job stopped at a SKU that may not be Kuinn's: it names the step
    in the seller's account, and waiting changes nothing."""
    job_id = await uow.listings.latest_job_id(listing.id, JobKind.LISTING_PUBLISH)
    job = None if job_id is None else await uow.job_runs.get_by_id(job_id)
    return job is not None and job.error_code == ErrorCode.SKU_CONFLICT.value


async def build(uow: TenantUnitOfWork, listing: Any) -> dict[str, Any]:
    """The `ResolutionOut` fields of one listing (the caller checked it exists)."""
    from app.services.listings import remote_check

    jobs = await uow.resolution.read_jobs(listing.id)
    submissions, more = await uow.submissions.page(listing.id, after=None, limit=MAX_ATTEMPTS)
    total = await uow.submissions.count_for(listing.id) if more else None
    issues = await uow.resolution.issues_for(listing.id)
    repairs = await uow.resolution.repairs_for(listing.id)
    tasks = await uow.resolution.linked_tasks(listing.id)
    versions = await uow.resolution.versions_of(listing.id)
    cycles = await uow.resolution.cycles_since_human(listing.id)
    kinds = {t.task_id: t.kind for t in tasks}
    lanes = labels(
        issues,
        repaired={r.source_issue_id for r in repairs if r.source_issue_id is not None},
        task_kinds=kinds,
        critical_keys=await uow.product_facts.critical_keys(),
        fixing=fix_lanes(jobs),
        recategorizable=await recategorizable_listings(uow, issues),
        locked={listing.id: frozenset(getattr(listing, "locked_paths", None) or ())},
        held=await suggested_issues(uow, listing, issues, repairs, jobs),
    )
    live_tasks = {t.task_id: t.kind for t in tasks if t.status in LIVE_TASK}
    open_errors = blocking_errors(issues)
    open_ids = {i.id for i in open_errors}
    closed_asks = [
        t.has_value
        for t in tasks
        if t.issue_id in open_ids and t.kind in SELLER_TASKS and t.status in ANSWERED
    ]
    fix_job_ids = {j.id for j in jobs if _is_fix_job(j)}
    current = versions.get(listing.current_version_id) if listing.current_version_id else None
    latest = submissions[0] if submissions else None
    adds = adds_sizes(listing.marketplace) and await _is_family(uow, listing)
    items = await uow.listing_items.for_listing(listing.id) if open_errors else []
    facts = ReadFacts(
        status=listing.status,
        status_reason=listing.status_reason,
        remote_check_status=getattr(listing, "remote_check_status", None),
        live_preview=any(
            j.status in LIVE_JOB
            and j.kind == "listing_status_sync"
            and (j.payload_json or {}).get("op") == "preview"
            for j in jobs
        ),
        live_status_sync=any(
            j.status in LIVE_JOB and j.kind == "listing_status_sync" for j in jobs
        ),
        live_fix_job=any(j.status in LIVE_JOB for j in jobs if j.id in fix_job_ids),
        latest_submission=(
            None
            # the send of an older version says nothing of the one the seller works on now
            if latest is None or latest.listing_version_id != listing.current_version_id
            else (latest.actor_type, latest.outcome)
        ),
        cycles=cycles,
        open_blocking=bool(open_errors),
        marketplace_tasks=tuple(
            sorted(t for t, k in live_tasks.items() if k == "permission_decision")
        ),
        seller_tasks=tuple(sorted(t for t, k in live_tasks.items() if k in SELLER_TASKS)),
        fix_ready=(
            current is not None
            and current.job_id in fix_job_ids
            and listing.approved_version_id != listing.current_version_id
        ),
        waiting_repairs=tuple(
            i.field_path for i in open_errors if lanes.get(i.id, ("",))[0] == "auto_repair"
        ),
        other_errors=any(lanes.get(i.id, ("",))[0] != "auto_repair" for i in open_errors),
        seller_action=await _asked_action(uow, listing, open_errors, lanes, latest),
        answer_ready=(
            current is not None
            and current.origin == "edit"
            and current.job_id is None
            and listing.approved_version_id != listing.current_version_id
            and listing.status in ("validated", "needs_review")
            and latest is not None
            and latest.listing_version_id != listing.current_version_id
            and (
                latest.outcome in ("rejected", "error")
                or (adds and latest.outcome == "partially_accepted")
            )
        ),
        approved_before=(
            current is not None
            and current.approved_at is not None
            and listing.approved_version_id != listing.current_version_id
            and listing.status in ("validated", "needs_review")
        ),
        partly_sent=(
            listing.status == "failed"
            and latest is not None
            and not report_retryable(latest.error_report_json)
            and not (adds and latest.outcome == "pending")
            and await part_of_family_refused(uow, listing)
        ),
        send_waits=(
            adds
            and listing.status == "failed"
            and latest is not None
            and latest.outcome == "pending"
            and latest.attempt < MAX_SENDS
            and latest.listing_version_id == listing.approved_version_id
            and not await _another_item(uow, listing)
        ),
        last_send_closed=(
            adds
            and (listing.status, listing.status_reason) == ("blocked", "publish_attempts_exhausted")
        ),
        last_send_refused=latest is not None and not report_retryable(latest.error_report_json),
        last_send_open=(
            adds
            and listing.status == "failed"
            and latest is not None
            and latest.outcome == "pending"
            and latest.attempt >= MAX_SENDS
            and latest.listing_version_id == listing.approved_version_id
        ),
        adds_sizes=adds,
        barcode_kept=await _barcode_kept(uow, listing, open_errors),
        main_refused=adds and bool(open_errors) and only_parent_refused(listing, items),
        stopped=bool(open_errors) and stopped(listing, items),
        unconfirmed_by=(
            listing.marketplace.capitalize()
            if listing.status == "published"
            and listing.marketplace_state in WAITING
            and listing.sync_poll_count >= MAX_POLLS
            else None
        ),
        only_skipped=bool(closed_asks) and not any(closed_asks),
    )
    state = state_of(facts)
    return {
        "state": state,
        "cycles_used": min(cycles, MAX_CYCLES),
        "remote_check": remote_check(listing),
        "attempts": attempts(
            jobs=jobs,
            submissions=submissions,
            issues=issues,
            repairs=repairs,
            tasks=tasks,
            versions=versions,
            lanes=lanes,
            total_submissions=total,
        ),
        "next_step": next_step(state, facts),
    }


async def resolution_for(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError("listing_id")
        return await build(uow, listing)
