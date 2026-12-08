"""The adapter contract's `normalise_error(raw)` (Week 1 item 6; DOC 2.14, :328, :400-402;
design section 6).

One raw marketplace issue becomes the contract's `NormalisedError`, worked out from the V1
`marketplace_error_map` row the issue's code (else one of its categories) finds, with no new
columns:

- `retryable` from the row's `retry_class` (`auto_retry` or `ai_correct`, as V1's `to_item`);
- `severity` is the marketplace's own (`ERROR` -> error; `WARNING` or `INFO` -> warning); with
  none, the row's severity, else error (fail closed); `blocking` exactly when it is error. A
  read's list (`normalise_many`) leaves INFO issues out, as V1's read drops them;
- `actor` from the V1 resolution lanes (`resolution.plan.lane_for`, as the catalogue shows them):
  an automatic lane is `kuinn`, `seller`, `marketplace` and `staff` stay as they are;
- `text` = the row's `plain_text` (its `{field}` and `{marketplace}` placeholders filled),
  `next_step` = its `seller_action` (a fixed line for the actor when the row has none);
- an issue no row maps is `MARKETPLACE_UNKNOWN_ERROR`, class `unknown`, actor `staff`, with the
  catalogue's review texts; V1's error catalogue and its proposals pick the code up from the
  issue, so the map grows from real errors (DOC:402).

Total: any input gives a valid `NormalisedError` (a blank code becomes `NO_RAW_CODE`, a field
that is not a legal path is dropped), never an exception. The raw text is kept as read, cut to
2,000 characters; callers pass text already scrubbed of tokens (the snapshot normaliser does).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from mkos_schemas.enums import ErrorClass, Marketplace, RetryClass, Severity
from mkos_schemas.marketplace_config import Actor, NormalisedError
from mkos_schemas.paths import is_valid_field_path

from app.adapters.base import (
    NO_RAW_CODE,
    RAW_TEXT_MAX,
    UNKNOWN_NEXT_STEP,
    RawIssue,
    unknown_error,
)
from app.adapters.error_map import ErrorMapper, ErrorMapRow, render_plain_text
from app.services.resolution.plan import AUTOMATIC, lane_for

__all__ = [
    "NO_RAW_CODE",
    "RawIssue",
    "normalise",
    "normalise_many",
]

RAW_CODE_MAX: Final = 128
TEXT_MAX: Final = 1000
MAX_NORMALISED: Final = 100
"""At most this many normalised errors per read (the snapshot keeps at most 100 issues)."""
INFO: Final = "INFO"
_RETRYABLE: Final = frozenset({RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT})
_SEVERITIES: Final = {
    "ERROR": Severity.ERROR,
    "WARNING": Severity.WARNING,
    "INFO": Severity.WARNING,
}
NEXT_STEP: Final[dict[Actor, str]] = {
    "kuinn": "Kuinn fixes this automatically; no action is needed from you.",
    "seller": "Update the field named here and send the listing again.",
    "marketplace": "This waits on the marketplace; no action is needed from you yet.",
    "staff": UNKNOWN_NEXT_STEP,
}
FALLBACK_TEXT: Final = "The marketplace reported a problem with this listing."


def _text(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _severity(raw: str | None, row: ErrorMapRow | None) -> Severity:
    found = _SEVERITIES.get(raw.strip().upper()) if isinstance(raw, str) else None
    if found is not None:
        return found
    return row.severity if row is not None else Severity.ERROR


def _path(value: str | None) -> str | None:
    return value if isinstance(value, str) and is_valid_field_path(value) else None


def _actor(row: ErrorMapRow, marketplace: Marketplace, field: str | None) -> Actor:
    if row.error_class is ErrorClass.UNKNOWN:
        return "staff"  # the contract: an unknown error goes to staff for review
    lane = lane_for(
        row.error_code.value,
        row.error_class.value,
        f"{marketplace.value}_adapter",
        field_path=field or "listing",
    )
    if lane in AUTOMATIC:
        return "kuinn"
    if lane in ("seller", "marketplace"):
        return "seller" if lane == "seller" else "marketplace"
    return "staff"


def normalise(mapper: ErrorMapper, marketplace: Marketplace | str, raw: RawIssue) -> NormalisedError:  # fmt: skip
    """One raw issue in the common shape (module docstring)."""
    market = Marketplace(marketplace)
    code = _text(raw.code, RAW_CODE_MAX)
    categories = [c for c in raw.categories if isinstance(c, str)]
    row = mapper.lookup(code, categories) if code else None
    severity = _severity(raw.severity, row)
    if row is None:
        return unknown_error(market, raw, severity=severity)
    hint = _path(raw.field) or _path(row.field_hint)
    actor = _actor(row, market, hint)
    text = render_plain_text(
        row.plain_text, value=None, field=hint or "listing", marketplace=market.value
    )
    next_step = _text(row.seller_action, TEXT_MAX) or NEXT_STEP[actor]
    return NormalisedError(
        marketplace=market,
        raw_code=code,
        raw_text=_text(raw.message, RAW_TEXT_MAX),
        error_code=row.error_code,
        error_class=row.error_class,
        severity=severity,
        blocking=severity is Severity.ERROR,
        retryable=row.retry_class in _RETRYABLE,
        field_hint=hint,
        actor=actor,
        text=_text(text, TEXT_MAX) or FALLBACK_TEXT,
        next_step=next_step,
    )


def is_info(raw: RawIssue) -> bool:
    """An INFO issue: V1's read drops it (C7), so a read's normalised errors leave it out."""
    return isinstance(raw.severity, str) and raw.severity.strip().upper() == INFO


def normalise_many(
    mapper: ErrorMapper, marketplace: Marketplace | str, raws: Sequence[RawIssue]
) -> list[NormalisedError]:
    """Each raw issue but INFO normalised, in order, at most `MAX_NORMALISED`. INFO is left
    out as V1's read drops it, so C02, the Inbox and monitoring never count it as an error (the
    raw `issues` keep it); `normalise` alone still maps one to a non-blocking warning."""
    kept = [raw for raw in raws if not is_info(raw)]
    return [normalise(mapper, marketplace, raw) for raw in kept[:MAX_NORMALISED]]
