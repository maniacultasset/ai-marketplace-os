"""The `image_compliance` job body (S17b T7; PLAN D5, D6; DATABASE.md:484).

`run_image_compliance(ctx)`:

1. A short unit of work: the live image row (gone → `succeeded` with `skipped: image_gone`),
   its product's category, and per marketplace the resolved `images` rules (`load_rules`;
   `RuleLoadError` → `failed`).
2. The row's key must parse as an image key under this job's tenant, else `failed` and the
   object is never read (a key outside the tenant prefix: S13 L8).
3. The object, with no transaction open, capped at `MAX_IMAGE_BYTES`. A transport failure is
   retried (then `dead_letter`, the row stays `pending`); a missing or oversized object fails.
4. The checks in the killable child (`image_runner`): a hostile image is a CORRUPT report,
   never a retry; a misconfigured rule fails the job.
5. SI1 T16 (CP17): when the checks could decode the image (meta present), the derive child
   makes the `clean` and `vision` copies; with no transaction open they are PUT to the private
   images bucket under the derived keys (`StorageUnavailable` → retry, the row stays
   `pending`). A derive failure leaves the report as it is and stores no derivative.
6. Another short unit of work: one UPDATE writes the reports, the worst-of status, the meta
   columns, `content_hash` = sha256 of the bytes read and the clean copy's hash and type.
7. V1.1: when the clean copy was stored, `queue_photo_match` (its own short unit of work) may
   queue the photo's match against its product and colour (a product photo, whether it passed or
   failed the image rules, switch on), and then `queue_photo_read` (another) the product's photo
   read on upload (a front, back or close-up photo, switch on). The match goes first, so the
   read knows a photo of another product and fills nothing from it.

No model client and no `agent_runs` row (invariant 7). Logs carry ids and the status only.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ADAPTER_MARKETPLACES, ImageSlot, JobKind, Marketplace
from mkos_schemas.rules import Rule

from app.adapters.storage import (
    StorageNotFound,
    StorageObjectTooLarge,
    StorageUnavailable,
    get_storage,
    images_bucket,
)
from app.core.config import get_settings
from app.core.logging import get_logger
from app.repositories.images import CleanMeta
from app.repositories.uow import tenant_uow
from app.services import image_runner
from app.services.category_gate import rules_category
from app.services.image_keys import CLEAN_NAMES, derived_key, parse_image_key
from app.services.photo_match import queue_photo_match
from app.services.photo_read_upload import queue_photo_read
from app.services.rules_loader import RuleLoadError, load_rules
from app.workers.errors import JobFailed, RetryableJobError, system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)
MAX_IMAGE_BYTES: Final = 10_485_760


def _failed(message: str, ctx: JobContext) -> JobFailed:
    return JobFailed(
        system_report(
            ErrorCode.INTERNAL_ERROR,
            message,
            attempt=ctx.attempt,
            max_attempts=POLICIES[JobKind.IMAGE_COMPLIANCE].max_attempts,
            request_id=ctx.request_id,
        )
    )


def _image_id(ctx: JobContext) -> UUID:
    try:
        return UUID(str(ctx.payload["image_id"]))
    except (KeyError, ValueError):
        raise _failed("the image job has no image id", ctx) from None


async def run_image_compliance(ctx: JobContext) -> Outcome:
    image_id = _image_id(ctx)
    rules: dict[Marketplace, list[Rule]] = {}
    async with tenant_uow(ctx.tenant_id) as uow:
        row = await uow.images.get_live(image_id)
        product = None if row is None else await uow.products.get_by_id(row.product_id)
        if row is None or product is None:
            return Outcome("succeeded", {"skipped": "image_gone", "image_id": str(image_id)})
        key, slot = row.storage_key, ImageSlot(row.slot)
        for market in ADAPTER_MARKETPLACES:
            try:
                loaded = await load_rules(
                    uow,
                    tenant_id=ctx.tenant_id,
                    marketplace=market,
                    category=rules_category(product.category),
                )
            except RuleLoadError:
                raise _failed("the image rules cannot be loaded", ctx) from None
            rules[market] = [r for r in loaded.ruleset.rules if r.field == "images"]

    parsed = parse_image_key(key)
    if parsed is None or parsed.tenant_id != ctx.tenant_id:
        raise _failed("image key outside the tenant prefix", ctx)

    try:
        data = await get_storage().get(images_bucket(), key, max_bytes=MAX_IMAGE_BYTES)
    except StorageUnavailable:
        raise RetryableJobError(ErrorCode.INTERNAL_ERROR) from None
    except StorageNotFound:
        raise _failed("the image object is missing", ctx) from None
    except StorageObjectTooLarge:
        raise _failed("the image object is over the size cap", ctx) from None

    outcome = await image_runner.run_checks_isolated(
        data,
        image_id=image_id,
        slot=slot,
        rules=rules,
        now=datetime.now(UTC),
        photo_qa=get_settings().photo_qa_enabled,  # SI14 (AI-43): warnings only
    )

    clean = None
    if outcome.meta is not None:  # a CORRUPT report has no meta: nothing to derive from
        derived = await image_runner.run_derive_isolated(data, image_id=image_id)
        if derived is not None:
            clean_key = derived_key(
                ctx.tenant_id, parsed.product_id, image_id, CLEAN_NAMES[derived.clean_mime]
            )
            vision_key = derived_key(ctx.tenant_id, parsed.product_id, image_id, "vision.jpg")
            try:
                await get_storage().put(
                    images_bucket(), clean_key, derived.clean, derived.clean_mime
                )
                await get_storage().put(images_bucket(), vision_key, derived.vision, "image/jpeg")
            except StorageUnavailable:
                raise RetryableJobError(ErrorCode.INTERNAL_ERROR) from None
            clean = CleanMeta(
                content_hash=hashlib.sha256(derived.clean).hexdigest(),
                mime_type=derived.clean_mime,
                vision_w=derived.vision_w,
                vision_h=derived.vision_h,
                border=derived.border,
            )

    async with tenant_uow(ctx.tenant_id) as uow:
        status = await uow.images.write_report(
            image_id,
            reports=outcome.reports,
            meta=outcome.meta,
            content_hash=hashlib.sha256(data).hexdigest(),
            clean=clean,
            slot=slot,  # V1.1 (feedback 7): a photo moved meanwhile is the move's re-check's
        )
    if status is None:
        return Outcome("succeeded", {"skipped": "image_gone", "image_id": str(image_id)})
    log.info("image.checked", image_id=str(image_id), compliance_status=status)
    result: dict[str, Any] = {"image_id": str(image_id), "compliance_status": status}
    if clean is not None:
        # V1.1: does the photo show this product in its colour, whatever its image rules said
        try:
            async with tenant_uow(ctx.tenant_id) as uow:
                match_job = await queue_photo_match(uow, image_id)
        except Exception as error:
            # The photo check is stored; a failed queue never fails it. The photo is then
            # simply not matched (the approval gate judges only a stored verdict).
            log.warning(
                "photo_match.queue_failed", image_id=str(image_id), error=type(error).__name__
            )
            match_job = None
        if match_job is not None:
            result["photo_match_job_id"] = str(match_job)
        # a front, back or close-up photo queues its product's read
        try:
            async with tenant_uow(ctx.tenant_id) as uow:
                read_job = await queue_photo_read(uow, image_id)
        except Exception as error:
            # The photo check is stored; a failed queue never fails it. Generation still reads
            # the photos, so nothing is lost but the early read.
            log.warning(
                "photo_read.queue_failed", image_id=str(image_id), error=type(error).__name__
            )
            read_job = None
        if read_job is not None:
            result["photo_read_job_id"] = str(read_job)
    return Outcome("succeeded", result)
