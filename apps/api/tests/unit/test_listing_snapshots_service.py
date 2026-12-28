"""v2-1 T15 (AC6; B2, B7, D5, D6): the snapshot service. The content digest, the D5 write rule,
the `changes` shape, and `record`'s write protection (a batch SAVEPOINT, then one per row; a
broken tenant guard always propagates). A fake unit of work stands in for the database."""

from __future__ import annotations

import dataclasses
import unicodedata
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.registry import snapshot_price
from app.adapters.snapshots import SnapshotRead
from app.db.guard import CrossTenantQueryError
from app.repositories.listing_health import LatestSnapshot
from app.services import listing_snapshots as svc
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy.exc import DataError

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
B2C = {"marketplaceId": "A21TJRUUN4KGV", "offerType": "B2C"}


def snap(sku: str = "SKU-1", **over: Any) -> SnapshotRead:
    content = {
        "title": "Kurta",
        "bullets": ["Soft cotton", "Hand block print"],
        "description": "A kurta.",
        "backend_terms": "kurta cotton",
        "brand": "Test Brand",
        "product_type": "KURTA",
    }
    content.update(over.pop("content", {}))
    attributes = over.pop(
        "attributes", {"item_name": [{"value": "Kurta"}], "color": [{"value": "Red"}]}
    )
    offer_attrs = over.pop("offer_attrs", {"purchasable_offer": [{"our_price": 499}]})
    price = over.pop("price", Decimal("499.00"))
    base = SnapshotRead(
        seller_sku=sku,
        asin="B0TEST0001",
        product_type="KURTA",
        statuses=("BUYABLE", "DISCOVERABLE"),
        suppressed=False,
        suppressed_signal=None,
        attributes={**attributes, **offer_attrs},
        issues=[{"code": "100", "severity": "WARNING", "message": "m"}],
        offers=[{**B2C, "price": {"currencyCode": "INR", "amount": str(price)}}] if price else [],
        price=price,
        content=content,
        digest_basis={"content": content, "attributes": attributes},
    )
    return dataclasses.replace(base, **over)


def latest(
    new: SnapshotRead, *, age: timedelta = timedelta(hours=1), **over: Any
) -> LatestSnapshot:
    base = LatestSnapshot(
        id=uuid.uuid4(),
        seller_sku=new.seller_sku,
        content_digest=svc.content_digest(new),
        statuses=new.statuses,
        suppressed=new.suppressed,
        issue_codes=frozenset(i["code"] for i in new.issues),
        price=new.price,
        fetched_at=NOW - age,
        content=new.content,
        attributes=new.attributes,
        asin=new.asin,
    )
    return dataclasses.replace(base, **over)


# ---- 1, 2, 5: the digest (B2, D6) ----


def test_same_content_same_digest_and_32_bytes() -> None:
    assert svc.content_digest(snap()) == svc.content_digest(snap())
    assert len(svc.content_digest(snap())) == 32


def test_key_order_nfc_and_padding_do_not_move_the_digest() -> None:
    one = snap()
    shuffled_content = dict(reversed(list(one.content.items())))
    nfd = snap(
        content={**shuffled_content, "title": unicodedata.normalize("NFD", "  Kurta Café ")},
        attributes={"color": [{"value": " Red "}], "item_name": [{"value": "Kurta"}]},
    )
    nfc = snap(content={"title": "Kurta Café"})
    assert svc.content_digest(nfd) == svc.content_digest(nfc)


@pytest.mark.parametrize(
    "over",
    [
        {"price": Decimal("599.00")},
        {"statuses": ("DISCOVERABLE",)},
        {"issues": []},
        {"offers": []},
        {"suppressed": True, "suppressed_signal": "search_suppressed"},
        {"offer_attrs": {"purchasable_offer": [{"our_price": 1}]}},  # B2: the offer attribute
        {"offer_attrs": {}},
    ],
)
def test_non_content_changes_keep_the_digest(over: dict[str, Any]) -> None:
    assert svc.content_digest(snap(**over)) == svc.content_digest(snap())


@pytest.mark.parametrize(
    "over",
    [
        {"content": {"title": "New kurta"}},
        {"content": {"bullets": ["Soft cotton", "Screen print"]}},
        {"attributes": {"item_name": [{"value": "Kurta"}], "color": [{"value": "Blue"}]}},
    ],
)
def test_content_changes_move_the_digest(over: dict[str, Any]) -> None:
    assert svc.content_digest(snap(**over)) != svc.content_digest(snap())


_keys = st.text(min_size=1, max_size=8)
_vals = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=10),
    lambda ch: st.lists(ch, max_size=4) | st.dictionaries(_keys, ch, max_size=4),
    max_leaves=20,
)


def _permute(value: Any, rnd: Any) -> Any:
    if isinstance(value, dict):
        keys = list(value)
        rnd.shuffle(keys)
        return {k: _permute(value[k], rnd) for k in keys}
    if isinstance(value, list):
        return [_permute(v, rnd) for v in value]
    return value


@settings(max_examples=200, deadline=None)
@given(attrs=st.dictionaries(_keys, _vals, max_size=6), rnd=st.randoms())
def test_property_digest_stable_under_key_permutation(attrs: dict[str, Any], rnd: Any) -> None:
    one = snap(attributes=attrs)
    two = snap(attributes=_permute(attrs, rnd))
    assert svc.content_digest(one) == svc.content_digest(two)


@pytest.mark.parametrize(
    "attrs",
    [
        # hypothesis seed 9: " " and "\r" both trim to "", so the two keys collide
        {"0": {"0": None, " ": None, "\r": False}},
        {"é": [{"value": 1}], "é": [{"value": 2}]},  # NFC and NFD: the same key
    ],
    ids=["trimmed", "nfc"],
)
def test_keys_that_canonicalise_alike_keep_the_digest_in_any_order(attrs: dict[str, Any]) -> None:
    def flipped(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: flipped(value[k]) for k in reversed(list(value))}
        return value

    one = snap(attributes=attrs)
    two = snap(attributes=flipped(attrs))
    assert svc.content_digest(one) == svc.content_digest(two)


# ---- 3: the D5 write rule ----


def test_no_prior_row_inserts() -> None:
    assert svc.should_insert(snap(), None, NOW) is True


def test_a_newly_named_kuinn_listing_inserts_an_unchanged_young_read() -> None:
    """v2-5 W2-B (CR6): a SKU just brought into Kuinn gets a row naming its listing at once,
    even though its content, statuses and price are unchanged and the latest row is young."""
    new, listing = snap(), uuid.uuid4()
    young = latest(new, age=timedelta(minutes=5))
    assert svc.should_insert(new, young, NOW) is False
    assert svc.should_insert(new, young, NOW, listing_id=listing) is True
    assert svc.should_insert(new, latest(new, listing_id=listing), NOW, listing_id=listing) is (
        False
    )
    # a read that names no listing never inserts on that alone (an unlinked read is not news)
    assert svc.should_insert(new, latest(new, listing_id=listing), NOW, listing_id=None) is False


def test_unchanged_within_24h_skips_and_after_24h_inserts() -> None:
    new = snap()
    assert svc.should_insert(new, latest(new, age=timedelta(hours=23, minutes=59)), NOW) is False
    assert svc.should_insert(new, latest(new, age=timedelta(hours=24, minutes=1)), NOW) is True


@pytest.mark.parametrize(
    "prior",
    [
        {"content_digest": b"\x00" * 32},
        {"statuses": ("DISCOVERABLE",)},
        {"suppressed": True},
        {"issue_codes": frozenset({"100", "200"})},
        {"issue_codes": frozenset()},
        {"price": Decimal("450.00")},
        {"price": None},
    ],
)
def test_each_trigger_alone_inserts(prior: dict[str, Any]) -> None:
    new = snap()
    assert svc.should_insert(new, latest(new, **prior), NOW) is True


def test_the_first_read_after_a_miss_counts_and_the_next_one_does_not() -> None:
    """Unchanged and young, but the newest row is older than the time the item was not found: the
    read is the proof that it is back. Once it is stored, the normal rule goes on."""
    new, missed = snap(), NOW - timedelta(hours=6)
    before = latest(new, created_at=missed - timedelta(minutes=1))
    assert svc.should_insert(new, before, NOW) is False
    assert svc.should_insert(new, before, NOW, missed_at=missed) is True
    after = latest(new, created_at=missed + timedelta(minutes=1))
    assert svc.should_insert(new, after, NOW, missed_at=missed) is False


def test_status_order_is_not_a_change() -> None:
    new = snap()
    assert svc.should_insert(new, latest(new, statuses=("DISCOVERABLE", "BUYABLE")), NOW) is False


# ---- 4: `changes` ----


def test_changes_none_on_first_row() -> None:
    assert svc.changes(snap(), None) is None


def test_changes_empty_when_only_the_age_moved() -> None:
    new = snap()
    assert svc.changes(new, latest(new, age=timedelta(days=2))) == {}


def test_changes_every_field() -> None:
    old = snap()
    new = snap(
        content={"title": "New kurta"},
        attributes={
            "item_name": [{"value": "Kurta"}],
            "color": [{"value": "Blue"}],
            "fabric": [{"value": "Silk"}],
        },
        statuses=("DISCOVERABLE",),
        suppressed=True,
        suppressed_signal="search_suppressed",
        issues=[{"code": "300", "severity": "ERROR", "message": "x"}],
        price=Decimal("599.00"),
    )
    assert svc.changes(new, latest(old)) == {
        "content_paths": ["attributes.color", "attributes.fabric", "title"],
        "statuses": {"from": ["BUYABLE", "DISCOVERABLE"], "to": ["DISCOVERABLE"]},
        "suppressed": {"from": False, "to": True},
        "issues_added": ["300"],
        "issues_cleared": ["100"],
        "price": {"from": "499.00", "to": "599.00"},
    }


def test_changes_price_to_none_and_removed_attribute() -> None:
    old = snap()
    new = snap(price=None, attributes={"item_name": [{"value": "Kurta"}]})
    out = svc.changes(new, latest(old))
    assert out == {"content_paths": ["attributes.color"], "price": {"from": "499.00", "to": None}}


def test_changes_ignore_the_offer_attribute() -> None:
    old = snap()
    new = snap(offer_attrs={"purchasable_offer": [{"our_price": 1}]}, price=Decimal("1"))
    out = svc.changes(new, latest(old))
    assert out == {"price": {"from": "499.00", "to": "1"}}


# ---- the price picker behind the registry ----


def test_snapshot_price_by_marketplace() -> None:
    offers = [{**B2C, "price": {"currencyCode": "INR", "amount": "499.00"}}]
    assert snapshot_price("amazon", offers) == Decimal("499.00")
    assert (
        snapshot_price("amazon", [{**B2C, "price": {"currencyCode": "USD", "amount": "5"}}]) is None
    )
    assert snapshot_price("amazon", "junk") is None
    assert snapshot_price("flipkart", offers) is None


# ---- 6, 7: `record` and its write protection (B7) ----


class FakeSession:
    def __init__(self) -> None:
        self.savepoints = 0
        self.rolled_back = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.savepoints += 1
        try:
            yield
        except BaseException:
            self.rolled_back += 1
            raise


class FakeSnapshots:
    def __init__(self, *, fail: Any = None, prior: dict[str, LatestSnapshot] | None = None) -> None:
        self.fail = fail
        self.prior = prior or {}
        self.rows: list[dict[str, Any]] = []
        self.batches: list[int] = []
        self.price_of: Any = None

    async def latest_for_skus(
        self, account_id: uuid.UUID, skus: Sequence[str], *, price_of: Any, shown_of: Any
    ) -> dict[str, LatestSnapshot]:
        assert account_id == ACCOUNT
        self.price_of = price_of
        return {s: self.prior[s] for s in skus if s in self.prior}

    async def add_many(self, rows: Sequence[dict[str, Any]]) -> int:
        self.batches.append(len(rows))
        if self.fail is not None:
            exc = self.fail(rows)
            if exc is not None:
                raise exc
        self.rows.extend(rows)
        return len(rows)


class FakeUow:
    def __init__(self, snapshots: FakeSnapshots) -> None:
        self.session = FakeSession()
        self.listing_snapshots = snapshots


async def _record(
    uow: FakeUow, items: Sequence[tuple[SnapshotRead, uuid.UUID | None]]
) -> svc.RecordCounts:
    return await svc.record(
        uow,  # type: ignore[arg-type]
        account_id=ACCOUNT,
        marketplace="amazon",
        origin="status_sync",
        items=items,
        now=NOW,
    )


async def test_record_inserts_new_and_skips_unchanged() -> None:
    same = snap("SKU-SAME")
    # the prior row already names the listing (CR6: a newly named listing would insert)
    repo = FakeSnapshots(prior={"SKU-SAME": latest(same, listing_id=LISTING)})
    uow = FakeUow(repo)
    counts = await _record(uow, [(snap("SKU-NEW"), LISTING), (same, LISTING)])
    assert counts == svc.RecordCounts(inserted=1, skipped=1, failed=0)
    (row,) = repo.rows
    assert row["seller_sku"] == "SKU-NEW" and row["listing_id"] == LISTING
    assert row["origin"] == "status_sync" and row["marketplace"] == "amazon"
    assert row["marketplace_account_id"] == ACCOUNT and row["fetched_at"] == NOW
    assert row["changes"] is None and len(row["content_digest"]) == 32
    assert row["statuses"] == ["BUYABLE", "DISCOVERABLE"]
    assert repo.price_of([{**B2C, "price": {"currencyCode": "INR", "amount": "7"}}]) == Decimal("7")


async def test_record_writes_changes_against_the_latest_row() -> None:
    old = snap()
    repo = FakeSnapshots(prior={"SKU-1": latest(old)})
    await _record(FakeUow(repo), [(snap(content={"title": "New"}), None)])
    (row,) = repo.rows
    assert row["changes"] == {"content_paths": ["title"]}
    assert row["listing_id"] is None


async def test_record_nothing_to_write_opens_no_savepoint() -> None:
    same = snap()
    uow = FakeUow(FakeSnapshots(prior={"SKU-1": latest(same)}))
    assert await _record(uow, [(same, None)]) == svc.RecordCounts(0, 1, 0)
    assert uow.session.savepoints == 0


async def test_record_one_bad_row_of_three(log_lines: Any) -> None:
    def fail(rows: Sequence[dict[str, Any]]) -> Exception | None:
        if any(r["seller_sku"] == "SKU-BAD" for r in rows):
            return DataError("INSERT", {}, Exception("value too long"))
        return None

    capture = log_lines()
    repo = FakeSnapshots(fail=fail)
    uow = FakeUow(repo)
    items = [(snap("SKU-A"), None), (snap("SKU-BAD"), None), (snap("SKU-C"), None)]
    counts = await _record(uow, items)
    assert counts == svc.RecordCounts(inserted=2, skipped=0, failed=1)
    assert repo.batches == [3, 1, 1, 1]
    assert [r["seller_sku"] for r in repo.rows] == ["SKU-A", "SKU-C"]
    assert uow.session.savepoints == 4 and uow.session.rolled_back == 2
    lines = [ln for ln in capture.lines() if ln.get("message") == "snapshot.write_failed"]
    assert len(lines) == 1
    assert lines[0]["failed"] == 1 and lines[0]["inserted"] == 2
    assert "SKU-BAD" not in str(lines[0])


async def test_record_value_error_is_caught_per_row() -> None:
    repo = FakeSnapshots(fail=lambda rows: ValueError("bad"))
    counts = await _record(FakeUow(repo), [(snap(), None)])
    assert counts == svc.RecordCounts(inserted=0, skipped=0, failed=1)


async def test_record_cross_tenant_error_propagates() -> None:
    """Guard-must-fail: a broken tenant guard is never swallowed."""
    repo = FakeSnapshots(fail=lambda rows: CrossTenantQueryError("other tenant"))
    with pytest.raises(CrossTenantQueryError):
        await _record(FakeUow(repo), [(snap(), None)])


async def test_record_cross_tenant_error_in_the_retry_propagates() -> None:
    calls = {"n": 0}

    def fail(rows: Sequence[dict[str, Any]]) -> Exception | None:
        calls["n"] += 1
        return DataError("x", {}, Exception()) if calls["n"] == 1 else CrossTenantQueryError("x")

    with pytest.raises(CrossTenantQueryError):
        await _record(FakeUow(FakeSnapshots(fail=fail)), [(snap("A"), None), (snap("B"), None)])


async def test_record_other_errors_propagate() -> None:
    repo = FakeSnapshots(fail=lambda rows: RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        await _record(FakeUow(repo), [(snap(), None)])


async def test_record_duplicate_sku_keeps_the_first() -> None:
    repo = FakeSnapshots()
    counts = await _record(FakeUow(repo), [(snap(), LISTING), (snap(content={"title": "B"}), None)])
    assert counts == svc.RecordCounts(inserted=1, skipped=1, failed=0)
    assert repo.rows[0]["listing_id"] == LISTING


# ---- v2-5 T29 (CR6): a fix's verify read is forced ----


async def test_force_inserts_an_unchanged_young_read() -> None:
    same = snap()
    repo = FakeSnapshots(prior={"SKU-1": latest(same)})
    counts = await svc.record(
        FakeUow(repo),  # type: ignore[arg-type]
        account_id=ACCOUNT,
        marketplace="amazon",
        origin="fix_verify",
        items=[(same, LISTING)],
        now=NOW,
        force=True,
    )
    assert counts == svc.RecordCounts(inserted=1, skipped=0, failed=0)
    assert repo.rows[0]["origin"] == "fix_verify"


async def test_force_is_only_for_a_fix_verify_read() -> None:
    with pytest.raises(ValueError, match="fix_verify"):
        await svc.record(
            FakeUow(FakeSnapshots()),  # type: ignore[arg-type]
            account_id=ACCOUNT,
            marketplace="amazon",
            origin="status_sync",
            items=[(snap(), LISTING)],
            now=NOW,
            force=True,
        )


# ---- V2 week 2, T52: another ASIN is written at once ----


@pytest.mark.parametrize(
    ("before", "after", "written"),
    [("B0A", "B0B", True), ("B0A", "B0A", False), (None, "B0B", False), ("B0A", None, False)],
)
def test_a_changed_asin_is_written(before: str | None, after: str | None, written: bool) -> None:
    """An unknown one is no change: such a read waits for the daily row, as before."""
    new = snap(asin=after)
    assert svc.should_insert(new, latest(new, asin=before), NOW) is written


# ---- V2 week 2, T53: another title or image of Amazon is written at once ----


@pytest.mark.parametrize(
    ("before", "after", "written"),
    [("A", "B", 1), ("A", "A", 0), (None, "B", 0), ("A", None, 0)],
)
async def test_what_amazon_shows_is_written_when_it_changed(
    before: str | None, after: str | None, written: int
) -> None:
    """Both known: the first read after the release waits for the daily row."""

    def offers(title: str | None) -> list[dict[str, Any]]:
        return [] if title is None else [{"offerType": "SHOWN", "title": title}]

    new = snap(offers=offers(after))
    seen: dict[str, Any] = {}

    class Snapshots(FakeSnapshots):
        async def latest_for_skus(self, *args: Any, **readers: Any) -> dict[str, LatestSnapshot]:
            seen.update(readers)
            shown = readers["shown_of"](offers(before))
            return {
                new.seller_sku: dataclasses.replace(
                    latest(new), shown=shown, fetched_at=datetime.now(UTC)
                )
            }

    counts = await _record(FakeUow(Snapshots()), [(new, None)])
    assert counts.inserted == written and "shown_of" in seen


async def test_record_stores_only_the_sku_that_was_missed() -> None:
    a, b = snap("A"), snap("B")
    missed = NOW - timedelta(hours=1)
    old = {s.seller_sku: latest(s, created_at=NOW - timedelta(hours=2)) for s in (a, b)}
    uow = FakeUow(FakeSnapshots(prior=old))
    counts = await svc.record(
        uow,  # type: ignore[arg-type]
        account_id=ACCOUNT,
        marketplace="amazon",
        origin="status_sync",
        items=[(a, None), (b, None)],
        now=NOW,
        missed_at={"A": missed},
    )
    assert (counts.inserted, counts.skipped) == (1, 1)
    (row,) = uow.listing_snapshots.rows
    assert row["seller_sku"] == "A" and row["changes"] == {}  # back as it was: no event from it
