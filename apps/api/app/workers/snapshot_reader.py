"""`open_snapshot_reader`: the read-only marketplace handle of a listing-health scan (P0-3,
M2-02 done-when; DOC 2.11; invariant 1).

`SnapshotReaderView` wraps an adapter and exposes exactly one call, `read_snapshot` (the
adapter contract's typed live read): no create, update, publish or V1 `get_listing`, no
`__getattr__`, and the wrapped adapter sits in a name-mangled slot. The scan's refresh step never
imports the adapter or `open_adapter` itself (`.importlinter` `scan-refresh-snapshot-only`); it
gets a view from here, as the status sync gets a `ReaderView` (`app/workers/readers.py`).

- The adapter opens on the scan lane (`open_adapter(lane="scan")`, Week 1 item 7): the read
  counts in the scan lane's own limiter buckets, so a burst of scans never takes the status
  sync's quota, and the scan lane refuses any write before it is sent.
- `read_snapshot` never raises: a marketplace failure is the contract's `unavailable`
  `SnapshotResult` (the adapter's own), and an adapter error that escapes it is mapped the same.
- Opening: an account that is not `active` is `AccountInactive`; a marketplace with no scan lane
  (Flipkart today) is `SnapshotUnsupported`; a missing account or any other adapter failure is
  `ReadFailed`.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from mkos_schemas.codes import ErrorCode

from app.adapters.base import (
    SNAPSHOT_FAILED,
    AdapterError,
    AuthExpired,
    MarketplaceAdapter,
    MarketplaceDisabled,
    NullSink,
    SnapshotResult,
)
from app.workers.readers import AccountInactive, ReadFailed

__all__ = [
    "SnapshotReaderView",
    "SnapshotUnsupported",
    "open_snapshot_reader",
    "set_snapshot_reader_factory",
]

SnapshotReaderFactory = Callable[[uuid.UUID, uuid.UUID], Awaitable[MarketplaceAdapter]]


class SnapshotUnsupported(Exception):  # noqa: N818 - a signal to the scan
    """The account's marketplace has no scan lane: nothing was unsealed or sent."""


class SnapshotReaderView:
    __slots__ = ("__adapter",)

    def __init__(self, adapter: MarketplaceAdapter) -> None:
        self.__adapter = adapter

    def __repr__(self) -> str:
        return "SnapshotReaderView()"

    async def read_snapshot(
        self, seller_sku: str, *, listing_id: uuid.UUID | None = None
    ) -> SnapshotResult:
        try:
            return await self.__adapter.read_snapshot(seller_sku, listing_id=listing_id)
        except AdapterError as exc:
            code = exc.report.error_code or ErrorCode.MARKETPLACE_UNAVAILABLE
            return SnapshotResult("unavailable", reason=SNAPSHOT_FAILED, error_code=code)

    async def aclose(self) -> None:
        close = getattr(self.__adapter, "aclose", None)
        if close is not None:
            await close()


async def _default(tenant_id: uuid.UUID, account_id: uuid.UUID) -> MarketplaceAdapter:
    from app.workers.adapters import open_adapter

    return await open_adapter(tenant_id, account_id, sink=NullSink(), lane="scan")


_factory: SnapshotReaderFactory = _default


def set_snapshot_reader_factory(factory: SnapshotReaderFactory | None) -> None:
    """Tests install an in-process adapter; None restores `open_adapter` on the scan lane."""
    global _factory
    _factory = factory or _default


async def open_snapshot_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> SnapshotReaderView:
    """The snapshot reader over the account's scan-lane adapter (module docstring)."""
    try:
        return SnapshotReaderView(await _factory(tenant_id, account_id))
    except AuthExpired:
        raise AccountInactive(str(account_id)) from None
    except MarketplaceDisabled:
        raise SnapshotUnsupported(str(account_id)) from None
    except (AdapterError, LookupError) as exc:  # LookupError: the account row is gone
        raise ReadFailed(type(exc).__name__) from None
