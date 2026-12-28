"""The per-row rules of a bulk draft (Week 1 v1.1 item 5; DOC 2.9, M3-05; 0046 `batch_items`).

Pure: no I/O. The driver, the generation terminal hook, the retry sweep and the reads share them.

- A row is `queued` (not sent yet, or waiting for its retry at `next_attempt_at`), `drafting` (its
  `listing_generate` job is live), `drafted` (the job saved a version), `failed` (dead-lettered:
  a permanent failure, or a temporary one past the retry limit, with its reason) or `skipped`
  (nothing to draft, with `skip_reason`). `drafted` is final: nothing moves a row out of it, so
  a drafted row is never drafted again.
- `settle(...)`: what a row becomes when its generation ends. A succeeded job drafts the row. A
  cancelled job, or one a newer generation of the same listing replaced, skips it (`cancelled`,
  `superseded`). A failed job whose code is in `TRANSIENT_CODES` (rate limit, timeout, model or
  marketplace unavailable) goes back to `queued` with a backoff while the row has tries left
  (`MAX_TRIES` = 1 try + `MAX_AUTO_RETRIES` retries, DOC:303 "up to 3 times") and its report
  does not say `retryable: false`; any other code (bad data, a missing fact, the budget, the AI
  pause, a key problem) fails it at once.
- `backoff(attempts)`: `BACKOFF_BASE_S` doubled per try already made, capped at `BACKOFF_CAP_S`.
- `outcome(...)`: the batch's state read from its rows (no job column can hold it: the driver ends
  once every row is sent, and rows fail later), so it, not a driver job's status, is the run's
  status. A batch with some rows failed is `partial`; `failed` only when every row failed.
- `reason_for(code)` and `next_step_for(code)`: the seller-facing reason and next step of a failed
  row; fixed text per code, never a model or marketplace message.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from mkos_schemas.codes import ErrorCode

ROWS_MARKER: Final = "rows"
"""The driver payload key (value `ROWS_VERSION`) that turns per-row state on. A driver job written
before this code has no marker and runs the v2-2 path unchanged (rollback and forward safe)."""
ROWS_VERSION: Final = 1
RETRIES_ONLY: Final = "retries_only"
"""The driver payload key (True) of a run the reaper's sweep started: it sends only rows whose
retry time has come, never the rows a stop (the budget, the AI pause) left for the seller."""
CARRIED_STOP: Final = "carried_stopped_reason"
"""The driver payload key of a sweep run: the stop of the run before it, reported again while the
rows that stop left are still unsent."""
STOP_REASONS: Final = frozenset({"budget", "ai_paused"})
DRIVER_SKIP_REASONS: Final = frozenset(
    {
        "variant_style_taken",
        "archived",
        "not_draftable",
        "busy",
        "no_category",
        "no_template",
        "category_off",
        "no_permission",
    }
)
"""The driver result's closed `skipped` keys (`BatchDriverOut`). A row's `cancelled` and
`superseded` ends are on the row only."""

MAX_AUTO_RETRIES: Final = 3
"""DOC:303 "retry with backoff, up to 3 times": 1 try plus 3 automatic retries, each a new job."""
MAX_TRIES: Final = 1 + MAX_AUTO_RETRIES
BACKOFF_BASE_S: Final = 60
"""The first retry waits a minute (the reaper's pass runs every minute)."""
BACKOFF_CAP_S: Final = 900

TRANSIENT_CODES: Final = frozenset(
    {
        ErrorCode.MODEL_UNAVAILABLE.value,  # the model provider was down or rate limited it
        ErrorCode.RATE_LIMITED.value,
        ErrorCode.TIMEOUT.value,
        ErrorCode.JOB_TIMEOUT.value,  # the model deadline, or the worker stopped (the reaper)
        ErrorCode.MARKETPLACE_UNAVAILABLE.value,
    }
)
"""Temporary failures (DOC:303). Budget, AI pause, credit and key codes are never retried here."""
ALWAYS_TRANSIENT: Final = frozenset({ErrorCode.JOB_TIMEOUT.value})

DRAFTED_JOB_STATES: Final = frozenset({"succeeded", "partial"})
FAILED_JOB_STATES: Final = frozenset({"failed", "dead_letter"})
TERMINAL_JOB_STATES: Final = DRAFTED_JOB_STATES | FAILED_JOB_STATES | {"cancelled"}
_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{1,63}")  # ck_batch_items_error_code
ROW_STATES: Final[tuple[str, ...]] = ("queued", "drafting", "drafted", "failed", "skipped")
END_STATES: Final = frozenset({"drafted", "failed", "skipped"})

RowState = Literal["queued", "drafted", "failed", "skipped"]
Outcome = Literal["running", "stopped", "succeeded", "partial", "failed"]

_REASONS: Final[Mapping[str, str]] = {
    ErrorCode.GENERATION_FAILED.value: "Kuinn could not write a listing from this product's data.",
    ErrorCode.MODEL_UNAVAILABLE.value: "The AI service was busy or down on every try.",
    ErrorCode.RATE_LIMITED.value: "The AI service was busy on every try.",
    ErrorCode.TIMEOUT.value: "Drafting took too long on every try.",
    ErrorCode.JOB_TIMEOUT.value: "Drafting took too long on every try.",
    ErrorCode.MARKETPLACE_UNAVAILABLE.value: "The marketplace did not answer on every try.",
    ErrorCode.BUDGET_EXCEEDED.value: "The brand's daily AI budget was used up.",
    ErrorCode.AI_CREDIT_EXHAUSTED.value: "AI drafting is paused for everyone right now.",
    ErrorCode.AI_PROVIDER_KEY_INVALID.value: "AI drafting is paused for everyone right now.",
    ErrorCode.NOT_FOUND.value: "The product was deleted.",
    ErrorCode.CRITICAL_FACT_MISSING.value: "A required product fact is missing.",
    ErrorCode.REQUIRED_FIELD_MISSING.value: "A required product fact is missing.",
    ErrorCode.VALIDATION_FAILED.value: "The product's data is not valid for drafting.",
    ErrorCode.IMAGE_NON_COMPLIANT.value: "The photo and the product's details do not match.",
}
_FALLBACK_REASON: Final = "Drafting failed."
_NEXT_STEPS: Final[Mapping[str, str]] = {
    ErrorCode.GENERATION_FAILED.value: "Check the product's facts and photos, then retry it.",
    ErrorCode.BUDGET_EXCEEDED.value: "Retry it tomorrow, when the daily budget resets.",
    ErrorCode.AI_CREDIT_EXHAUSTED.value: "Retry it later; Kuinn support is on it.",
    ErrorCode.AI_PROVIDER_KEY_INVALID.value: "Retry it later; Kuinn support is on it.",
    ErrorCode.NOT_FOUND.value: "Nothing to do: the product is gone.",
    ErrorCode.CRITICAL_FACT_MISSING.value: "Add the missing fact to the product, then retry it.",
    ErrorCode.REQUIRED_FIELD_MISSING.value: "Add the missing fact to the product, then retry it.",
    ErrorCode.VALIDATION_FAILED.value: "Fix the product's data, then retry it.",
    ErrorCode.IMAGE_NON_COMPLIANT.value: "Answer the question on the photo, then retry it.",
}
_TRANSIENT_STEP: Final = "Retry it; the problem was temporary."
_FALLBACK_STEP: Final = "Retry it. If it fails again, contact Kuinn support."


def reason_for(code: str) -> str:
    """The seller-facing reason of a failed row (1..1000 characters, the 0046 CHECK)."""
    return _REASONS.get(code, _FALLBACK_REASON)


def next_step_for(code: str | None) -> str:
    if code is None:
        return _FALLBACK_STEP
    if code in TRANSIENT_CODES:
        return _NEXT_STEPS.get(code, _TRANSIENT_STEP)
    return _NEXT_STEPS.get(code, _FALLBACK_STEP)


def backoff(attempts: int) -> timedelta:
    """The wait before the next try, after `attempts` tries (1 or more)."""
    tries = max(1, attempts)
    return timedelta(seconds=min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (tries - 1)))


@dataclass(frozen=True, slots=True)
class Settled:
    """What a row becomes when its generation ends."""

    state: RowState
    error_code: str | None = None
    retryable: bool | None = None
    message: str | None = None
    skip_reason: str | None = None
    next_attempt_at: datetime | None = None


def settle(
    job_status: str,
    error_code: str | None,
    attempts: int,
    *,
    newest: bool,
    now: datetime,
    report_retryable: bool | None = None,
) -> Settled | None:
    """The row's end (module docstring); None while the job is not terminal. `report_retryable`
    is the job report's own `retryable`: an explicit False keeps a transient code from retrying
    (the generation's unconfirmed key refusal is `MODEL_UNAVAILABLE`, not retryable), except for
    `ALWAYS_TRANSIENT` (the reaper's `JOB_TIMEOUT` says False because the job had no attempt
    left, while the row's retry is a new job)."""
    if job_status not in TERMINAL_JOB_STATES:
        return None
    if job_status in DRAFTED_JOB_STATES:
        return Settled("drafted")
    if job_status == "cancelled":
        return Settled("skipped", skip_reason="cancelled")
    if not newest:  # a later generation of the same listing took it over
        return Settled("skipped", skip_reason="superseded")
    code = (
        error_code
        if error_code is not None and _CODE.fullmatch(error_code)
        else ErrorCode.INTERNAL_ERROR.value
    )
    transient = code in TRANSIENT_CODES and (
        code in ALWAYS_TRANSIENT or report_retryable is not False
    )
    if transient and attempts < MAX_TRIES:
        return Settled(
            "queued",
            error_code=code,
            retryable=True,
            message=reason_for(code),
            next_attempt_at=now + backoff(attempts),
        )
    return Settled("failed", error_code=code, retryable=transient, message=reason_for(code))


def outcome(counts: Mapping[str, int], *, driver_live: bool, retry_pending: bool) -> Outcome:
    """The batch's state from its row counts. `retry_pending`: a queued row waits for its retry
    (`next_attempt_at` set), so the run is not over even with no driver."""
    live = counts.get("drafting", 0) > 0 or driver_live or retry_pending
    if live:
        return "running"
    if counts.get("queued", 0) > 0:
        return "stopped"  # rows the budget (or the AI pause) left unsent; "retry" sends them
    failed = counts.get("failed", 0)
    if failed and failed == sum(counts.values()):
        return "failed"
    if failed:
        return "partial"
    return "succeeded"
