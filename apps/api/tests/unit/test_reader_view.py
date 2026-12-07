"""S21 T19 (AC11; CP14; DATABASE.md:890): the status sync's marketplace handle reads only."""

from __future__ import annotations

import pytest
from app.adapters.base import RateLimited
from app.adapters.fake import FakeAdapter
from app.workers.readers import ReaderView, ReadFailed
from mkos_schemas.errors import ErrorReport


def test_sync_uses_reader_only() -> None:
    view = ReaderView(FakeAdapter("amazon"))
    public = {name for name in dir(view) if not name.startswith("_")}
    assert public == {"get_listing", "aclose"}
    for name in ("create_listing", "update_listing", "publish_listing", "_adapter", "__getattr__"):
        assert not hasattr(type(view), name), name
        with pytest.raises(AttributeError):
            getattr(view, name)
    with pytest.raises(AttributeError):
        view.extra = 1  # type: ignore[attr-defined]


async def test_reader_delegates_and_translates() -> None:
    fake = FakeAdapter("amazon")
    view = ReaderView(fake)
    assert await view.get_listing("NOPE") is None

    async def throttled(*a: object, **k: object) -> object:
        raise RateLimited(ErrorReport(status="failed"))

    fake.get_listing = throttled  # type: ignore[method-assign,assignment]
    with pytest.raises(ReadFailed):
        await view.get_listing("ANY")


# ---- v2-1 T16 (proof 1): `with_snapshot` reaches the adapter only when True ----


class _V1Double:
    """A V1-shaped reader double: its `get_listing` knows no `with_snapshot` (the integration
    doubles look like this), so an off read must not pass the keyword."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def get_listing(self, seller_sku: str, *, listing_id: object = None) -> object:
        self.calls.append((seller_sku, {"listing_id": listing_id}))
        return "read"


class _V2Double(_V1Double):
    async def get_listing(
        self, seller_sku: str, *, listing_id: object = None, with_snapshot: bool = False
    ) -> object:
        self.calls.append((seller_sku, {"listing_id": listing_id, "with_snapshot": with_snapshot}))
        return "read"


async def test_off_read_passes_no_snapshot_keyword() -> None:
    from app.workers.readers import ReaderView

    double = _V1Double()
    view = ReaderView(double)  # type: ignore[arg-type]
    got: object = await view.get_listing("SKU-1")
    off: object = await view.get_listing("SKU-1", with_snapshot=False)
    assert got == off == "read"
    assert double.calls == [("SKU-1", {"listing_id": None})] * 2


async def test_on_read_passes_with_snapshot_true() -> None:
    from app.workers.readers import ReaderView

    double = _V2Double()
    await ReaderView(double).get_listing("SKU-1", with_snapshot=True)  # type: ignore[arg-type]
    assert double.calls == [("SKU-1", {"listing_id": None, "with_snapshot": True})]
