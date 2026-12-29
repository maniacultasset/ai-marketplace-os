"""The photo check before a product is saved, the job body: `run_photo_draft(ctx)`.

An `image_compliance` job about a `photo_match` whose payload names `photo_draft` with the photo's
storage key and the details typed so far (`app.services.photo_draft`; `app.workers.image_jobs`
dispatches). It asks the question of `app.workers.photo_match` about a photo no product has yet, and
its answer is the job's `result_json`: `{status, sha256, photo_match}`. It writes no product and no
image, and keeps no copy of the photo: the save's own checks make those.

1. The key must parse as an image key under this job's tenant, else the job fails and the object is
   never read.
2. Switched off, no vision model, no `photo_match` in the installed pipeline, or a refused
   reservation: `unavailable`, no call. So is a photo a product has by now: the product's own
   check was queued by the save, and answers from there.
3. The photo as uploaded, at most 10 MiB, then its vision copy from the killable derive child, in
   memory. One that is gone or that nobody can decode is `failed`, with no call.
4. Reserve the check, then one seam call under a hard deadline. The wire `product_id` is the job
   id (the pipeline only echoes it); the stored record carries no product. A call that breaks or
   times out fails the job and is not tried again: it may be paid already, and the product's own
   check asks after the save.
5. The answer is checked, its records are stored first (invariant 7), and the verdict is stored
   beside the sha256 of the photo as uploaded, which the product's image row will carry too.

Log lines carry ids, the verdict and the scores only.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ImageSlot
from mkos_schemas.jobs import ContextImage

from app.adapters.storage import (
    StorageNotFound,
    StorageObjectTooLarge,
    StorageUnavailable,
    get_storage,
    images_bucket,
)
from app.core.logging import get_logger
from app.core.run_tags import HELPER_FEATURE
from app.repositories.uow import tenant_uow
from app.services import image_runner
from app.services.image_keys import parse_image_key
from app.services.images import MAX_IMAGE_BYTES
from app.services.photo_draft import asked_of, asked_type
from app.services.run_tagging import tag_records
from app.workers.errors import RetryableJobError
from app.workers.photo_match import ask_model, checked_answer, failed_job, stored_value
from app.workers.photo_match_seam import PhotoMatchRequest
from app.workers.registry import JobContext, Outcome

__all__ = ["run_photo_draft"]

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class _Ask:
    """What the form asked, and when this attempt began. `product_id`: a draft has none."""

    image_id: UUID
    storage_key: str
    title: str
    category: str
    colour: str | None
    claim_started_at: datetime
    product_id: UUID | None = None


def _answer(status: str, **extra: Any) -> Outcome:
    return Outcome("succeeded", {"status": status, **extra}, zero_reservation=True)


async def _read(ctx: JobContext) -> _Ask | None:
    """What was asked, or None when a product has the photo by now."""
    asked = asked_of(ctx.payload) or {}
    fields = {name: asked.get(name) for name in ("storage_key", "title")}
    fields["category"] = asked_type(asked)
    colour = asked.get("colour")  # none known: the product alone is judged
    parsed = parse_image_key(str(fields["storage_key"]))
    if parsed is None or parsed.tenant_id != ctx.tenant_id:
        raise failed_job("the photo check has no key of its own tenant", ctx)
    if not all(isinstance(value, str) and value for value in fields.values()):
        raise failed_job("the photo check has no details", ctx)
    async with tenant_uow(ctx.tenant_id) as uow:
        if await uow.images.registered_keys([str(fields["storage_key"])]):
            return None
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
    return _Ask(
        image_id=parsed.image_id,
        claim_started_at=(job.started_at if job else None) or datetime.now(UTC),
        storage_key=str(fields["storage_key"]),
        title=str(fields["title"]),
        category=str(fields["category"]),
        colour=str(colour) if colour else None,
    )


async def _photo(ask: _Ask) -> tuple[ContextImage, str] | None:
    """The photo as the model reads it and the sha256 of the upload; None when there is none."""
    try:
        data = await get_storage().get(images_bucket(), ask.storage_key, max_bytes=MAX_IMAGE_BYTES)
    except (StorageNotFound, StorageObjectTooLarge, StorageUnavailable):
        return None
    try:
        derived = await image_runner.run_derive_isolated(data, image_id=ask.image_id)
    except RetryableJobError:
        return None
    if derived is None:
        return None
    image = ContextImage(
        image_id=ask.image_id,
        slot=ImageSlot.MAIN,
        width=derived.vision_w,
        height=derived.vision_h,
        data_b64=base64.b64encode(derived.vision).decode("ascii"),
    )
    return image, hashlib.sha256(data).hexdigest()


async def run_photo_draft(ctx: JobContext) -> Outcome:
    from app.core.config import get_settings
    from app.services.pipeline_deps import SeamPortError, photo_facts_read_credentials
    from app.workers.budget import PHOTO_MATCH_RESERVATION_USD, BudgetRefused, reserve

    job_id = ctx.job_run_id
    ask = await _read(ctx)
    settings = get_settings()
    if ask is None or not settings.photo_match_enabled:
        return _answer("unavailable")
    try:
        credentials = photo_facts_read_credentials(settings)  # the vision route
    except SeamPortError:
        return _answer("unavailable")
    photo = await _photo(ask)
    if photo is None:
        log.info("photo_draft.not_read", job_run_id=str(job_id))
        return _answer("failed")
    image, sha = photo
    try:
        reserved = await reserve(
            ctx.tenant_id, job_id, ctx.attempt, amount=PHOTO_MATCH_RESERVATION_USD
        )
    except BudgetRefused as refused:
        log.info("photo_draft.budget", job_run_id=str(job_id), scope=refused.scope)
        return _answer("unavailable")
    if not reserved:  # the fence moved: a newer attempt owns the row
        raise failed_job("the photo check lost its claim", ctx)
    request = PhotoMatchRequest(
        tenant_id=ctx.tenant_id,
        product_id=job_id,
        job_id=job_id,
        request_id=ctx.request_id,
        image=image,
        title=ask.title,
        category=ask.category,
        colour=ask.colour,
    )
    try:
        result = await ask_model(request, credentials)
    except Exception as error:  # a timeout or a pipeline bug: never paid for a second time here
        log.info("photo_draft.seam_failed", job_run_id=str(job_id), error=type(error).__name__)
        raise failed_job("the photo check gave no answer", ctx, ErrorCode.JOB_TIMEOUT) from None
    if result is None:  # the installed pipeline has no photo_match: no call was made
        return _answer("unavailable")
    checked = checked_answer(ctx, ask, result)
    if isinstance(checked, str):
        log.info("photo_draft.untrusted", job_run_id=str(job_id), check=checked)
        raise failed_job("the photo check's answer was not trusted", ctx)
    async with tenant_uow(ctx.tenant_id) as uow:  # invariant 7: the records first
        for record in await tag_records(
            uow, checked.agent_runs, feature=HELPER_FEATURE["photo_match"]
        ):
            await uow.agent_runs.insert(record)
    value = stored_value(checked, ask, datetime.now(UTC))
    log.info(
        "photo_draft.checked",
        job_run_id=str(job_id),
        verdict=value["status"],
        product_match=checked.product_match,
        colour_match=checked.colour_match,
    )
    if value["status"] == "failed":
        return _answer("failed")
    return _answer("checked", sha256=sha, photo_match=value)
