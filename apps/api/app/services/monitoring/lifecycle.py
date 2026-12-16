"""The derived alert lifecycle (V2-W2 design 5.5). Pure.

An alert is a `listing_issues` row; 0047 keeps its status (`open`, `resolved`, `auto_fixed`,
`dismissed`) and adds `acknowledged_at` / `acknowledged_by_user_id`. The API shows:

- `resolved` for a `resolved` or `auto_fixed` row, `dismissed` for a `dismissed` one;
- `acknowledged` for an open row with `acknowledged_at` set, unless it was raised again after
  that (`reraised`): a re-raised row reads `open` again, so a new external change to an
  acknowledged alert is never hidden;
- `open` otherwise.

**Re-raised** is source-aware. A `monitor` row is upserted only on a new transition event (the
pass dedupes by event time), so `last_seen_at > acknowledged_at` is a real re-raise. An adapter
row (`amazon_adapter`, `flipkart_adapter`) is repeated by every status sync while the same
marketplace error persists (`upsert_open` moves `last_seen_at` on each read), so a repeat of
that open row is the same error, never a re-raise; a recurrence after a close is a new row
(`recurrence_of_id`), unacknowledged. Without this, an acknowledged adapter alert would read
`open` again at the next daily sync (a correction to design 2.1 / 5.5).
"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal

__all__ = ["REPEATING_SOURCES", "Lifecycle", "lifecycle", "reraised"]

Lifecycle = Literal["open", "acknowledged", "resolved", "dismissed"]
CLOSED: Final[dict[str, Lifecycle]] = {
    "resolved": "resolved",
    "auto_fixed": "resolved",
    "dismissed": "dismissed",
}
REPEATING_SOURCES: Final = frozenset({"amazon_adapter", "flipkart_adapter"})
"""Sources whose open rows every status sync repeats while the error persists."""


def reraised(source: str, acknowledged_at: datetime | None, last_seen_at: datetime) -> bool:
    """Raised again after it was acknowledged (module docstring); False when never
    acknowledged, and always False for a `REPEATING_SOURCES` row."""
    if acknowledged_at is None or source in REPEATING_SOURCES:
        return False
    return last_seen_at > acknowledged_at


def lifecycle(
    status: str, source: str, acknowledged_at: datetime | None, last_seen_at: datetime
) -> Lifecycle:
    closed = CLOSED.get(status)
    if closed is not None:
        return closed
    if acknowledged_at is not None and not reraised(source, acknowledged_at, last_seen_at):
        return "acknowledged"
    return "open"
