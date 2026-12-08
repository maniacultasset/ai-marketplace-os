"""Week 1 item 5 (DOC:302-304): the pure per-row rules of a bulk draft (`bulk_draft.rows`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.services.bulk_draft import rows
from app.services.bulk_draft.ledger import key_for
from mkos_schemas.codes import ErrorCode

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def test_the_retry_constants_read_the_doc_plainly() -> None:
    # DOC:303 "up to 3 times": one try plus three automatic retries, each a new job
    assert rows.MAX_AUTO_RETRIES == 3 and rows.MAX_TRIES == 4
    assert (rows.BACKOFF_BASE_S, rows.BACKOFF_CAP_S) == (60, 900)
    assert rows.ROWS_MARKER == "rows" and rows.ROWS_VERSION == 1


def test_backoff_doubles_and_caps() -> None:
    assert [rows.backoff(n).total_seconds() for n in (0, 1, 2, 3, 4, 10)] == [
        60, 60, 120, 240, 480, 900,
    ]  # fmt: skip


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_live_job_settles_nothing(status: str) -> None:
    assert rows.settle(status, None, 1, newest=True, now=NOW) is None


@pytest.mark.parametrize("status", ["succeeded", "partial"])
def test_a_saved_version_drafts_the_row(status: str) -> None:
    assert rows.settle(status, None, 1, newest=True, now=NOW) == rows.Settled("drafted")


def test_a_cancelled_job_skips_the_row() -> None:
    settled = rows.settle("cancelled", None, 1, newest=True, now=NOW)
    assert settled == rows.Settled("skipped", skip_reason="cancelled")


def test_a_newer_generation_supersedes_the_row() -> None:
    settled = rows.settle("failed", "MODEL_UNAVAILABLE", 1, newest=False, now=NOW)
    assert settled == rows.Settled("skipped", skip_reason="superseded")


@pytest.mark.parametrize("code", sorted(rows.TRANSIENT_CODES))
@pytest.mark.parametrize("attempts", [1, 2, 3])
def test_a_temporary_failure_with_tries_left_waits_for_a_retry(code: str, attempts: int) -> None:
    settled = rows.settle("failed", code, attempts, newest=True, now=NOW)
    assert settled is not None and settled.state == "queued"
    assert settled.retryable is True and settled.error_code == code
    assert settled.next_attempt_at == NOW + rows.backoff(attempts)
    assert settled.message == rows.reason_for(code)


def test_a_temporary_failure_on_the_last_try_is_dead_lettered() -> None:
    settled = rows.settle("dead_letter", "JOB_TIMEOUT", rows.MAX_TRIES, newest=True, now=NOW)
    assert settled is not None
    assert (settled.state, settled.retryable, settled.next_attempt_at) == ("failed", True, None)


@pytest.mark.parametrize(
    "code",
    [
        "GENERATION_FAILED",  # bad data
        "CRITICAL_FACT_MISSING",  # a missing required fact
        "VALIDATION_FAILED",
        "BUDGET_EXCEEDED",  # never retried automatically: real AI spend
        "AI_CREDIT_EXHAUSTED",
        "AI_PROVIDER_KEY_INVALID",
        "INTERNAL_ERROR",
        "NOT_FOUND",
    ],
)
def test_a_permanent_failure_never_retries(code: str) -> None:
    settled = rows.settle("failed", code, 1, newest=True, now=NOW)
    assert settled is not None
    assert (settled.state, settled.retryable, settled.error_code) == ("failed", False, code)
    assert settled.next_attempt_at is None


@pytest.mark.parametrize("code", [None, "", "not-a-code"])
def test_a_missing_or_odd_code_fails_closed(code: str | None) -> None:
    settled = rows.settle("failed", code, 1, newest=True, now=NOW)
    assert settled is not None and settled.state == "failed"
    assert settled.error_code == ErrorCode.INTERNAL_ERROR.value and settled.retryable is False


def test_every_reason_and_step_fits_the_message_check() -> None:
    for code in ErrorCode:
        assert 1 <= len(rows.reason_for(code.value)) <= 1000
        assert rows.next_step_for(code.value)
    assert rows.next_step_for(None)
    assert "tomorrow" in rows.next_step_for("BUDGET_EXCEEDED")
    assert "temporary" in rows.next_step_for("MODEL_UNAVAILABLE")


def _counts(**kw: int) -> dict[str, int]:
    base = dict.fromkeys(rows.ROW_STATES, 0)
    base.update(kw)
    return base


@pytest.mark.parametrize(
    ("counts", "live", "pending", "expected"),
    [
        (_counts(drafting=1, drafted=3), False, False, "running"),
        (_counts(queued=2), True, False, "running"),
        (_counts(queued=1, drafted=2), False, True, "running"),
        (_counts(queued=5, drafted=2), False, False, "stopped"),
        (_counts(drafted=180, failed=20), False, False, "partial"),
        # DOC:304: some rows failed is partial, even when no other row was drafted
        (_counts(failed=3, skipped=1), False, False, "partial"),
        (_counts(failed=20, skipped=180), False, False, "partial"),
        (_counts(failed=3), False, False, "failed"),
        (_counts(drafted=3, skipped=2), False, False, "succeeded"),
        (_counts(skipped=2), False, False, "succeeded"),
    ],
)
def test_outcome(counts: dict[str, int], live: bool, pending: bool, expected: str) -> None:
    assert rows.outcome(counts, driver_live=live, retry_pending=pending) == expected


def test_the_first_try_keeps_the_v2_2_key_and_each_retry_gets_its_own() -> None:
    batch = uuid.UUID(int=7)
    keys = [key_for(batch, n) for n in range(5)]
    assert keys[0] == f"bulk-draft:{batch}"
    assert keys[1:] == [f"bulk-draft:{batch}:{n}" for n in (2, 3, 4, 5)]
    assert len(set(keys)) == 5


def test_backoff_never_negative() -> None:
    assert rows.backoff(-3) == timedelta(seconds=60)


def test_a_report_that_says_not_retryable_is_not_retried() -> None:
    # the generation's unconfirmed key refusal: MODEL_UNAVAILABLE with `retryable: false`
    settled = rows.settle(
        "failed", "MODEL_UNAVAILABLE", 1, newest=True, now=NOW, report_retryable=False
    )
    assert settled is not None
    assert (settled.state, settled.retryable) == ("failed", False)
    retried = rows.settle(
        "failed", "MODEL_UNAVAILABLE", 1, newest=True, now=NOW, report_retryable=True
    )
    assert retried is not None and retried.state == "queued"


def test_the_reapers_timeout_retries_whatever_its_report_says() -> None:
    # the reaper writes `retryable: false` (the job had no attempt left); the row's retry is new
    settled = rows.settle(
        "dead_letter", "JOB_TIMEOUT", 1, newest=True, now=NOW, report_retryable=False
    )
    assert settled is not None and settled.state == "queued"
    assert frozenset({"JOB_TIMEOUT"}) == rows.ALWAYS_TRANSIENT
