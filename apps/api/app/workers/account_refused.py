"""What a refused account read (403, not a token fault) leads to, for the status sync and the
catalog import.

One refusal says nothing about the account. When the one before it is at least an hour old and
nothing in between may have been answered (`repositories.account_refusals`), the account's one
`reconnect_account` task opens and one `token_refresh_failed` alert tells us, both only when no such
task is open yet. The account stays `active`: its reads go on, so an access that comes back is
seen, and the clock that deletes a disconnected account's data does not start.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from mkos_schemas.codes import ErrorCode

from app.core.alerts import day_window
from app.repositories.account_refusals import AccountRefusalRepository
from app.repositories.human_tasks import REFUSED_READS_REASON
from app.repositories.uow import tenant_uow
from app.workers.alerting import alert
from app.workers.registry import JobContext


async def token_in_doubt(ctx: JobContext, account_id: uuid.UUID) -> bool:
    """Is a refused read of the account now better explained by its token?"""
    async with tenant_uow(ctx.tenant_id) as uow:
        refusals = AccountRefusalRepository(uow.session, ctx.tenant_id)
        return await refusals.token_in_doubt(account_id)


async def note_refused_account(
    ctx: JobContext, account_id: uuid.UUID, marketplace: str, *, listing_id: uuid.UUID | None = None
) -> None:
    """Called while the refused job still runs; its own short transaction, safe to repeat."""
    async with tenant_uow(ctx.tenant_id) as uow:
        refusals = AccountRefusalRepository(uow.session, ctx.tenant_id)
        if await refusals.token_in_doubt(account_id):
            return
        opened = await refusals.refused_before(
            account_id, job_id=ctx.job_run_id, request_id=ctx.request_id, listing_id=listing_id
        ) and await uow.human_tasks.open_reconnect(account_id, REFUSED_READS_REASON)
    if not opened:
        return
    now = datetime.now(UTC)
    await alert(
        "token_refresh_failed",
        key=f"{account_id}:refused",
        window_start=day_window(now),
        now=now,
        tenant_id=str(ctx.tenant_id),
        account_id=str(account_id),
        marketplace=marketplace,
        error_code=ErrorCode.ACCOUNT_PERMISSION_DENIED.value,
    )
