"""The generation's last look at the Front photo before anything is spent.

A request refuses an open clash (`app.services.photo_match.refuse_open_clash`), but the check may
still be running then, or the photo or the details may change before the worker starts. So a whole
or a section generation calls `clash_after_wait(ctx)` before it reserves any budget:

- an open clash (`front_look`): True. The job ends with nothing written and nothing spent, and the
  listing may be asked for again once the seller has answered. A clash is looked at twice: the due
  checks are queued first, so an answer that queued no check of its own (a colour or a title
  changed by another path than the product edit) is not judged by the old question;
- a check still running, or a photo whose upload checks still run: wait, at most `WAIT_LIMIT_S` in
  all, one short read every `POLL_S` with no transaction open between them. The wait counts
  inside the job's own timeout, and a shutdown cancels the sleep like any other await (the wrapper
  puts the job back, uncounted);
- anything else, or the limit: False, and the writing goes on. A check that is slow, failed or
  out of budget never stops a listing; the approver is told the photo was not checked.

With `PHOTO_MATCH_ENABLED` off it returns at once, with no read. Log lines carry ids, seconds and
verdicts only.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Final

from app.core.config import get_settings
from app.core.logging import get_logger
from app.repositories.uow import tenant_uow
from app.services.photo_match import FrontLook, look_at_front, queue_product_photo_matches
from app.workers.registry import JobContext

log = get_logger(__name__)
WAIT_LIMIT_S: Final[float] = 25.0
POLL_S: Final[float] = 1.0


async def _product_of(ctx: JobContext) -> uuid.UUID | None:
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if job is None or job.listing_id is None:
            return None  # the body reports it
        listing = await uow.listings.get(job.listing_id)
        return None if listing is None else listing.product_id


async def _look(tenant_id: uuid.UUID, product_id: uuid.UUID) -> FrontLook:
    async with tenant_uow(tenant_id) as uow:
        look = await look_at_front(uow, product_id)
        if (look.due or look.verdict == "clash") and await queue_product_photo_matches(
            uow, product_id
        ):
            look = await look_at_front(uow, product_id)
        return look


async def clash_after_wait(ctx: JobContext) -> bool:
    """Whether the job must end on an open clash (module docstring)."""
    if not get_settings().photo_match_enabled:
        return False
    product_id = await _product_of(ctx)
    if product_id is None:
        return False
    began = time.monotonic()
    look = await _look(ctx.tenant_id, product_id)
    waited = look.verdict == "checking"
    while look.verdict == "checking":
        left = WAIT_LIMIT_S - (time.monotonic() - began)
        if left <= 0:
            break
        await asyncio.sleep(min(POLL_S, left))
        look = await _look(ctx.tenant_id, product_id)
    ids = {
        "job_run_id": str(ctx.job_run_id),
        "product_id": str(product_id),
        "image_id": None if look.image_id is None else str(look.image_id),
    }
    if waited:
        seconds = round(time.monotonic() - began, 1)
        log.info("generation.photo_waited", **ids, seconds=seconds, verdict=look.verdict)
    if look.verdict == "clash":
        log.info("generation.photo_clash", **ids)
        return True
    if look.verdict != "clear":
        log.info("generation.photo_unchecked", **ids, verdict=look.verdict)
    return False
