"""The photo check before a product is saved: the photo match (`app.services.photo_match`) asked by
the add form, once the Front photo is up and the name and the type are filled.

`POST /catalog/photo-checks` checks one uploaded photo against the name, type and colour typed so
far; `GET /catalog/photo-checks/{check_id}` reads the answer. The colour is worked out as for a
saved product (`colour_to_check`): with none chosen, the one the name says; with none there
either, only the product is judged. It writes no product and no image: the seller answers on the
form. The ask follows the category suggestion (`category_draft`):

1. The storage key names the caller's own tenant, else 404, as a key with no object.
2. A completed replay of the Idempotency-Key answers its stored status and body; another body under
   the key is 409 `IDEMPOTENCY_KEY_REUSED`.
3. While `PHOTO_MATCH_ENABLED` is off, or once the photo belongs to a product, it answers 200
   `unavailable`: no job, no spend. The product's own check answers from there.
4. The same photo, colour and type answer the earlier check: 202 while it runs, 200 with its
   answer. The key takes one upload only, so it always names the same pixels. A new name asks
   again only while the question about the product is open (`photo_match.renamed`).
5. The object exists, is at most 10 MiB and can still be registered (`images.py`'s own limits).
6. The SI10 admission: AI paused is 503 with the pause's code, a daily cap 429 `BUDGET_EXCEEDED`.
7. At most `FORM_LIMIT` checks for one form and `TENANT_LIMIT` for one brand in 24 hours; past
   either it answers 200 `unavailable`. Counted under the tenant's image-job lock.
8. Else one `image_compliance` job about a `photo_match` (the entity type exists, so no migration)
   on the photo's own image id, with the payload key `photo_draft`. `app.workers.photo_draft` runs
   it; its answer is the job's `result_json`.

Paid once: the save registers the photo under the same image id, so the product's own check looks
the answer up by it (`drafted_answer`) and stores it on the image instead of asking the model again,
when it is about the same pixels, colour and type. A draft check still queued when the product is
saved ends with no call. A photo the seller kept on the form is noted on the image by the create
(`keep_note`), and stays kept when the answer moves.

A keep is of one colour and type. One given while no colour was known answered the question about
the product alone, so it also stands for a colour chosen later, while that colour is not in
question itself (`keep_counts`): a stored match has one keep for both, and a keep of the product
must not hide a colour nobody answered for.

The type is the category, or the seller's own words in the general one (`type_to_check`): "other
clothing" names nothing a photo could be compared with.

The jobs are the tenant's own rows: another tenant's check, and any other job, read as missing
(404). Log lines carry ids and statuses only.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.adapters.storage import get_storage, images_bucket
from app.core.config import get_settings
from app.core.errors import InputError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.budget import admit, refuse
from app.services.category_suggest import peek_replay
from app.services.idempotency import idempotent
from app.services.image_keys import parse_image_key
from app.services.images import MAX_IMAGE_BYTES, REGISTER_WINDOW, ImageTooLargeError
from app.services.photo_match import (
    ASKS,
    MISMATCH_BELOW,
    colour_to_check,
    fold_colour,
    question_for,
    read_state,
    renamed,
    state_fields,
    title_mark,
    title_read,
    type_to_check,
)
from app.workers.budget import PHOTO_MATCH_RESERVATION_USD
from app.workers.policy import PHOTO_DRAFT_PAYLOAD as DRAFT_KEY
from app.workers.policy import PHOTO_MATCH_ENTITY, lock_for

__all__ = [
    "DRAFT_KEY",
    "FORM_LIMIT",
    "KEEP_KEY",
    "TENANT_LIMIT",
    "DraftCheck",
    "answer_from_job",
    "asked_of",
    "asked_type",
    "draft_payload",
    "drafted_answer",
    "keep_counts",
    "keep_note",
    "kept_on_the_form",
    "read_draft_check",
    "request_draft_check",
    "still_answers",
    "verdict_of",
]

log = get_logger(__name__)
METHOD: Final = "POST"
LIVE: Final = frozenset({"queued", "running"})
VERDICTS: Final = frozenset({"match", "mismatch", "unsure"})
# About Rs 0.10 a check: a photo, a colour and a type corrected twice each still fit in one form.
FORM_LIMIT: Final = 6
TENANT_LIMIT: Final = 100
TENANT_WINDOW: Final = timedelta(hours=24)
# How many of one photo's checks are looked at: more than one form can ask.
LOOK_BACK: Final = 20
# The image metadata key of a keep given on the form, until its answer moves (`keep_note`).
KEEP_KEY: Final = "photo_match_keep"
# A finished check: its job, what it asked, and its verdict fields.
type Answered = tuple[Any, dict[str, Any], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class DraftCheck:
    """What the form asks about (the request body)."""

    form_id: uuid.UUID
    storage_key: str
    title: str
    category: str
    colour: str | None = None
    # the seller's own words, a slug: what the photo is checked to be in the general category
    product_type: str | None = None


# ---- pure ----


def draft_payload(draft: DraftCheck) -> dict[str, Any]:
    """What the job stores of the ask: the photo's key, and the details as the check reads them
    (the colour the saved product would be checked against, null when none is known; the own words
    only where they are the type)."""
    own = type_to_check(draft.category, draft.product_type) != draft.category
    return {
        "form_id": str(draft.form_id),
        "storage_key": draft.storage_key,
        "title": title_read(draft.title),
        "category": draft.category,
        "colour": colour_to_check({"color": {"value": draft.colour}}, draft.title),
    } | ({"product_type": draft.product_type} if own else {})


def asked_of(payload: Any) -> dict[str, Any] | None:
    """The stored ask of a draft check's job payload; None for any other job's."""
    asked = payload.get(DRAFT_KEY) if isinstance(payload, Mapping) else None
    return dict(asked) if isinstance(asked, Mapping) else None


def asked_type(asked: Mapping[str, Any]) -> str | None:
    """The type a stored ask is about (`photo_match.type_to_check`)."""
    return type_to_check(asked.get("category"), asked.get("product_type"))


def _same_details(asked: Mapping[str, Any], colour: str | None, kind: str | None) -> bool:
    return fold_colour(asked.get("colour")) == fold_colour(colour) and asked_type(asked) == kind


def _keep_fits(asked: Mapping[str, Any], colour: str | None, kind: str | None) -> bool:
    """Whether a keep of the check that `asked` can be one of these details: the same ones, or no
    colour was known then."""
    return _same_details(asked, colour, kind) or _same_details(asked, None, kind)


def keep_counts(
    asked: Mapping[str, Any],
    verdict: Mapping[str, Any],
    *,
    colour: str | None,
    kind: str | None,
) -> bool:
    """Whether the seller's keep of the check that `asked` answers the question of `verdict`, a
    check of the same photo in this colour and type (module docstring)."""
    if _same_details(asked, colour, kind):
        return True
    product, seen = verdict.get("product_match"), verdict.get("colour_match")
    return (
        _keep_fits(asked, colour, kind)
        and product is not None
        and product < MISMATCH_BELOW
        and (seen is None or seen >= MISMATCH_BELOW)
    )


def still_answers(
    asked: Mapping[str, Any],
    verdict: Mapping[str, Any],
    *,
    colour: str | None,
    category: str | None,
    title: str,
) -> bool:
    """Whether a finished check of the same photo answers for these details too (module docstring,
    4). `category`: the type, as `type_to_check` gives it."""
    if not _same_details(asked, colour, category):
        return False
    read = {**verdict, "title": title_mark(str(asked.get("title") or ""))}
    return not renamed(read, title_mark(title), title_changed=False)


def verdict_of(status: str, result: Any) -> tuple[str, dict[str, Any]] | None:
    """The hash of the photo as uploaded and the verdict fields a finished check stored, or None
    when it has no answer."""
    if status != "succeeded" or not isinstance(result, Mapping):
        return None
    sha, verdict = result.get("sha256"), result.get("photo_match")
    if not isinstance(sha, str) or not isinstance(verdict, Mapping):
        return None
    return (sha, dict(verdict)) if verdict.get("status") in VERDICTS else None


def _body(
    status: str, check_id: uuid.UUID | None = None, match: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "check_id": None if check_id is None else str(check_id),
        "status": status,
        "photo_match": match,
    }


def answer_from_job(
    job_id: uuid.UUID, status: str, asked: Mapping[str, Any], result: Any
) -> dict[str, Any]:
    """The read's body (pure): a check with no verdict never names one."""
    if status in LIVE:
        return _body("queued", job_id)
    found = verdict_of(status, result)
    if found is None:
        off = isinstance(result, Mapping) and result.get("status") == "unavailable"
        return _body("unavailable" if status == "succeeded" and off else "failed", job_id)
    sha, verdict = found
    state = read_state(
        {**verdict, "colour": asked.get("colour"), "source_hash": sha},
        clean_hash=sha,
        now=datetime.now(UTC),
    )
    if state is None:
        return _body("failed", job_id)
    fields = state_fields(state)
    if state.checked_at is not None:
        fields["checked_at"] = state.checked_at.isoformat()
    return _body("checked", job_id, fields)


# ---- the ask and the read ----


async def _earlier(
    uow: TenantUnitOfWork, image_id: uuid.UUID, draft: DraftCheck, colour: str | None
) -> tuple[int, dict[str, Any]] | None:
    """The newest check of this photo that answers these details (202 while it runs, else 200),
    or None. One that failed is asked again. `colour`: the one the draft is checked against."""
    kind = type_to_check(draft.category, draft.product_type)
    for job in await uow.job_runs.with_payload(
        PHOTO_MATCH_ENTITY, image_id, DRAFT_KEY, limit=LOOK_BACK
    ):
        asked = asked_of(job.payload_json)
        if asked is None or not _same_details(asked, colour, kind):
            continue
        if job.status in LIVE:
            return 202, _body("queued", job.id)
        found = verdict_of(job.status, job.result_json)
        if found is not None and still_answers(
            asked, found[1], colour=colour, category=kind, title=draft.title
        ):
            return 200, answer_from_job(job.id, job.status, asked, job.result_json)
    return None


async def _over_limit(uow: TenantUnitOfWork, form_id: uuid.UUID, now: datetime) -> str | None:
    ours = await uow.job_runs.count_with_payload(
        PHOTO_MATCH_ENTITY, DRAFT_KEY, since=now - TENANT_WINDOW
    )
    if ours >= TENANT_LIMIT:
        return "brand"
    mine = await uow.job_runs.count_with_payload(
        PHOTO_MATCH_ENTITY, DRAFT_KEY, where=("form_id", str(form_id))
    )
    return "form" if mine >= FORM_LIMIT else None


async def _check_object(storage_key: str, now: datetime) -> None:
    head = await get_storage().head(images_bucket(), storage_key)
    if head is None:
        raise NotFoundError("storage_key")
    if head.size > MAX_IMAGE_BYTES:
        raise ImageTooLargeError("image")
    if head.last_modified < now - REGISTER_WINDOW:
        raise InputError(ErrorCode.VALIDATION_FAILED, "storage_key")


async def request_draft_check(
    principal: Principal, idem_key: str, path: str, draft: DraftCheck
) -> tuple[int, dict[str, Any]]:
    tenant = principal.tenant_id
    parsed = parse_image_key(draft.storage_key)
    if parsed is None:
        raise InputError(ErrorCode.VALIDATION_FAILED, "storage_key")
    if parsed.tenant_id != tenant:
        raise NotFoundError("storage_key")  # the same bytes as a key with no object
    image_id = parsed.image_id
    asked = draft_payload(draft)
    payload = json.dumps(asked, sort_keys=True, ensure_ascii=False).encode()
    replay = await peek_replay(principal, idem_key, path, payload)
    if replay is not None:
        return replay
    if not get_settings().photo_match_enabled:
        log.info("photo_draft.disabled", tenant_id=str(tenant))
        return 200, _body("unavailable")
    now = datetime.now(UTC)
    async with tenant_uow(tenant, user_id=principal.user_id) as uow:
        if await uow.images.registered_keys([draft.storage_key]):
            return 200, _body("unavailable")
        fast = await _earlier(uow, image_id, draft, asked["colour"])
    if fast is not None:
        log.info("photo_draft.reused", tenant_id=str(tenant), job_id=fast[1]["check_id"])
        return fast
    await _check_object(draft.storage_key, now)
    refuse(await admit(tenant, now, amount=PHOTO_MATCH_RESERVATION_USD), now)

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, tenant)
        await uow.images.lock_tenant_image_jobs()
        again = await _earlier(uow, image_id, draft, asked["colour"])
        if again is not None:
            return again
        over = await _over_limit(uow, draft.form_id, now)
        if over is not None:
            log.info("photo_draft.over_limit", tenant_id=str(tenant), scope=over)
            return 200, _body("unavailable")
        enqueued = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.IMAGE_COMPLIANCE,
                entity_type=PHOTO_MATCH_ENTITY,
                entity_id=image_id,
                created_by=principal.user_id,
                payload={DRAFT_KEY: asked},
                lock=lock_for(JobKind.IMAGE_COMPLIANCE, PHOTO_MATCH_ENTITY, tenant),
            )
        )
        return 202, _body("queued", enqueued.job.id)

    status, body = await idempotent(principal, idem_key, METHOD, path, payload, handler)
    log.info(
        "photo_draft.requested",
        tenant_id=str(tenant),
        job_id=body.get("check_id"),
        status=body.get("status"),
    )
    return status, body


async def read_draft_check(principal: Principal, check_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        job = await uow.job_runs.get_by_id(check_id)
        asked = asked_of(job.payload_json) if job is not None else None
        if job is None or job.entity_type != PHOTO_MATCH_ENTITY or asked is None:
            raise NotFoundError("check_id")
        return answer_from_job(job.id, job.status, asked, job.result_json)


# ---- the save ----


async def keep_note(
    uow: TenantUnitOfWork,
    principal: Principal,
    check_id: uuid.UUID,
    *,
    image_id: uuid.UUID,
    colour: str | None,
    category: str | None,
) -> dict[str, Any] | None:
    """What the create stores on its Front when the seller kept the photo on the form: which
    check asked, who kept it and when. None, and the save goes on, unless `check_id` is this
    tenant's own check of this photo and type, in this colour or before one was known, and it
    asked. Audited as the keep of a saved photo is (`photo_match.keep_photo`)."""
    job = await uow.job_runs.get_by_id(check_id)
    asked = asked_of(job.payload_json) if job is not None else None
    found = verdict_of(job.status, job.result_json) if job is not None else None
    if (
        job is None
        or asked is None
        or found is None
        or job.entity_id != image_id
        or found[1]["status"] not in ASKS
        or not _keep_fits(asked, colour, category)
    ):
        log.info("photo_draft.keep_not_taken", image_id=str(image_id))
        return None
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action="image.photo_match_kept",
        entity_type="image",
        entity_id=image_id,
        reason=f"photo match {found[1]['status']}",
    )
    return {
        "check_id": str(check_id),
        "kept_by": str(principal.user_id),
        "kept_at": datetime.now(UTC).isoformat(),
    }


async def _answers(uow: TenantUnitOfWork, image: Any) -> list[Answered]:
    """The finished checks of this image row's pixels, newest first."""
    answers: list[Answered] = []
    for job in await uow.job_runs.with_payload(
        PHOTO_MATCH_ENTITY, image.id, DRAFT_KEY, limit=LOOK_BACK
    ):
        asked, found = asked_of(job.payload_json), verdict_of(job.status, job.result_json)
        if asked is not None and found is not None and found[0] == image.content_hash:
            answers.append((job, asked, found[1]))
    return answers


def _keep_of(
    image: Any,
    answers: list[Answered],
    verdict: Mapping[str, Any],
    colour: str | None,
    kind: str | None,
) -> dict[str, Any]:
    """`kept_by` and `kept_at` when the keep given on the form answers this verdict, else {}."""
    note = (image.metadata_ or {}).get(KEEP_KEY)
    if not isinstance(note, Mapping) or verdict.get("status") not in ASKS:
        return {}
    kept = next((asked for job, asked, _ in answers if str(job.id) == note.get("check_id")), None)
    if kept is None or not keep_counts(kept, verdict, colour=colour, kind=kind):
        return {}
    return {"kept_by": note.get("kept_by"), "kept_at": note.get("kept_at")}


async def kept_on_the_form(
    uow: TenantUnitOfWork,
    image: Any,
    verdict: Mapping[str, Any],
    *,
    colour: str | None,
    kind: str | None,
) -> dict[str, Any]:
    """`_keep_of` for the saved product's own check: the one the form asked last had no answer."""
    if image.colourway_id is not None or KEEP_KEY not in (image.metadata_ or {}):
        return {}
    return _keep_of(image, await _answers(uow, image), verdict, colour, kind)


async def drafted_answer(
    uow: TenantUnitOfWork,
    image: Any,
    product: Any,
    colours: tuple[str | None, str | None],
    kind: str | None,
) -> dict[str, Any] | None:
    """The answer a check before the save gave about this image row and this product, as the fields
    of `metadata.photo_match` (without its key, hash and colour); None when there is none.
    `colours`: the colour the photo is checked against today, and the older rule's (none there is
    no answer about today's). `kind`: the product's type. The newest answer counts; the seller's
    keep of any check of this photo stands for a later one that asks nothing new
    (`keep_counts`)."""
    answers = await _answers(uow, image)
    today = {colours[0], colours[1] or colours[0]}
    for job, asked, verdict in answers:
        verdict |= _keep_of(image, answers, verdict, asked.get("colour"), asked_type(asked))
        if not any(
            still_answers(asked, verdict, colour=colour, category=kind, title=product.title)
            for colour in today
        ):
            continue
        asks = verdict["status"] in ASKS
        return verdict | {
            "question": question_for(colours[0], product.title) if asks else None,
            "category": kind,
            "title": title_mark(str(asked.get("title") or "")),
            "job_id": str(job.id),
            "queued_at": job.queued_at.isoformat(),
        }
    return None
