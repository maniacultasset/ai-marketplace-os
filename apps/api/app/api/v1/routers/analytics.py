"""Analytics (S23; operational metrics only in v1, TEAM-QUESTIONS T14).

`GET /analytics` and `GET /analytics/summary` answer the same `AnalyticsSummary` for the caller's
tenant (from the token, never a parameter): the four metrics, their counts and the marketplace
breakdown for the inclusive UTC-day range `from`..`to` (both optional; see
`app.services.analytics.resolve_range`). Each is an ISO `YYYY-MM-DD` string, as openapi.json
declares (`format: date`): pydantic's lax date parsing would otherwise read a bare integer as Unix
seconds (audit VALIDATION-3). A bad range is 422 at the parameter at fault; a third
concurrent request of the tenant is 429; a read that runs out of its 5 s budget is 500
`INTERNAL_ERROR` with no driver text.

W3 SPEND-06: `GET /analytics/ai-spend` answers the brand's own AI spend (`app.services.ai_spend`)
under the same rules. The service checks `AI_SPEND_VIEW_ENABLED` first, through `v2_feature_on`
with the caller's tenant, before any read: `AiSpendOff` is 501 `NOT_IMPLEMENTED`. A breakdown
that does not sum to the days (`SpendMismatchError`, a bug) is 500 `INTERNAL_ERROR`, so a body
never shows figures that disagree."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query
from mkos_schemas.codes import ErrorCode
from pydantic import BeforeValidator
from pydantic_core import PydanticCustomError

from app.api.errors import ApiError, NotImplementedYet
from app.api.v1.deps import get_current_principal
from app.api.v1.schemas.analytics import AiSpendOut, AnalyticsSummary, QualitySummary
from app.api.v1.surface import OPS, route
from app.core.rbac import Principal
from app.services import ai_spend, analytics, quality

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
_ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_date_only(value: Any) -> Any:
    """Refuse a query value that is not `YYYY-MM-DD` before pydantic's lax date parsing runs.
    The calendar check (month 13, day 32) stays pydantic's."""
    if isinstance(value, str) and not _ISO_DATE.fullmatch(value):
        raise PydanticCustomError("mkos_invalid", "Input should be a date in YYYY-MM-DD format.")
    return value


IsoDate = Annotated[date, BeforeValidator(_iso_date_only)]
From = Annotated[IsoDate | None, Query(alias="from")]
To = Annotated[IsoDate | None, Query()]
BUSY_RETRY_AFTER_SECONDS = "5"


async def _summary(principal: Principal, from_: date | None, to: date | None) -> AnalyticsSummary:
    try:
        body = await analytics.get_summary(principal.tenant_id, principal.user_id, from_, to)
    except analytics.AnalyticsRangeError as exc:
        raise ApiError(
            422,
            ErrorCode.VALIDATION_FAILED,
            details=[{"loc": ["query", exc.field], "msg": exc.reason}],
        ) from None
    except analytics.AnalyticsBusyError:
        raise ApiError(
            429, ErrorCode.RATE_LIMITED, headers={"Retry-After": BUSY_RETRY_AFTER_SECONDS}
        ) from None
    except analytics.AnalyticsBudgetError:
        raise ApiError(500, ErrorCode.INTERNAL_ERROR) from None
    return AnalyticsSummary.model_validate(body)


@route(router, OPS["analytics_get"])
async def analytics_get(
    principal: CurrentPrincipal, from_: From = None, to: To = None
) -> AnalyticsSummary:
    """Operational metrics for the range (an alias of `/analytics/summary`)."""
    return await _summary(principal, from_, to)


@route(router, OPS["analytics_summary"])
async def analytics_summary(
    principal: CurrentPrincipal, from_: From = None, to: To = None
) -> AnalyticsSummary:
    """Volume, approval rate, validation pass rate and publish success for the range."""
    return await _summary(principal, from_, to)


async def answer_quality(call: Any) -> QualitySummary:
    """The S23 error mapping around a quality read (SI14)."""
    try:
        body = await call
    except analytics.AnalyticsRangeError as exc:
        raise ApiError(
            422,
            ErrorCode.VALIDATION_FAILED,
            details=[{"loc": ["query", exc.field], "msg": exc.reason}],
        ) from None
    except analytics.AnalyticsBusyError:
        raise ApiError(
            429, ErrorCode.RATE_LIMITED, headers={"Retry-After": BUSY_RETRY_AFTER_SECONDS}
        ) from None
    except analytics.AnalyticsBudgetError:
        raise ApiError(500, ErrorCode.INTERNAL_ERROR) from None
    return QualitySummary.model_validate(body)


@route(router, OPS["analytics_quality"])
async def analytics_quality(
    principal: CurrentPrincipal, from_: From = None, to: To = None
) -> QualitySummary:
    """SI14: first-pass, blocked and edit rates and the model cost per generated listing for the
    range, with the most edited fields. A rate is null while nothing was generated or approved."""
    return await answer_quality(quality.get_quality(principal, from_, to))


@route(router, OPS["analytics_ai_spend"])
async def analytics_ai_spend(
    principal: CurrentPrincipal, from_: From = None, to: To = None
) -> AiSpendOut:
    """W3 SPEND-06: the brand's own AI spend today against its drafting cap and its scan cap,
    whether one more generation would start now, and the range (default the 7 days ending today,
    at most 31, starting fewer than 90 days back) per UTC day and broken down by agent, feature,
    marketplace and SKU. 501 while the spend view is off for the brand."""
    try:
        body = await ai_spend.get_ai_spend(principal.tenant_id, principal.user_id, from_, to)
    except ai_spend.AiSpendOff:
        raise NotImplementedYet("analytics_ai_spend") from None
    except analytics.AnalyticsRangeError as exc:
        raise ApiError(
            422,
            ErrorCode.VALIDATION_FAILED,
            details=[{"loc": ["query", exc.field], "msg": exc.reason}],
        ) from None
    except analytics.AnalyticsBusyError:
        raise ApiError(
            429, ErrorCode.RATE_LIMITED, headers={"Retry-After": BUSY_RETRY_AFTER_SECONDS}
        ) from None
    except (analytics.AnalyticsBudgetError, ai_spend.SpendMismatchError):
        raise ApiError(500, ErrorCode.INTERNAL_ERROR) from None
    return AiSpendOut.model_validate(body)
