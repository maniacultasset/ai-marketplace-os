"""W3C-39 (v2-7 T26, B7): the staff aggregate of category requests, read through
`platform_scope()` as app_platform_ro. The only read of `words_key` outside a tenant is the 0048
SECURITY DEFINER function `category_request_counts(since)`, which already does the folding: a key
is named only when at least two tenants typed it since `since`; every other key is one
`(other, single tenant)` row. It never returns a tenant, product or member id, so nothing here
can either. Sorted here: the named keys by requests (most first) then key, the folded row last."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text

__all__ = ["FOLDED", "RequestCount", "counts", "ordered"]

FOLDED: Final = "(other, single tenant)"
_COUNTS: Final = text(
    "SELECT words_key, requests, tenants FROM public.category_request_counts(:since)"
)


@dataclass(frozen=True, slots=True)
class RequestCount:
    words_key: str
    requests: int
    tenants: int


def ordered(rows: list[RequestCount]) -> list[RequestCount]:
    """Named keys by requests (most first) then key; the folded row last."""
    named = sorted(
        (r for r in rows if r.words_key != FOLDED), key=lambda r: (-r.requests, r.words_key)
    )
    return named + [r for r in rows if r.words_key == FOLDED]


async def counts(session: Any, since: datetime) -> list[RequestCount]:
    """The aggregate since `since` (module docstring); `session` is a `platform_scope()` one."""
    result = await session.execute(_COUNTS, {"since": since})
    return ordered([RequestCount(str(k), int(r), int(t)) for k, r, t in result.all()])
