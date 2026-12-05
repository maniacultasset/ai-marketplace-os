"""The AI admission refusals as API errors (SI10), shared by the v2-2 bulk draft routes: a daily
cap is 429 `BUDGET_EXCEEDED` with `Retry-After`; a paused AI credit is 503 with its reason code
and no `Retry-After` (a top-up is a person's job)."""

from __future__ import annotations

from mkos_schemas.codes import ErrorCode

from app.api.errors import ApiError
from app.services.budget import BudgetExceededError, CreditPausedError


def admission_error(exc: BudgetExceededError | CreditPausedError) -> ApiError:
    if isinstance(exc, BudgetExceededError):
        return ApiError(
            429,
            ErrorCode.BUDGET_EXCEEDED,
            exc.message,
            headers={"Retry-After": str(exc.retry_after_s)},
        )
    return ApiError(503, exc.code, exc.message)
