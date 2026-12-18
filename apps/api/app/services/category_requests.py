"""`POST /catalog/category-requests` (v2-7 P4, CODE-PLAN T24/T25, W3C-38): the seller's own
words for a category Kuinn does not offer ("My category isn't here").

The contract (`CategoryRequestIn`) has already NFC-normalised and trimmed the words and refused
every control, format and line break character. Here:

- `words_key(words)`: the words casefolded, NFC again, whitespace runs single-spaced (what the
  staff aggregate groups on; up to 3x longer than the words, `ß` -> `ss`; 0048 CHECKs 1..360).
- `create(uow, principal, words=, product_id=)`: a product that is not this tenant's (missing,
  another tenant's or deleted) -> 404 NOT_FOUND at `product_id`; with no product, the tenant's
  daily lock is taken first (parallel requests serialise on it, so the cap holds for them too)
  and the tenant's 100th request since UTC midnight is the last (`MAX_A_DAY`: the 101st -> 429
  RATE_LIMITED, `Retry-After` the seconds to the next UTC midnight by the database clock; with
  a product neither the lock nor the cap is touched: one row per product); else one upsert (a
  second request for the product replaces the words, still one row).
- `accept_category_request`: the request inside `idempotent` (same key and body: the stored
  201; same key, other body: 409 IDEMPOTENCY_KEY_REUSED).

The router answers 501 NOT_IMPLEMENTED while CATEGORY_REQUESTS_ENABLED is off for the caller's
tenant (`v2_feature_on`), before any read. The words are stored and counted only: they never
enter a prompt (no AI module imports this one; `tests/unit/test_category_requests_service.py`).
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from typing import Any, Final

from app.core.errors import LimitError, NotFoundError
from app.core.rbac import Principal
from app.repositories.uow import TenantUnitOfWork, repositories_on

__all__ = ["MAX_A_DAY", "accept_category_request", "create", "words_key"]

MAX_A_DAY: Final = 100
"""Requests without a product per tenant per UTC day (B7)."""
LIMIT: Final = "category_requests_per_day"
FIELD: Final = "product_id"
_SPACES: Final = re.compile(r"\s+")


def words_key(words: str) -> str:
    """The aggregate key of already-normalised words (module docstring)."""
    return _SPACES.sub(" ", unicodedata.normalize("NFC", words.casefold())).strip()


async def create(
    uow: TenantUnitOfWork,
    principal: Principal,
    *,
    words: str,
    product_id: uuid.UUID | None,
) -> Any:
    """Save the request (module docstring); returns the stored row."""
    if product_id is not None:
        product = await uow.products.get_by_id(product_id)
        if product is None or product.deleted_at is not None:
            raise NotFoundError(FIELD)
    else:
        await uow.category_requests.lock_tenant_day()
        if await uow.category_requests.count_today_without_product() >= MAX_A_DAY:
            left = await uow.category_requests.seconds_until_utc_midnight()
            raise LimitError(LIMIT, retry_after_s=left)
    return await uow.category_requests.upsert(
        product_id=product_id,
        words=words,
        words_key=words_key(words),
        created_by=principal.user_id,
    )


def body_of(row: Any) -> dict[str, Any]:
    """The 201 body (`CategoryRequestOut`'s fields) as stored for a replay."""
    return {
        "id": str(row.id),
        "words": row.words,
        "product_id": None if row.product_id is None else str(row.product_id),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


async def accept_category_request(
    principal: Principal,
    key: str,
    path: str,
    *,
    words: str,
    product_id: uuid.UUID | None,
) -> tuple[int, dict[str, Any]]:
    """The request inside `idempotent` (module docstring)."""
    from app.services.idempotency import idempotent

    payload = json.dumps(
        {"words": words, "product_id": None if product_id is None else str(product_id)},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        row = await create(uow, principal, words=words, product_id=product_id)
        return 201, body_of(row)

    return await idempotent(principal, key, "POST", path, payload, handler)
