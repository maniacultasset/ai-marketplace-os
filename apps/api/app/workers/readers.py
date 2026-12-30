"""`open_reader`: the read-only marketplace handle of the status sync (S21 T19; CP14; AC11;
DATABASE.md:890; invariant 1).

`ReaderView` wraps an adapter and exposes exactly one method, `get_listing`: no `create_listing`,
`update_listing` or `publish_listing`, no `__getattr__`, and the wrapped adapter sits in a
name-mangled slot. A SKU the marketplace does not know reads as None; a failed read raises
`ReadFailed` (the job's transport retry), `AccountRefused` when it was a 403, and an account that refuses to open raises
`AccountInactive`, so the sync never needs the adapter module's types. The sync job and service never import the adapter or `open_adapter` themselves
(`.importlinter` `status-sync-reader-only`); they get a `ReaderView` from here.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from mkos_schemas.publish import ListingResult

from app.adapters.base import (
    AdapterError,
    AuthExpired,
    ListingNotFound,
    MarketplaceAdapter,
    NullSink,
    PermissionDenied,
)
from app.adapters.error_map import ListingRead as ListingRead  # the sync's read type

ReaderFactory = Callable[[uuid.UUID, uuid.UUID], Awaitable[MarketplaceAdapter]]


class ReadFailed(Exception):  # noqa: N818 - a transport signal to the sync job
    """The marketplace read failed (5xx, throttled, auth): retry the sync job."""


class AccountRefused(ReadFailed):
    """The marketplace refuses the account or the app for it (403): a retry in a minute is refused
    too."""


class AccountInactive(Exception):  # noqa: N818 - a signal to the sync job
    """The account refused to open (revoked or `needs_reconnect`): AUTH_EXPIRED, not a retry."""


class ReaderView:
    __slots__ = ("__adapter",)

    def __init__(self, adapter: MarketplaceAdapter) -> None:
        self.__adapter = adapter

    def __repr__(self) -> str:
        return "ReaderView()"

    async def get_listing(
        self, seller_sku: str, *, listing_id: uuid.UUID | None = None, with_snapshot: bool = False
    ) -> ListingResult | None:
        """`with_snapshot` (v2-1 T16) is passed on only when True, so a sync outside the pilot
        makes exactly today's call."""
        try:
            if with_snapshot:
                return await self.__adapter.get_listing(
                    seller_sku, listing_id=listing_id, with_snapshot=True
                )
            return await self.__adapter.get_listing(seller_sku, listing_id=listing_id)
        except ListingNotFound:
            return None
        except PermissionDenied as exc:
            raise AccountRefused(type(exc).__name__) from None
        except AdapterError as exc:
            raise ReadFailed(type(exc).__name__) from None

    async def aclose(self) -> None:
        close = getattr(self.__adapter, "aclose", None)
        if close is not None:
            await close()


async def _default(tenant_id: uuid.UUID, account_id: uuid.UUID) -> MarketplaceAdapter:
    from app.workers.adapters import open_adapter

    return await open_adapter(tenant_id, account_id, sink=NullSink())


_factory: ReaderFactory = _default


def set_reader_factory(factory: ReaderFactory | None) -> None:
    """Tests install an in-process adapter; None restores `open_adapter`."""
    global _factory
    _factory = factory or _default


async def open_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> ReaderView:
    """The reader over the account's adapter. An auth refusal while opening (the account is not
    `active`) is `AccountInactive`; any other adapter failure there is `ReadFailed`."""
    try:
        return ReaderView(await _factory(tenant_id, account_id))
    except AuthExpired:
        raise AccountInactive(str(account_id)) from None
    except AdapterError as exc:
        raise ReadFailed(type(exc).__name__) from None
