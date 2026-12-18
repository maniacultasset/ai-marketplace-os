"""`open_market_reader`: the read-only marketplace handle of the competitor refresh (v2-6
W3CA-26; CODE-PLAN T22; invariant 1). Built like `app.workers.catalog_readers`.

`MarketReaderView` wraps an adapter and exposes exactly its three market reads plus `aclose`:
no `create_listing`, `update_listing`, `publish_listing` or `get_listing`, no `__getattr__`, and
the wrapped adapter sits in a name-mangled slot. Every read is a GET the adapter gates on the
capability matrix before any network call (`app.adapters.base.market_gate`). Errors come out as
the reader signals, so the refresh job never needs an adapter type:

- an account that refuses (auth) is `AccountInactive`;
- a catalog item the marketplace says does not exist is `AnchorMissing` (the job stores a set
  that says so, never a retry);
- any other failed read (an outage, a throttle past the client's retries, an unexpected reply) is
  `ReadFailed`.

The types the view answers with are the neutral ones of `app.adapters.market`. An adapter with no
market reads (Flipkart, the fake) answers each read with its gate reason, never a call, so no
adapter is refused when opened. The refresh job (`app.workers.market_data`) opens it behind
`LISTING_HEALTH_ENABLED` and `COMPETITORS_ENABLED` (`.importlinter`
`market-data-reader-only`).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence

from app.adapters.base import (
    AdapterError,
    AuthExpired,
    CatalogItemNotFound,
    MarketplaceAdapter,
    NullSink,
)
from app.adapters.capabilities import CapabilityMatrix
from app.adapters.market import CatalogItemRead, MarketRead, PriceRead
from app.workers.readers import AccountInactive, ReadFailed

__all__ = [
    "AccountInactive",
    "AnchorMissing",
    "MarketReaderView",
    "ReadFailed",
    "open_market_reader",
    "set_market_reader_factory",
]

MarketReaderFactory = Callable[[uuid.UUID, uuid.UUID], Awaitable[MarketplaceAdapter]]


class AnchorMissing(Exception):  # noqa: N818 - a signal to the refresh job
    """The marketplace says the listing's catalog item does not exist."""


def _mapped(exc: AdapterError) -> Exception:
    if isinstance(exc, AuthExpired):
        return AccountInactive(type(exc).__name__)
    if isinstance(exc, CatalogItemNotFound):
        return AnchorMissing(type(exc).__name__)
    return ReadFailed(type(exc).__name__)


class MarketReaderView:
    __slots__ = ("__adapter",)

    def __init__(self, adapter: MarketplaceAdapter) -> None:
        self.__adapter = adapter

    def __repr__(self) -> str:
        return "MarketReaderView()"

    async def read_catalog_item(
        self, asin: str, *, capabilities: CapabilityMatrix
    ) -> MarketRead[CatalogItemRead]:
        try:
            return await self.__adapter.read_catalog_item(asin, capabilities=capabilities)
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def search_comparables(
        self,
        keywords: Sequence[str],
        *,
        capabilities: CapabilityMatrix,
        classification_id: str | None = None,
        rank_node: str | None = None,
    ) -> MarketRead[tuple[CatalogItemRead, ...]]:
        try:
            return await self.__adapter.search_comparables(
                keywords,
                capabilities=capabilities,
                classification_id=classification_id,
                rank_node=rank_node,
            )
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def read_competitive_pricing(
        self, asins: Sequence[str], *, capabilities: CapabilityMatrix
    ) -> MarketRead[dict[str, PriceRead]]:
        try:
            return await self.__adapter.read_competitive_pricing(asins, capabilities=capabilities)
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def aclose(self) -> None:
        close = getattr(self.__adapter, "aclose", None)
        if close is not None:
            await close()


async def _default(tenant_id: uuid.UUID, account_id: uuid.UUID) -> MarketplaceAdapter:
    from app.workers.adapters import open_adapter

    return await open_adapter(tenant_id, account_id, sink=NullSink())


_factory: MarketReaderFactory = _default


def set_market_reader_factory(factory: MarketReaderFactory | None) -> None:
    """Tests install an in-process adapter; None restores `open_adapter`."""
    global _factory
    _factory = factory or _default


async def open_market_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> MarketReaderView:
    """The market reader over the account's adapter. An auth refusal while opening is
    `AccountInactive`, any other adapter failure there `ReadFailed`."""
    try:
        adapter = await _factory(tenant_id, account_id)
    except AuthExpired:
        raise AccountInactive(str(account_id)) from None
    except AdapterError as exc:
        raise ReadFailed(type(exc).__name__) from None
    return MarketReaderView(adapter)
