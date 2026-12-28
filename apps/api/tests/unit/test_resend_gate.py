"""V2 week 2 T66: when the last sent version may be sent again, asked first and asked again."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories.submissions import SendRow
from app.services import resend_gate
from app.services.issue_kind import NOT_FOR_SALE
from app.services.monitoring.inbox import STOPS
from app.services.resend_gate import require_sendable
from app.services.sent_answer import SentRefusedError

T0 = datetime(2026, 12, 20, 10, tzinfo=UTC)
LISTING, ACCOUNT, PRODUCT = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
SENT, COPY, OTHER = uuid.UUID(int=11), uuid.UUID(int=12), uuid.UUID(int=13)
SKU = "CHK-1"
TODAY, OLD = b"today", b"old"
TEXT: dict[str, tuple[str, ...]] = {SKU: ("content.title",)}
FACT: dict[str, tuple[str, ...]] = {SKU: ("attributes.fabric_type",)}


def _send(n: int, version: uuid.UUID = SENT, outcome: str = "live") -> SendRow:
    at = None if outcome == "pending" else T0 + timedelta(hours=n)
    kind = "create" if n == 1 else "patch"
    return SendRow(uuid.UUID(int=100 + n), LISTING, version, kind, outcome, f"key-{n}", at)


TRIED = [_send(1), _send(2, COPY, "partially_accepted")]


class _World:
    """One published listing that may be sent again; a test changes one thing."""

    def __init__(self) -> None:
        self.sends = [_send(1)]
        self.digests = {_send(1).id: TODAY}
        self.adopted = False
        self.read = True
        self.alerts: list[Any] = []
        self.item_state: str | None = "live"
        self.side: Any = SimpleNamespace(
            statuses=("BUYABLE", "DISCOVERABLE"),
            suppressed=False,
            enforced={},
            stock=5,
            created_at=T0 + timedelta(days=1),
        )
        self.listing: Any = SimpleNamespace(
            id=LISTING,
            product_id=PRODUCT,
            marketplace="amazon",
            marketplace_account_id=ACCOUNT,
            marketplace_state="live",
            published_version_id=SENT,
            status="published",
        )

    def uow(self) -> Any:
        async def sends_of(_ids: Any) -> Any:
            return {LISTING: self.sends}

        async def facts_digests(ids: Any) -> Any:
            return {i: self.digests[i] for i in ids if i in self.digests}

        async def for_listing(_id: Any) -> Any:
            return [SimpleNamespace(seller_sku=SKU, marketplace_state=self.item_state)]

        async def reads_after(_account: Any, _skus: Any, *, after: datetime) -> Any:
            assert after == T0 + timedelta(hours=1)
            return {SKU: self.side} if self.read else {}

        async def latest_sides_of(_accounts: Any, _skus: Any, **_readers: Any) -> Any:
            return {} if self.side is None else {(ACCOUNT, SKU): self.side}

        async def newest_of_codes(*_a: Any) -> Any:
            return self.alerts

        async def resolve_family(_id: Any) -> Any:
            return ("facts",)

        async def import_rooted(_id: Any) -> bool:
            return self.adopted

        return SimpleNamespace(
            submissions=SimpleNamespace(sends_of=sends_of, facts_digests=facts_digests),
            listing_items=SimpleNamespace(for_listing=for_listing),
            listing_snapshots=SimpleNamespace(
                reads_after=reads_after, latest_sides_of=latest_sides_of
            ),
            listing_issues=SimpleNamespace(newest_of_codes=newest_of_codes),
            product_facts=SimpleNamespace(resolve_family=resolve_family),
            listings=SimpleNamespace(import_rooted=import_rooted),
        )

    async def cause(self, only: Any = FACT, copy: uuid.UUID | None = COPY) -> str | None:
        try:
            await require_sendable(self.uow(), self.listing, only, copy_id=copy)
        except SentRefusedError as exc:
            assert exc.message.endswith(".")
            return str(exc.loc[1])
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(resend_gate, "listing_facts_digest", lambda *_a: TODAY)
    return _World()


@pytest.fixture(params=["first", "tried"])
def either(request: pytest.FixtureRequest, world: _World) -> _World:
    """Both moments: before anything of the copy went out, and after a part of it did."""
    if request.param == "tried":
        world.sends = list(TRIED)
    return world


async def test_nothing_is_in_the_way(either: _World) -> None:
    assert await either.cause() is None
    assert await either.cause(TEXT) is None


async def test_when_it_is_asked_for_there_is_no_copy(world: _World) -> None:
    assert await world.cause(copy=None) is None
    world.read = False
    assert await world.cause(copy=None) == "not_read"


async def test_the_copy_is_the_published_version_after_a_partial_send(world: _World) -> None:
    world.listing.published_version_id = COPY
    assert await world.cause() == "unsent_change"  # not sent, so it cannot be published
    world.sends = list(TRIED)
    assert await world.cause() is None


@pytest.mark.parametrize("published", [None, OTHER])
async def test_another_version_is_published(either: _World, published: uuid.UUID | None) -> None:
    either.listing.published_version_id = published
    assert await either.cause() == "unsent_change"


@pytest.mark.parametrize("sends", [[], [_send(1), _send(2, OTHER)], [_send(1, SENT, "pending")]])
async def test_the_last_send_is_not_the_published_one(world: _World, sends: Any) -> None:
    world.sends = sends
    assert await world.cause() == "unsent_change"


async def test_the_marketplace_works_on_it_or_was_not_read(world: _World) -> None:
    world.listing.marketplace_state = "processing"
    assert await world.cause() == "in_review"
    world.listing.marketplace_state = "live"
    world.read = False
    assert await world.cause() == "not_read"
    # after a try, that try is what the marketplace works on: the publish rules speak of it
    world.sends = list(TRIED)
    world.listing.marketplace_state = "processing"
    assert await world.cause() is None


@pytest.mark.parametrize("state", ["removed", "rejected", "inactive"])
async def test_a_listing_the_marketplace_took_down(world: _World, state: str) -> None:
    world.listing.marketplace_state = state
    assert await world.cause() == "stopped"


@pytest.mark.parametrize(
    "changed",
    [
        {"statuses": ("DISCOVERABLE",)},
        {"statuses": (), "stock": 0},  # only out of stock: a person looks first
        {"suppressed": True, "enforced": {"search_hidden": "x"}},
        *({"enforced": {action: "x"}} for action in STOPS),
    ],
)
async def test_an_item_that_is_not_shown_or_sold(either: _World, changed: dict[str, Any]) -> None:
    for name, value in changed.items():
        setattr(either.side, name, value)
    assert await either.cause() == "stopped"


async def test_an_item_that_is_gone(either: _World) -> None:
    either.item_state = "removed"
    assert await either.cause() == "stopped"
    either.item_state, either.side = "live", None
    assert await either.cause() == "stopped"


@pytest.mark.parametrize(
    ("status", "seen", "sku", "expected"),
    [
        ("open", 0, SKU, "stopped"),
        ("open", 0, "CHK-9", None),  # another item of the listing
        ("resolved", 48, SKU, None),
        ("dismissed", 48, SKU, "stopped"),
        ("dismissed", 1, SKU, None),  # a newer read shows the item
    ],
)
async def test_a_warning_that_says_it_is_not_sold(
    either: _World,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    seen: int,
    sku: str,
    expected: str | None,
) -> None:
    monkeypatch.setattr(resend_gate, "row_kind", lambda _row: NOT_FOR_SALE)
    monkeypatch.setattr(resend_gate, "sku_from_key", lambda _key: sku)
    row = SimpleNamespace(status=status, dedupe_key="key", last_seen_at=T0 + timedelta(hours=seen))
    either.alerts = [row]
    assert await either.cause() == expected


async def test_a_detail_of_the_product_changed(either: _World) -> None:
    either.digests = {_send(1).id: OLD}
    assert await either.cause() == "product_changed"
    assert await either.cause(TEXT) == "product_changed"
    either.adopted = True  # its text carries no detail of the product
    assert await either.cause(TEXT) is None
    assert await either.cause(FACT) == "product_changed"
    either.adopted, either.digests = False, {}
    assert await either.cause() == "product_changed"
