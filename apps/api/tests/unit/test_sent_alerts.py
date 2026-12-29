"""V2 week 2 T61: one alert when Amazon does not show what was sent, and when it ends."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.repositories.listing_health import (
    ListingSnapshotRepository,
    SnapshotEventRow,
    SnapshotSide,
    pick_drift_baseline,
)
from app.repositories.submissions import SendRow
from app.services import alert_changes, listing_snapshots, sent_alerts, sent_check, sent_kept
from app.services.monitoring.events import MonitorEventKind, classify
from app.services.monitoring.inbox import SENT_TEXT, event_field, monitor_key
from mkos_schemas.codes import ErrorCode

SENT_AT = datetime(2026, 12, 20, 10, tzinfo=UTC)
ACCOUNT, LISTING, JOB, V1, V2 = (uuid.UUID(int=n) for n in (1, 2, 3, 11, 12))
HERE = "A21TJRUUN4KGV"
SKU = "ALR-1"
KEY = f"monitor|sent_version|CONTENT_DRIFT|sku:{SKU}"
PHOTO = "main_product_image_locator"
RIGHT = {
    "item_name": "Cotton kurta",
    "product_description": "A soft kurta",
    "generic_keyword": "ethnic wear",
    "material": "Cotton",
    "color": "Navy",
}


def _attributes(values: dict[str, str]) -> dict[str, Any]:
    return {k: [{"value": v, "marketplace_id": HERE}] for k, v in values.items()}


def _side(read: Any) -> SnapshotSide:
    side = ListingSnapshotRepository._side(
        [
            read.id,
            read.created_at,
            read.fetched_at,
            read.content_digest,
            read.field_digests,
            read.normalised_errors,
            read.statuses,
            read.suppressed,
            read.offers,
            read.asin,
            None,
        ],
        lambda _offers: None,
    )
    assert side is not None
    return side


def _hours(n: float) -> datetime:
    return SENT_AT + timedelta(hours=n)


class _World:
    """The rows one account has, in memory, and a clock the test moves."""

    def __init__(self, skus: tuple[str, ...] = (SKU,)) -> None:
        self.now = SENT_AT
        self.skus = skus
        self.listing = SimpleNamespace(
            id=LISTING,
            status="published",
            marketplace_state="live",
            archived_at=None,
            paused_at=None,
        )
        self.sends = [SendRow(uuid.uuid4(), LISTING, V1, "create", "live", "key-1", SENT_AT)]
        self.records: dict[str, Any] = {
            "key-1": {
                sku: {
                    "product_type": "KURTA",
                    "attributes": _attributes(RIGHT),
                    "images": [],
                    "paths": {
                        "item_name": ["content.title"],
                        "material": ["attributes.fabric_type"],
                    },
                }
                for sku in skus
            }
        }
        self.reads: list[Any] = []
        self.issues: list[Any] = []
        self.fix: Any = None
        self.asked: list[str] = []

    # what the tests do

    def read(self, at: datetime, *, sku: str | None = None, **changed: str | None) -> None:
        values = {k: v for k, v in {**RIGHT, **changed}.items() if v is not None}
        for one in [sku] if sku else self.skus:
            summary = {"marketplaceId": HERE, "status": ["BUYABLE"], "productType": "KURTA"}
            got = normalise_item(
                {"sku": one, "summaries": [summary], "attributes": _attributes(values)},
                marketplace_id=HERE,
                secrets=(),
            )
            assert got is not None
            row = listing_snapshots._row(
                got, LISTING, None, account_id=ACCOUNT, marketplace="amazon", origin="x", now=at
            )
            self.reads.append(SimpleNamespace(**{**row, "id": uuid.uuid4(), "created_at": at}))

    def photo(self, link: str) -> None:
        """The main photo of the newest read of each item."""
        for sku in self.skus:
            newest = [r for r in self.reads if r.seller_sku == sku][-1]
            newest.attributes = {
                **newest.attributes,
                PHOTO: [{"media_location": link, "marketplace_id": HERE}],
            }

    def daily(self, first: int, last: int, **changed: str | None) -> None:
        for day in range(first, last + 1):
            self.read(_hours(24 * day), **changed)

    def issue(self, key: str, at: datetime, status: str = "open", **kw: Any) -> Any:
        source, field, code, _rest = key.split("|", 3)
        row = SimpleNamespace(
            id=uuid.uuid4(),
            listing_id=LISTING,
            marketplace="amazon",
            source=source,
            field_path=field,
            error_code=code,
            dedupe_key=key,
            status=status,
            first_seen_at=at,
            last_seen_at=at,
            occurrences=1,
            listing_version_id=None,
            message="",
        )
        vars(row).update(kw)
        self.issues.append(row)
        return row

    def changed(self, at: datetime, status: str = "open") -> Any:
        """The alert the pass raises at `at` for the newest read beside the one before it."""
        before, new = [r for r in self.reads if r.created_at <= at][-2:]
        row = SnapshotEventRow(ACCOUNT, new.seller_sku, LISTING, _side(new), _side(before))
        (event,) = classify(row, published_in_window=False)
        assert event.kind is MonitorEventKind.CONTENT_DRIFT
        key = monitor_key(event_field(event), ErrorCode.CONTENT_DRIFT, new.seller_sku)
        return self.issue(key, at, status)

    @property
    def mine(self) -> list[Any]:
        return [i for i in self.issues if i.field_path == "sent_version"]

    async def run(self, hours: float) -> dict[str, Any]:
        self.now = _hours(hours)

        @asynccontextmanager
        async def scope() -> Any:
            yield _Uow(self)

        return await sent_alerts.check_account(
            scope, account_id=ACCOUNT, marketplace="amazon", job_id=JOB
        )


class _Uow:
    """Every repository of the unit of work in one."""

    def __init__(self, world: _World) -> None:
        self.w = world
        for name in (
            "job_runs",
            "listing_items",
            "submissions",
            "listing_issues",
            "listings",
            "listing_snapshots",
            "field_results",
            "optimization_versions",
        ):
            setattr(self, name, self)

    async def db_now(self) -> datetime:
        return self.w.now

    async def published_skus(self, account_id: uuid.UUID) -> dict[str, uuid.UUID]:
        assert account_id == ACCOUNT
        return dict.fromkeys(self.w.skus, LISTING)

    async def sends_of(self, ids: Any) -> dict[uuid.UUID, list[SendRow]]:
        return {LISTING: self.w.sends} if self.w.sends else {}

    async def get_many(self, ids: Any) -> dict[uuid.UUID, Any]:
        return dict.fromkeys(ids, self.w.listing)

    async def for_listings(self, ids: Any) -> list[Any]:
        return [
            SimpleNamespace(id=n, listing_id=LISTING, seller_sku=sku, item_role="child")
            for n, sku in enumerate(self.w.skus)
        ]

    async def newest_of_codes(self, ids: Any, source: str, codes: Any) -> list[Any]:
        newest: dict[str, Any] = {}
        for row in self.w.issues:
            if row.source == source and row.error_code in codes:
                newest[row.dedupe_key] = row
        return list(newest.values())

    async def open_for_source(self, ids: Any, source: str) -> list[Any]:
        return [i for i in self.w.issues if i.source == source and i.status == "open"]

    async def reads_after(
        self, account_id: uuid.UUID, skus: Any, *, after: datetime, fetched_before: Any = None
    ) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for read in sorted(self.w.reads, key=lambda r: r.fetched_at):
            if (
                read.seller_sku in skus
                and after < read.created_at <= self.w.now
                and (fetched_before is None or read.fetched_at <= fetched_before)
            ):
                found[read.seller_sku] = read
        return found

    async def newest_read(
        self,
        account_id: uuid.UUID,
        seller_sku: str,
        *,
        stored_until: datetime | None = None,
        fetched_before: datetime | None = None,
    ) -> Any:
        assert (account_id, fetched_before) == (ACCOUNT, None)
        found = [
            r
            for r in self.w.reads
            if r.seller_sku == seller_sku
            and r.attributes
            and (stored_until is None or r.created_at <= stored_until)
        ]
        return max(found, key=lambda r: r.fetched_at, default=None)

    async def last_publish_at(
        self, listing_ids: Any, *, until: datetime | None = None
    ) -> dict[uuid.UUID, datetime]:
        assert list(listing_ids) == [LISTING]
        ends = [s.responded_at for s in self.w.sends if s.responded_at is not None]
        ends = [at for at in ends if until is None or at <= until]
        return {LISTING: max(ends)} if ends else {}

    async def drift_baselines(
        self,
        account_id: uuid.UUID,
        since: Any,
        *,
        price_of: Any,
        landing_s: int,
        until: datetime | None = None,
    ) -> dict[str, SnapshotSide]:
        assert account_id == ACCOUNT
        out = {}
        for sku, cut in since.items():
            sides = [
                _side(r)
                for r in self.w.reads
                if r.seller_sku == sku and (until is None or r.created_at <= until)
            ]
            picked = pick_drift_baseline(sides, cut, timedelta(seconds=landing_s))
            if picked is not None:
                out[sku] = picked
        return out

    async def get(self, snapshot_id: uuid.UUID) -> Any:
        return next((r for r in self.w.reads if r.id == snapshot_id), None)

    async def open_row(self, listing_id: uuid.UUID, dedupe_key: str) -> Any:
        rows = [i for i in self.w.issues if i.dedupe_key == dedupe_key and i.status == "open"]
        return rows[0] if rows else None

    async def open_for_listing(self, listing_id: uuid.UUID) -> Any:
        return self.w.fix

    async def for_submissions(self, ids: Any) -> list[Any]:
        return []

    async def upsert_open(self, new: Any) -> None:
        assert not [
            i for i in self.w.issues if i.dedupe_key == new.dedupe_key and i.status == "open"
        ]
        row = self.w.issue(new.dedupe_key, self.w.now)
        row.message, row.new = new.message, new

    async def close_open(self, issue_id: uuid.UUID, resolution: str) -> bool:
        (row,) = [i for i in self.w.issues if i.id == issue_id and i.status == "open"]
        row.status, row.resolution = "resolved", resolution
        return True


@pytest.fixture(autouse=True)
def _records(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(keys: Any) -> dict[str, Any]:
        return {k: _CURRENT[0].records[k] for k in keys if k in _CURRENT[0].records}

    monkeypatch.setattr(sent_alerts, "load_sent", load)


_CURRENT: list[Any] = []


def _world(*skus: str) -> _World:
    world = _World(skus or (SKU,))
    _CURRENT[:] = [world]
    return world


def _hidden_fabric(world: _World, days: int = 3) -> None:
    world.read(_hours(1), material=None)
    world.daily(1, days, material=None)


# ---- the acceptance ----


async def test_no_alert_in_hour_one_one_after_72_hours_closed_when_equal() -> None:
    world = _world()
    _hidden_fabric(world)
    assert (await world.run(1))["sent_opened"] == 0
    for hours in (25, 49, 71.9):
        assert (await world.run(hours))["sent_opened"] == 0
    assert world.issues == []
    assert await world.run(72) == {"sent_compared": 1, "sent_opened": 1, "sent_closed": 0}
    (alert,) = world.mine
    assert (alert.dedupe_key, alert.message) == (KEY, SENT_TEXT)
    assert (alert.new.severity, alert.new.auto_fixable, alert.new.value_submitted) == (
        "warning",
        False,
        None,
    )

    world.read(_hours(96), material=None)
    assert (await world.run(97))["sent_opened"] == 0  # still the one, and not raised again
    assert (len(world.mine), alert.last_seen_at) == (1, _hours(72))

    world.read(_hours(120))
    assert (await world.run(121))["sent_closed"] == 1
    assert (alert.status, alert.resolution) == ("resolved", "revalidated_clean")
    assert (await world.run(145))["sent_opened"] == 0


async def test_everything_as_sent_is_no_alert() -> None:
    world = _world()
    world.daily(0, 4)
    assert await world.run(97) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}


# ---- the fewest false alerts ----


async def test_one_odd_read_is_no_alert() -> None:
    world = _world()
    world.daily(0, 3)
    world.read(_hours(95), material=None)
    assert (await world.run(96))["sent_opened"] == 0
    world.read(_hours(110), material=None)  # only 15 hours after
    assert (await world.run(111))["sent_opened"] == 0
    world.read(_hours(116), material=None)
    assert (await world.run(117))["sent_opened"] == 1


async def test_another_field_on_each_read_is_no_alert() -> None:
    world = _world()
    world.read(_hours(48), material=None)
    world.read(_hours(72), color="Red")
    assert (await world.run(73))["sent_opened"] == 0


async def test_a_read_from_before_the_send_says_nothing() -> None:
    world = _world()
    world.read(_hours(-24), material=None)
    world.read(_hours(72), material=None)
    assert (await world.run(73))["sent_opened"] == 0


async def test_an_old_read_says_nothing_of_today() -> None:
    world = _world()
    _hidden_fabric(world)
    assert (await world.run(24 * 3 + 27))["sent_opened"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"paused_at": SENT_AT},
        {"archived_at": SENT_AT},
        {"status": "publishing"},
        {"marketplace_state": "processing"},
    ],
)
async def test_a_listing_that_rests_or_moves_has_no_new_alert(change: dict[str, Any]) -> None:
    world = _world()
    _hidden_fabric(world)
    vars(world.listing).update(change)
    assert (await world.run(73))["sent_opened"] == 0


@pytest.mark.parametrize("outcome", ["pending", "rejected", "error", "partially_accepted"])
async def test_an_unfinished_send_has_no_new_alert(outcome: str) -> None:
    world = _world()
    _hidden_fabric(world)
    world.sends.append(SendRow(uuid.uuid4(), LISTING, V2, "update", outcome, "key-2", _hours(2)))
    assert (await world.run(73))["sent_opened"] == 0


async def test_a_send_without_a_record_has_no_alert() -> None:
    world = _world()
    _hidden_fabric(world)
    world.records = {"key-1": None}
    assert await world.run(73) == {"sent_compared": 0, "sent_opened": 0, "sent_closed": 0}


async def test_a_fix_still_being_checked_tells_first() -> None:
    world = _world()
    _hidden_fabric(world)
    world.fix = SimpleNamespace(state="published")
    assert (await world.run(73))["sent_opened"] == 0
    world.fix = SimpleNamespace(state="proposed")
    assert (await world.run(73))["sent_opened"] == 1


# ---- one problem, one alert ----


async def test_twelve_sizes_give_one_alert_on_the_first_one() -> None:
    world = _world(*(f"ALR-{n:02}" for n in range(12)))
    _hidden_fabric(world)
    assert (await world.run(73))["sent_opened"] == 1
    assert [a.new.dedupe_key for a in world.mine] == [
        monitor_key("sent_version", ErrorCode.CONTENT_DRIFT, "ALR-00")
    ]
    world.read(_hours(96))
    world.read(_hours(96.5), sku="ALR-07", material=None)
    assert (await world.run(97))["sent_closed"] == 0  # one size is still wrong
    world.read(_hours(120))
    assert (await world.run(121))["sent_closed"] == 1


@pytest.mark.parametrize(
    ("key", "status", "extra", "opened"),
    [
        (f"monitor|attributes.fabric_type|CONTENT_DRIFT|sku:{SKU}", "open", {}, 0),
        (f"monitor|attributes.fabric_type|CONTENT_DRIFT|sku:{SKU}", "dismissed", {}, 0),
        (f"monitor|attributes.fabric_type|CONTENT_DRIFT|sku:{SKU}", "resolved", {}, 1),
        ("monitor|attributes.fabric_type|CONTENT_DRIFT|sku:OTHER", "open", {}, 1),
        (f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}", "open", {}, 1),
        (f"monitor|attributes|CONTENT_DRIFT|sku:{SKU}", "open", {}, 1),
        ("amazon_adapter|attributes.fabric_type|MISSING_ATTRIBUTE|1", "open", {}, 0),
        ("amazon_adapter|attributes.fabric_type|MISSING_ATTRIBUTE|1", "resolved", {}, 1),
        (
            "health|attributes.fabric_type|FIX_VERIFY_FAILED|fix:1",
            "open",
            {"listing_version_id": V1},
            0,
        ),
        (
            "health|attributes.fabric_type|FIX_VERIFY_FAILED|fix:1",
            "open",
            {"listing_version_id": V2},
            1,
        ),
    ],
)
async def test_what_another_alert_tells_is_not_told_twice(
    key: str, status: str, extra: dict[str, Any], opened: int
) -> None:
    world = _world()
    _hidden_fabric(world)
    world.issue(key, _hours(30), status, **extra)
    assert (await world.run(73))["sent_opened"] == opened


async def test_a_changed_title_told_by_the_title_alert() -> None:
    world = _world()
    world.daily(0, 3, item_name="Another title")
    row = world.issue(f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}", _hours(30))
    assert (await world.run(73))["sent_opened"] == 0
    row.first_seen_at = _hours(-5)  # from before this send, and still open: it waits for proof
    assert (await world.run(73))["sent_opened"] == 0
    row.status = "dismissed"  # put away before this send: it says nothing of it
    assert (await world.run(73))["sent_opened"] == 1


TOGETHER: list[tuple[dict[str, str | None], str]] = [
    ({"item_name": "Another title", "product_description": "Another text"}, "content.title"),
    ({"item_name": "Another title", "color": "Red"}, "content.title"),
    ({"product_description": "Another text"}, "attributes"),
    ({"product_description": None}, "attributes"),
    ({"generic_keyword": None}, "attributes"),
]


@pytest.mark.parametrize("status", ["open", "dismissed"])
@pytest.mark.parametrize(("change", "field"), TOGETHER)
async def test_one_change_on_amazon_is_one_alert(
    change: dict[str, str | None], field: str, status: str
) -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), **change)
    assert world.changed(_hours(121), status).field_path == field
    assert (await world.run(121))["sent_opened"] == 0
    world.read(_hours(144), **change)
    assert await world.run(145) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}


@pytest.mark.parametrize(("extra", "opened"), [({}, 0), ({"product_description": "New"}, 1)])
async def test_a_title_alert_leaves_out_what_it_does_not_show(
    extra: dict[str, str | None], opened: int
) -> None:
    """Beside an open `attributes` alert the title alert shows the title only: a text that changed
    with the title, and that the other alert does not name, is told by none."""
    world = _world()
    world.daily(0, 3)
    world.read(_hours(96), color="Red")
    assert world.changed(_hours(97)).field_path == "attributes"
    change = {"color": "Red", "item_name": "Another title", **extra}
    world.read(_hours(120), **change)
    assert world.changed(_hours(121)).field_path == "content.title"
    world.read(_hours(144), **change)
    assert (await world.run(145))["sent_opened"] == opened


async def test_a_later_alert_that_tells_it_leaves_one() -> None:
    world = _world()
    world.daily(0, 3, color="Red")
    assert (await world.run(73))["sent_opened"] == 1
    world.read(_hours(96), color="Green")
    assert world.changed(_hours(97)).field_path == "attributes"
    assert (await world.run(97.5))["sent_closed"] == 1
    assert [i.field_path for i in world.issues if i.status == "open"] == ["attributes"]


@pytest.mark.parametrize("gone", [None, "Text of Amazon"])
async def test_an_alert_of_another_field_closes_nothing(gone: str | None) -> None:
    world = _world()
    world.daily(0, 3, product_description=gone)
    assert (await world.run(73))["sent_opened"] == 1
    world.read(_hours(96), product_description=gone, color="Red")
    other = world.changed(_hours(97))
    assert other.field_path == "attributes"
    assert (await world.run(97))["sent_closed"] == 0
    other.status = "dismissed"
    world.daily(5, 18, product_description=gone, color="Red")
    assert await world.run(433) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}
    assert world.mine[0].status == "open"


@pytest.mark.parametrize("status", ["open", "dismissed"])
async def test_an_alert_of_another_field_keeps_none_away(status: str) -> None:
    world = _world()
    world.daily(0, 1, product_description="Text of Amazon")
    world.read(_hours(48), product_description="Text of Amazon", color="Red")
    assert world.changed(_hours(49), status).field_path == "attributes"
    world.read(_hours(72), product_description="Text of Amazon", color="Red")
    assert (await world.run(73))["sent_opened"] == 1


@pytest.mark.parametrize("broken", [False, True])
async def test_an_alert_whose_reads_are_gone_tells_nothing_more(
    broken: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What it named cannot be known any more, so the open alert stays."""
    world = _world()
    world.daily(0, 3, product_description="Text of Amazon")
    assert (await world.run(73))["sent_opened"] == 1
    world.read(_hours(96), product_description="Other text")
    world.changed(_hours(97))
    if broken:

        def unreadable(*_: Any) -> Any:
            raise ValueError

        monkeypatch.setattr(alert_changes, "_read", unreadable)
    else:
        world.reads = world.reads[-1:]
    assert await world.run(97.5) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}


# ---- what the seller did ----


async def test_a_new_send_keeps_it_open_until_amazon_shows_it() -> None:
    world = _world()
    _hidden_fabric(world)
    await world.run(73)
    world.sends = [
        world.sends[0],
        SendRow(uuid.uuid4(), LISTING, V2, "update", "accepted", "key-2", _hours(80)),
    ]
    world.records["key-2"] = world.records["key-1"]
    assert (await world.run(81))["sent_closed"] == 0
    world.read(_hours(82), material=None)
    assert (await world.run(97))["sent_closed"] == 0
    assert len(world.mine) == 1
    world.read(_hours(106))
    assert (await world.run(121))["sent_closed"] == 1


def _sent_again(world: _World, hours: float, **kw: Any) -> None:
    """The seller sends the same values again."""
    outcome, record = kw.get("outcome", "accepted"), kw.get("record", world.records["key-1"])
    key = f"key-{len(world.sends) + 1}"
    row = SendRow(uuid.uuid4(), LISTING, V2, "patch", outcome, key, _hours(hours))
    world.sends.append(row)
    world.records[key] = record


@pytest.mark.parametrize(
    ("change", "field"),
    [({"item_name": "Another title"}, "content.title"), ({"color": "Red"}, "attributes")],
)
async def test_a_content_alert_stays_after_a_send_until_both_sides_are_equal(
    change: dict[str, str | None], field: str
) -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), **change)
    alert = world.changed(_hours(121))
    assert alert.field_path == field
    _sent_again(world, 122)
    assert (await world.run(123))["sent_closed"] == 0  # not read since
    world.read(_hours(144), **change)
    assert await world.run(145.5) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}
    world.daily(7, 9, **change)
    assert await world.run(217) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}
    assert (alert.status, len(world.issues)) == ("open", 1)  # one problem, still one alert
    world.read(_hours(240))
    assert (await world.run(241))["sent_closed"] == 1
    assert (alert.status, alert.resolution) == ("resolved", "revalidated_clean")


async def test_a_content_alert_is_held_by_the_fields_it_names_only() -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    alert = world.changed(_hours(121))
    _sent_again(world, 122)
    world.read(_hours(144), product_description="Another text")
    assert (await world.run(145.5))["sent_closed"] == 1
    assert alert.status == "resolved"


@pytest.mark.parametrize(
    ("record", "status"),
    [
        (None, "resolved"),
        ("gone", "open"),
        ({}, "open"),
        ({SKU: {"attributes": _attributes({"material": "Cotton"})}}, "open"),
        ({"ALR-2": {"attributes": _attributes({"color": "Red"})}}, "open"),
    ],
    ids=[
        "no record is kept",
        "the store gave no answer",
        "nothing of it was sent",
        "the field was never sent",
        "the field of another size was sent",
    ],
)
async def test_a_content_alert_that_cannot_be_compared(record: Any, status: str) -> None:
    """With no record of the send a read after it ends the alert, as before; an unread file, or a
    record that does not hold the field, does not."""
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    alert = world.changed(_hours(121))
    world.sends = []
    _sent_again(world, 122, record=record)
    if record == "gone":
        world.records.clear()
    assert (await world.run(123))["sent_closed"] == 0
    world.read(_hours(144), color="Red")
    await world.run(145.5)
    assert alert.status == status


def _part_of(world: _World, *names: str, images: tuple[str, ...] = ()) -> dict[str, Any]:
    """The record of a send of these attributes only."""
    record = world.records["key-1"][SKU]
    sent = {n: record["attributes"][n] for n in names}
    return {SKU: {**record, "attributes": sent, "images": list(images)}}


async def _named(world: _World, alert: Any) -> set[str]:
    uow: Any = _Uow(world)
    return set(await alert_changes.content_named(uow, alert, ACCOUNT) or ())


BOTH: dict[str, str | None] = {
    "item_name": "Another title",
    "product_description": "Another text",
}


async def _title_and_text(world: _World) -> Any:
    world.daily(0, 4)
    world.read(_hours(120), **BOTH)
    alert = world.changed(_hours(121))
    assert await _named(world, alert) == {"title", "description"}
    return alert


@pytest.mark.parametrize("recorded", [True, False], ids=["only patched", "created unrecorded"])
async def test_a_named_field_kuinn_never_sent_keeps_the_alert_open(recorded: bool) -> None:
    world = _world()
    title = _part_of(world, "item_name")
    if recorded:
        world.sends = [SendRow(uuid.uuid4(), LISTING, V1, "patch", "live", "key-1", SENT_AT)]
        world.records = {"key-1": title}
    else:
        world.records = {"key-1": None}
    alert = await _title_and_text(world)
    _sent_again(world, 122, record=title)
    for day in range(6, 13):
        world.read(_hours(24 * day), product_description="Another text")
        done = await world.run(24 * day + 1)
        assert (done["sent_opened"], done["sent_closed"]) == (0, 0)
    assert (alert.status, len(world.issues)) == ("open", 1)
    world.read(_hours(24 * 13))  # the text is back at what it was before the alert
    assert (await world.run(24 * 13 + 1))["sent_closed"] == 1
    assert (alert.status, alert.resolution) == ("resolved", "revalidated_clean")


async def test_a_named_field_that_is_gone_is_not_back() -> None:
    world = _world()
    world.sends = [SendRow(uuid.uuid4(), LISTING, V1, "patch", "live", "key-1", SENT_AT)]
    world.records = {"key-1": _part_of(world, "item_name")}
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    alert = world.changed(_hours(121))
    _sent_again(world, 122)
    world.read(_hours(144), color=None)
    assert (await world.run(145.5))["sent_closed"] == 0
    assert alert.status == "open"


async def test_a_title_that_moved_in_another_part_is_not_back() -> None:
    """The alert calls it the title; the title text itself never moved."""
    world = _world()
    world.sends = [SendRow(uuid.uuid4(), LISTING, V1, "patch", "live", "key-1", SENT_AT)]
    world.records = {"key-1": _part_of(world, "color")}
    world.daily(0, 4)
    more = [{"value": "Kurta", "language_tag": "hi_IN", "marketplace_id": HERE}]
    for hours in (120, 144):
        world.read(_hours(hours))
        newest = world.reads[-1]
        assert newest.content["title"] == RIGHT["item_name"]
        newest.attributes = {
            **newest.attributes,
            "item_name": [*newest.attributes["item_name"], *more],
        }
    alert = world.issue(f"monitor|attributes|CONTENT_DRIFT|sku:{SKU}", _hours(121))
    assert await _named(world, alert) == {"title"}
    _sent_again(world, 122)
    assert (await world.run(145.5))["sent_closed"] == 0
    assert alert.status == "open"


async def _title_and_photo(world: _World) -> Any:
    world.records["key-1"][SKU]["images"] = [PHOTO]
    for day in range(5):
        world.read(_hours(24 * day))
        world.photo("https://images.example/ours.jpg")
    world.read(_hours(120), item_name="Another title")
    world.photo("https://images.example/other.jpg")
    alert = world.issue(f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}", _hours(121))
    assert await _named(world, alert) == {"title", f"attributes.{PHOTO}"}
    return alert


@pytest.mark.parametrize(
    ("images", "status"), [((), "open"), ((PHOTO,), "resolved")], ids=["title", "title and photo"]
)
async def test_a_photo_ends_the_alert_only_when_it_was_sent_after_it(
    images: tuple[str, ...], status: str
) -> None:
    """A filled place cannot be compared: the send of that very photo answers it."""
    world = _world()
    alert = await _title_and_photo(world)
    _sent_again(world, 122, record=_part_of(world, "item_name", images=images))
    world.read(_hours(144))
    world.photo("https://images.example/other.jpg")
    await world.run(145.5)
    assert alert.status == status


async def test_a_photo_that_is_back_ends_the_alert() -> None:
    world = _world()
    alert = await _title_and_photo(world)
    _sent_again(world, 122, record=_part_of(world, "item_name"))
    world.read(_hours(144))
    world.photo("https://images.example/ours.jpg")
    assert (await world.run(145.5))["sent_closed"] == 1
    assert (alert.status, alert.resolution) == ("resolved", "revalidated_clean")


async def test_a_photo_that_moved_again_after_its_send_is_not_answered() -> None:
    world = _world()
    alert = await _title_and_photo(world)
    _sent_again(world, 122)
    world.read(_hours(144))
    world.photo("https://images.example/hosted.jpg")
    world.read(_hours(168), item_name="Third title")
    world.photo("https://images.example/third.jpg")
    alert.last_seen_at = _hours(169)  # the pass raises the open alert again
    assert await _named(world, alert) == {"title", f"attributes.{PHOTO}"}
    world.read(_hours(192))
    world.photo("https://images.example/third.jpg")
    assert (await world.run(193))["sent_closed"] == 0
    assert alert.status == "open"


async def test_a_sent_field_that_is_never_shown_does_not_hold_the_alert() -> None:
    """How the family is wired up goes out with a full send and has no line in the comparison."""
    world = _world()
    name = "variation_theme"
    record = world.records["key-1"][SKU]
    record["attributes"] |= {name: [{"name": "SIZE/COLOR"}]}
    for day, theme in [*((d, "SIZE/COLOR") for d in range(5)), (5, "COLOR"), (6, "SIZE")]:
        world.read(_hours(24 * day))
        world.reads[-1].attributes = {**world.reads[-1].attributes, name: [{"name": theme}]}
    alert = world.issue(f"monitor|attributes|CONTENT_DRIFT|sku:{SKU}", _hours(121))
    assert await _named(world, alert) == {f"attributes.{name}"}
    _sent_again(world, 122)
    assert (await world.run(145.5))["sent_closed"] == 1
    assert alert.status == "resolved"


async def test_a_content_alert_whose_reads_are_gone_is_held_by_any_difference() -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    alert = world.changed(_hours(121))
    _sent_again(world, 122)
    world.reads.clear()
    world.daily(6, 9, color="Red")
    assert await world.run(217) == {"sent_compared": 1, "sent_opened": 0, "sent_closed": 0}
    world.read(_hours(240))
    assert (await world.run(241))["sent_closed"] == 1
    assert alert.status == "resolved"


async def test_a_partly_taken_send_ends_no_content_alert() -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    alert = world.changed(_hours(121))
    _sent_again(world, 122, outcome="partially_accepted")
    world.read(_hours(144))
    assert (await world.run(145.5))["sent_closed"] == 0
    assert alert.status == "open"


async def test_put_away_by_the_seller_it_stays_away_until_the_next_send() -> None:
    world = _world()
    _hidden_fabric(world)
    await world.run(73)
    world.mine[0].status = "dismissed"
    world.daily(4, 6, material=None)
    assert (await world.run(145))["sent_opened"] == 0
    world.sends.append(SendRow(uuid.uuid4(), LISTING, V2, "update", "live", "key-2", _hours(150)))
    world.records["key-2"] = world.records["key-1"]
    world.daily(7, 10, material=None)
    assert (await world.run(221))["sent_opened"] == 0  # 71 hours after that send
    assert (await world.run(241))["sent_opened"] == 1


async def test_a_partly_read_family_does_not_close_it() -> None:
    world = _world("ALR-1", "ALR-2")
    _hidden_fabric(world)
    await world.run(73)
    world.sends = [SendRow(uuid.uuid4(), LISTING, V2, "update", "live", "key-1", _hours(80))]
    world.read(_hours(96), sku="ALR-1")
    assert (await world.run(97))["sent_closed"] == 0
    world.read(_hours(98), sku="ALR-2")
    assert (await world.run(121))["sent_closed"] == 1


def test_the_wait_is_the_one_of_a_fix() -> None:
    assert timedelta(hours=72) == sent_check.ALERT_AFTER


# ---- the seller keeps what Amazon shows (T66) ----


def _keep(world: _World, at: float, *names: str, sku: str = SKU) -> None:
    """What `sent_keep` stores for the newest read of these attributes."""
    read = [r for r in world.reads if r.seller_sku == sku][-1]
    record = world.records["key-1"][sku]
    for field in sent_check.judge("amazon", record, read, full=True):
        if field.path.removeprefix("attributes.") in names:
            key = sent_kept.kept_key(sku, field)
            world.issue(key, _hours(at), "dismissed", resolved_at=_hours(at))


async def test_a_kept_difference_is_no_alert_and_another_value_is() -> None:
    world = _world()
    world.daily(0, 1, color="Red")
    _keep(world, 25, "color")
    world.daily(2, 5, color="Red")
    assert (await world.run(121))["sent_opened"] == 0
    world.read(_hours(144), color="Green")
    assert (await world.run(145))["sent_opened"] == 0  # one read, as for any difference
    world.read(_hours(168), color="Green")
    assert (await world.run(169))["sent_opened"] == 1


async def test_keeping_one_of_two_leaves_the_alert_open_for_the_other() -> None:
    world = _world()
    world.daily(0, 3, color="Red", material=None)
    assert (await world.run(73))["sent_opened"] == 1
    _keep(world, 74, "color")
    assert (await world.run(75))["sent_closed"] == 0
    _keep(world, 76, "material")
    assert (await world.run(77))["sent_closed"] == 1
    # the seller answered it; "dismissed" would silence every other difference too
    assert (world.mine[0].status, world.mine[0].resolution) == ("resolved", "human_answer")


async def test_a_kept_size_says_nothing_of_another_size() -> None:
    world = _world("ALR-1", "ALR-2")
    world.daily(0, 1, color="Red")
    _keep(world, 25, "color", sku="ALR-1")
    world.daily(2, 3, color="Red")
    assert (await world.run(73))["sent_opened"] == 1
    assert world.mine[0].dedupe_key.endswith("sku:ALR-2")


@pytest.mark.parametrize(("sent", "opened"), [("color", 1), ("material", 0)])
async def test_a_kept_difference_ends_with_the_next_send_of_that_field(
    sent: str, opened: int
) -> None:
    world = _world()
    world.daily(0, 1, color="Red")
    _keep(world, 25, "color")
    record = world.records["key-1"][SKU]
    only = {**record, "attributes": {sent: record["attributes"][sent]}}
    _sent_again(world, 26, record={SKU: only})
    world.daily(2, 5, color="Red")
    assert (await world.run(121))["sent_opened"] == opened


@pytest.mark.parametrize("key", ["attributes", "attributes.color"])
async def test_a_change_alert_that_tells_a_kept_difference_only_ends(key: str) -> None:
    """The pass can raise it after the seller chose: it reads the same change."""
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    _keep(world, 121, "color")
    row = world.issue(f"monitor|{key}|CONTENT_DRIFT|sku:{SKU}", _hours(122))
    assert (await world.run(123))["sent_closed"] == 1
    assert (row.status, row.resolution) == ("resolved", "human_answer")


async def test_a_change_alert_that_tells_more_than_the_kept_difference_stays() -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red", product_description="Another text")
    _keep(world, 121, "color")
    row = world.changed(_hours(122))
    assert (await world.run(123))["sent_closed"] == 0
    assert row.status == "open"


async def test_a_kept_field_does_not_hold_an_alert_from_before_a_send() -> None:
    world = _world()
    world.daily(0, 4)
    world.read(_hours(120), color="Red")
    row = world.changed(_hours(121))
    _sent_again(world, 122)
    world.read(_hours(144), color="Red")
    _keep(world, 145, "color")
    assert (await world.run(146))["sent_closed"] == 1
    assert row.status == "resolved"
