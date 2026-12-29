"""`POST /listing-health/catalog-imports`: start a catalog import of one Amazon account (v2-1
T27; AC10; B4, B9, D8).

`start_catalog_import(principal, account_id, key, path, payload)`, inside `idempotent(...)` (the
same key and body answer the stored 202; the same key with another body is 409
`IDEMPOTENCY_KEY_REUSED`):

- the account, under the caller's tenant: unknown or another tenant's is 404 `NOT_FOUND`; a
  Flipkart account is 422 `VALIDATION_FAILED` at `marketplace_account_id` ("Catalog import is for
  Amazon accounts."); a `revoked` or `needs_reconnect` account is 409 `AUTH_EXPIRED` (the code the
  status sync gives an account that is not active);
- `lock_entity("catalog_import:<account id>")`, then a live (`queued`/`running`) import of the
  account is returned as it is (202), never a second one;
- else the cooldown (B9): one **succeeded** import per account per `CATALOG_IMPORT_COOLDOWN_S`;
  a newer request is 429 `RATE_LIMITED` with `Retry-After` the seconds left (a failed import
  does not count, so the seller can try again at once; nor does an import that stopped on a
  switch turned off or on an account that left `active` (`COOLDOWN_FREE_STOPS`), since a stopped
  job never resumes and the seller who reconnects must be able to read the rest. An import
  stopped on its time budget does count: it spent its full read budget, and a new job starts
  again at the first SKU, so letting it restart at once would loop full-budget reads; an import
  that found no listings does not count either: it read none);
- else one `bulk_import` job about the `catalog_import` (entity = the account), under the
  platform-wide `catalog_import` lock, and an audit row.

The switches (`LISTING_HEALTH_ENABLED` and `CATALOG_IMPORT_ENABLED` for the caller's tenant) are
checked by the router, through `v2_feature_on`, before this runs: off is 501 with no job and no
audit. Nothing here reads the marketplace.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.jobs import JobAccepted

from app.adapters.amazon.constants import CATALOG_IMPORT_COOLDOWN_S
from app.core.errors import ConflictError, InputError, LimitError, NotFoundError
from app.core.rbac import Principal
from app.repositories.identity import AuditRepository
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import repositories_on
from app.services.idempotency import idempotent
from app.workers.policy import CATALOG_IMPORT_ENTITY, lock_for

__all__ = ["COOLDOWN_FREE_STOPS", "COOLDOWN_LIMIT", "start_catalog_import"]

METHOD: Final = "POST"
COOLDOWN_LIMIT: Final = "catalog_import_cooldown"
FIELD: Final = "marketplace_account_id"
# the `stopped` reasons of a succeeded import that never start the cooldown (module docstring)
COOLDOWN_FREE_STOPS: Final = ("switch_off", "account_inactive")
NOTHING_READ: Final = {"skus_total": ("0",)}


def _accepted(job_id: uuid.UUID, status: str) -> dict[str, Any]:
    body = JobAccepted(job_id=job_id, status=status, poll_url=f"/api/v1/jobs/{job_id}")
    return body.model_dump(mode="json")


async def start_catalog_import(
    principal: Principal,
    account_id: uuid.UUID,
    key: str,
    path: str,
    payload: bytes,
) -> tuple[int, dict[str, Any]]:
    """The 202 body of a catalog import request (module docstring)."""

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        account = await uow.marketplace_accounts.active_by_id(account_id)
        if account is None:
            raise NotFoundError(FIELD)
        if account.marketplace != Marketplace.AMAZON.value:
            raise InputError(
                ErrorCode.VALIDATION_FAILED, FIELD, "Catalog import is for Amazon accounts."
            )
        if account.status != "active":
            raise ConflictError(ErrorCode.AUTH_EXPIRED, "marketplace_accounts")
        await uow.job_runs.lock_entity(f"{CATALOG_IMPORT_ENTITY}:{account_id}")
        live = await uow.job_runs.live_for_entity(
            JobKind.BULK_IMPORT, CATALOG_IMPORT_ENTITY, account_id
        )
        if live is not None:
            return 202, _accepted(live.id, live.status)
        last = await uow.job_runs.last_succeeded_at(
            JobKind.BULK_IMPORT,
            CATALOG_IMPORT_ENTITY,
            account_id,
            free_stops=COOLDOWN_FREE_STOPS,
            free_results=NOTHING_READ,
        )
        if last is not None:
            elapsed = (datetime.now(UTC) - last).total_seconds()
            if elapsed < CATALOG_IMPORT_COOLDOWN_S:
                raise LimitError(
                    COOLDOWN_LIMIT, retry_after_s=int(CATALOG_IMPORT_COOLDOWN_S - elapsed) + 1
                )
        enqueued = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.BULK_IMPORT,
                entity_type=CATALOG_IMPORT_ENTITY,
                entity_id=account_id,
                created_by=principal.user_id,
                http_key=key,
                payload={"op": "catalog_import", FIELD: str(account_id)},
                lock=lock_for(JobKind.BULK_IMPORT, CATALOG_IMPORT_ENTITY, principal.tenant_id),
            )
        )
        if enqueued.created:
            await AuditRepository(session).write(
                tenant_id=principal.tenant_id,
                actor_type="user",
                actor_user_id=principal.user_id,
                action="catalog_import.requested",
                # the account the import reads: an entity `audit_allowlist` already answers for
                entity_type="marketplace_account",
                entity_id=account_id,
            )
        return 202, _accepted(enqueued.job.id, enqueued.job.status)

    return await idempotent(principal, key, METHOD, path, payload, handler)
