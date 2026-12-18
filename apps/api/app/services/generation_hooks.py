"""The `listing_generate` job hooks (S18 T17; D11; CP5; DATABASE.md:1384, :1790).

- `on_generate_terminal(session, job, outcome)`: in the terminal transaction (the wrapper's, the
  reaper's or the API cancel's), after the terminal write. It branches on the final `job.status`,
  never on `outcome` (None on every path but success): a job that ended `failed`, `dead_letter`
  or `cancelled` while its listing is still `generating` and owned by it (the newest
  `listing_generate` job of the listing) moves the listing to `failed/generation_failed`, with
  the job as actor. A Listing Health fix job (`mode` `health_fix`) instead puts the listing back
  to the status and reason its fix recorded at request (`fix_restore`, event `fix_not_applied`),
  when there is one to put back. Anything else is a no-op. It invents no `agent_runs` and leaves the budget
  reservation as it is (a timeout or crash stays counted, DATABASE.md:998). SI11: when that job
  was a resolution fix (`mode` `auto_fix` or `ai_field`), its still-open refusals then go to the
  human lanes (`resolution.run.hand_over`), so the listing never stalls with nobody told.
  Week 1 item 5: a bulk draft generation (`batch_id` set) then ends its `batch_items` row
  (`bulk_draft.hooks.on_row_terminal`: a savepoint that never raises; a no-op without a batch).
  B19: then, after every end, the tenant's oldest waiting generation takes the freed slot
  (`generation_backlog.promote_on_terminal`: a try of the generate lock, in a savepoint).
- `on_generate_requeue(session, old, new)`: refused (CP5). A dead-lettered generation's listing is
  already `failed/generation_failed` (or, for a `health_fix` job, back to its recorded state), and
  only a user `regenerate` (with its decision row) may send it back to `generating`; the staff CLI
  exits 4.
"""

from __future__ import annotations

from typing import Any, Final

from app.core.logging import get_logger
from app.db.models.ops import JobRun
from app.repositories.jobs import NotEligibleError
from app.repositories.listings import JobActor, ListingRepository
from app.services.bulk_draft.hooks import on_row_terminal
from app.services.generation_backlog import promote_on_terminal
from app.workers.registry import Outcome

log = get_logger(__name__)
ENDED_WITHOUT_LISTING: Final = frozenset({"failed", "dead_letter", "cancelled"})
FIX_MODES: Final = frozenset({"auto_fix", "ai_field"})


async def on_generate_terminal(session: Any, job: JobRun, outcome: Outcome | None) -> None:
    del outcome  # S13 `Hook`: branch on the final status only
    await _fail_listing(session, job)
    await _reject_fix(session, job)
    await on_row_terminal(session, job)
    await promote_on_terminal(session, job)


async def _reject_fix(session: Any, job: JobRun) -> None:
    """v2-5 T21: a listing-health fix job that ended without a version rejects its fix, whatever
    `_fail_listing` decided (it may return early) and whatever the switch says."""
    if (job.payload_json or {}).get("mode") != "health_fix":
        return
    from app.repositories.uow import repositories_on
    from app.services.listing_health.fixes import on_fix_job_failed

    await on_fix_job_failed(repositories_on(session, job.tenant_id), job)


async def _fail_listing(session: Any, job: JobRun) -> None:
    if job.status not in ENDED_WITHOUT_LISTING or job.listing_id is None:
        return
    listings = ListingRepository(session, job.tenant_id)
    listing = await listings.get_for_update(job.listing_id)
    if listing is None or listing.status != "generating":
        return
    if await listings.latest_generate_job_id(listing.id) != job.id:
        return  # a newer generation owns the listing
    if await _restore_after_fix(session, job, listing):
        return
    await listings.move(
        listing,
        to="failed",
        event="generation_failed",
        reason="generation_failed",
        actor=JobActor(job.id),
    )
    log.info("generation.listing_failed", job_run_id=str(job.id), job_status=job.status)
    await _hand_over_fix(session, job, listing)


async def _restore_after_fix(session: Any, job: JobRun, listing: Any) -> bool:
    """0052: a rejected Listing Health fix puts the listing back to the status and reason it had
    before the fix (`fix_restore`); False for any other job, which keeps the move above."""
    if (job.payload_json or {}).get("mode") != "health_fix":
        return False
    from app.repositories.uow import repositories_on
    from app.services.listing_health.fix_restore import restore_on_fix_end

    return await restore_on_fix_end(repositories_on(session, job.tenant_id), listing, job)


async def _hand_over_fix(session: Any, job: JobRun, listing: Any) -> None:
    """SI11 (part B fix round 1): a resolution fix job (`auto_fix`, `ai_field`) that ended with
    no version hands its still-open refusals to the human lanes (`resolution.run.hand_over`)."""
    payload = job.payload_json or {}
    if payload.get("mode") not in FIX_MODES:
        return
    from app.repositories.uow import repositories_on
    from app.services.resolution.run import hand_over
    from app.workers.payloads import AutoFixPayload

    fix = AutoFixPayload.model_validate(payload)
    await hand_over(repositories_on(session, job.tenant_id), listing, fix.issue_ids, job=job)


async def on_generate_requeue(session: Any, old: JobRun, new: JobRun) -> None:
    del session, new
    log.info("generation.requeue_refused", job_run_id=str(old.id))
    raise NotEligibleError("regenerate through the API")
