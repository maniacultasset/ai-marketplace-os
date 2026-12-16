"""V2-W2 design 5.5: the derived alert lifecycle and `reraised`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.services.monitoring.lifecycle import lifecycle, reraised

T = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "acked", "seen", "want"),
    [
        ("open", None, T, "open"),
        ("open", T, T, "acknowledged"),
        ("open", T, T - timedelta(hours=1), "acknowledged"),
        # raised again after the acknowledgement: open again (never hidden)
        ("open", T, T + timedelta(seconds=1), "open"),
        ("resolved", T, T, "resolved"),
        ("auto_fixed", None, T, "resolved"),
        ("dismissed", None, T, "dismissed"),
    ],
)
def test_lifecycle(status: str, acked: datetime | None, seen: datetime, want: str) -> None:
    assert lifecycle(status, "monitor", acked, seen) == want


def test_reraised() -> None:
    assert not reraised("monitor", None, T)
    assert not reraised("monitor", T, T)
    assert reraised("monitor", T, T + timedelta(microseconds=1))


@pytest.mark.parametrize("source", ["amazon_adapter", "flipkart_adapter"])
def test_an_adapter_rows_daily_repeat_is_never_a_reraise(source: str) -> None:
    """Status sync repeats an open adapter row on every read (`last_seen_at` moves); the same
    persisting error must keep reading `acknowledged`, not flip back to `open` each day."""
    next_sync = T + timedelta(days=1)
    assert not reraised(source, T, next_sync)
    assert lifecycle("open", source, T, next_sync) == "acknowledged"
    assert lifecycle("open", source, None, next_sync) == "open"
    assert lifecycle("resolved", source, T, next_sync) == "resolved"
