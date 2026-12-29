"""`open_catalog_reader`: the read-only marketplace handle of the catalog import (v2-1 T21; AC12;
invariant 1). Built like `app.workers.readers`.

`CatalogReaderView` wraps an adapter that implements `app.adapters.base.CatalogReader` and
exposes exactly its four reads plus `aclose`: no `create_listing`, `update_listing`,
`publish_listing` or `get_listing`, no `__getattr__`, and the wrapped adapter sits in a
name-mangled slot. Errors come out as the reader signals, so the import job never needs an adapter
type: an account that must sign in again (auth) is `AccountInactive`, one the marketplace refuses
(403) is `AccountRefused`, an export that is not the expected report is `ExportUnreadable`, any
other failed read is `ReadFailed` (the job's retry). An adapter
that cannot read a whole catalog (Flipkart) is refused when opened (`NotCatalogReadable`). The
types the view answers with are the neutral ones of `app.adapters.snapshots`.

The catalog import job (`app.workers.catalog_import`) opens it behind `LISTING_HEALTH_ENABLED`
and `CATALOG_IMPORT_ENABLED` (`.importlinter` `catalog-import-reader-only`).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence

from app.adapters.base import (
    AdapterError,
    AuthExpired,
    CatalogExportUnreadable,
    CatalogReader,
    MarketplaceAdapter,
    NullSink,
    PermissionDenied,
)
from app.adapters.snapshots import CatalogExport, ExportStatus, ListingsBatch, ReadBudget
from app.workers.readers import AccountInactive, ReadFailed

__all__ = [
    "AccountInactive",
    "AccountRefused",
    "CatalogReaderView",
    "ExportUnreadable",
    "NotCatalogReadable",
    "ReadFailed",
    "open_catalog_reader",
    "set_catalog_reader_factory",
]

CatalogReaderFactory = Callable[[uuid.UUID, uuid.UUID], Awaitable[MarketplaceAdapter]]


class AccountRefused(ReadFailed):
    """The marketplace refuses the account or the app for it (403): a retry in a minute is refused
    too."""


class ExportUnreadable(Exception):  # noqa: N818 - a signal to the import job
    """The catalog export is not the expected report (another locale, not UTF-8): not a retry."""


class NotCatalogReadable(Exception):  # noqa: N818 - a signal to the import job
    """The account's marketplace adapter cannot read a whole catalog (Flipkart)."""


def _mapped(exc: AdapterError) -> Exception:
    if isinstance(exc, AuthExpired):
        return AccountInactive(type(exc).__name__)
    if isinstance(exc, PermissionDenied):
        return AccountRefused(type(exc).__name__)
    if isinstance(exc, CatalogExportUnreadable):
        return ExportUnreadable(type(exc).__name__)
    return ReadFailed(type(exc).__name__)


class CatalogReaderView:
    __slots__ = ("__adapter",)

    def __init__(self, adapter: CatalogReader) -> None:
        self.__adapter = adapter

    def __repr__(self) -> str:
        return "CatalogReaderView()"

    async def start_catalog_export(self) -> str:
        try:
            return await self.__adapter.start_catalog_export()
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        try:
            return await self.__adapter.catalog_export_status(export_id)
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def read_catalog_export(self, document_id: str) -> CatalogExport:
        try:
            return await self.__adapter.read_catalog_export(document_id)
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def read_listings(self, skus: Sequence[str], *, budget: ReadBudget) -> ListingsBatch:
        try:
            return await self.__adapter.read_listings(skus, budget=budget)
        except AdapterError as exc:
            raise _mapped(exc) from None

    async def aclose(self) -> None:
        close = getattr(self.__adapter, "aclose", None)
        if close is not None:
            await close()


async def _default(tenant_id: uuid.UUID, account_id: uuid.UUID) -> MarketplaceAdapter:
    from app.workers.adapters import open_adapter

    return await open_adapter(tenant_id, account_id, sink=NullSink())


_factory: CatalogReaderFactory = _default


def set_catalog_reader_factory(factory: CatalogReaderFactory | None) -> None:
    """Tests install an in-process adapter; None restores `open_adapter`."""
    global _factory
    _factory = factory or _default


async def open_catalog_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> CatalogReaderView:
    """The catalog reader over the account's adapter. An auth refusal while opening is
    `AccountInactive`, a 403 `AccountRefused`, any other adapter failure there `ReadFailed`, and an
    adapter that is not a `CatalogReader` is closed and refused with `NotCatalogReadable`."""
    try:
        adapter = await _factory(tenant_id, account_id)
    except AuthExpired:
        raise AccountInactive(str(account_id)) from None
    except PermissionDenied as exc:
        raise AccountRefused(type(exc).__name__) from None
    except AdapterError as exc:
        raise ReadFailed(type(exc).__name__) from None
    if not isinstance(adapter, CatalogReader):
        close = getattr(adapter, "aclose", None)
        if close is not None:
            await close()
        raise NotCatalogReadable(str(account_id))
    return CatalogReaderView(adapter)
