"""V2 week 2 T50: the answer of one change alert names each changed field with the old and the new
value and the time of both reads. The reads are stored through the real normaliser and write rule,
the alert is read through `get_alert`; only the queries are a fake."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
import structlog
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.registry import snapshot_price
from app.api.v1.schemas.monitoring import MonitoringAlertOut
from app.repositories.listing_health import (
    LatestSnapshot,
    ListingSnapshotRepository,
    SnapshotSide,
    adopted_rows,
    pick_drift_baseline,
)
from app.services import alert_changes, listing_snapshots, monitoring_alerts

IN = "A21TJRUUN4KGV"
T = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)
DAY = timedelta(days=1)
SKU, ACCOUNT, LISTING = "SKU-1", uuid.uuid4(), uuid.uuid4()
MAIN = "main_product_image_locator"
PHOTO = "other_product_image_locator_"


def _entry(value: Any) -> list[dict[str, Any]]:
    return [{"value": value, "language_tag": "en_IN", "marketplace_id": IN}]


def _link(name: str) -> list[dict[str, Any]]:
    return [{"media_location": f"https://img.example/{name}.jpg", "marketplace_id": IN}]


BASE: dict[str, Any] = {
    "item_name": _entry("Cotton kurta"),
    "product_description": _entry("Soft"),
    "bullet_point": [*_entry("Pure cotton"), *_entry("Side pockets")],
    "fabric_type": _entry("Cotton"),
    MAIN: _link("front"),
    PHOTO + "1": _link("back"),
    PHOTO + "2": _link("side"),
}


def _item(
    attributes: dict[str, Any], *, asin: str | None, kind: str, price: str, shown: dict[str, Any]
) -> dict[str, Any]:
    summary = {"marketplaceId": IN, "status": ["BUYABLE"], "productType": kind, "asin": asin}
    return {
        "sku": SKU,
        "summaries": [{**summary, **shown}],
        "attributes": attributes,
        "offers": [
            {
                "marketplaceId": IN,
                "offerType": "B2C",
                "price": {"currencyCode": "INR", "amount": price},
            }
        ],
    }


class _Store:
    """The stored reads of one SKU, oldest first, and the queries over them."""

    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.alerts: list[Any] = []
        self.published: list[datetime] = []
        self.passes: list[datetime] = []
        self.calls: list[str] = []

    def read(
        self,
        at: datetime,
        changed: dict[str, Any] | None = None,
        *,
        asin: str | None = "B0A",
        kind: str = "KURTA",
        price: str = "499.00",
        whole: bool = True,
        shown: dict[str, Any] | None = None,
    ) -> Any:
        attributes = {**(BASE if whole else {}), **(changed or {})}
        attributes = {k: v for k, v in attributes.items() if v is not None}
        got = normalise_item(
            _item(attributes, asin=asin, kind=kind, price=price, shown=shown or {}),
            marketplace_id=IN,
            secrets=(),
        )
        assert got is not None
        last = self.rows[-1] if self.rows else None
        latest = last and LatestSnapshot(
            id=last.id,
            seller_sku=SKU,
            content_digest=last.content_digest,
            statuses=tuple(last.statuses),
            suppressed=False,
            issue_codes=frozenset(),
            price=snapshot_price("amazon", last.offers),
            fetched_at=last.fetched_at,
            content=last.content,
            attributes=last.attributes,
            listing_id=LISTING,
            asin=last.asin,
            missing_facts=(last.changes or {}).get("missing_facts", {}),
        )
        row = listing_snapshots._row(
            got, LISTING, latest, account_id=ACCOUNT, marketplace="amazon", origin="x", now=at
        )
        # as the database gives it back
        stored = json.loads(json.dumps({k: row[k] for k in ("attributes", "content", "changes")}))
        self.rows.append(SimpleNamespace(**{**row, **stored}, id=uuid.uuid4(), created_at=at))
        return self.rows[-1]

    def raised(self, at: datetime, field: str = "attributes", **kw: Any) -> Any:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "listing_id": LISTING,
            "marketplace": "amazon",
            "source": "monitor",
            "error_code": "CONTENT_DRIFT",
            "error_class": "content_error",
            "marketplace_code": None,
            "severity": "warning",
            "field_path": field,
            "dedupe_key": f"monitor|{field}|CONTENT_DRIFT|sku:{SKU}",
            "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
            "occurrences": 1,
            "first_seen_at": at,
            "last_seen_at": at,
            "status": "open",
            "acknowledged_at": None,
            "acknowledged_by_user_id": None,
            "resolution": None,
            "resolved_at": None,
            "created_at": at,
        }
        self.alerts.append(SimpleNamespace(**{**values, **kw}))
        return self.alerts[-1]

    # ---- the queries ----

    async def get_by_id(self, alert_id: uuid.UUID) -> Any:
        return next((a for a in self.alerts if a.id == alert_id), None)

    async def acknowledge(self, alert_id: uuid.UUID, user_id: uuid.UUID) -> Any:
        row = await self.get_by_id(alert_id)
        row.acknowledged_at, row.acknowledged_by_user_id = row.last_seen_at, user_id
        return row

    async def alerts_page(self, **kw: Any) -> Any:
        return self.alerts, False

    async def open_row(self, listing_id: uuid.UUID, key: str) -> Any:
        return next((a for a in self.alerts if a.dedupe_key == key and a.status == "open"), None)

    async def get(self, one: uuid.UUID) -> Any:
        if one == LISTING:
            return SimpleNamespace(id=one, marketplace="amazon", marketplace_account_id=ACCOUNT)
        return next((r for r in self.rows if r.id == one), None)

    async def newest_read(
        self, account: Any, sku: str, *, stored_until: Any = None, fetched_before: Any = None
    ) -> Any:
        assert (account, sku) == (ACCOUNT, SKU)
        self.calls.append("newest_read")
        found = [
            r
            for r in self.rows
            if r.attributes
            and (stored_until is None or r.created_at <= stored_until)
            and (fetched_before is None or r.fetched_at < fetched_before)
        ]
        return found[-1] if found else None

    async def last_publish_at(self, listing_ids: Any, *, until: datetime) -> Any:
        done = [at for at in self.published if at <= until]
        return {LISTING: max(done)} if done else {}

    async def drift_baselines(self, account: Any, since: Any, *, until: datetime, **kw: Any) -> Any:
        sides = [
            SnapshotSide(
                snapshot_id=r.id,
                created_at=r.created_at,
                fetched_at=r.fetched_at,
                content_digest=r.content_digest,
                field_digests=r.field_digests,
                normalised_errors=(),
                statuses=(),
                suppressed=False,
                price=None,
            )
            for r in self.rows
            if r.created_at <= until
        ]
        landing = timedelta(seconds=kw["landing_s"])
        picked = pick_drift_baseline(adopted_rows(sides, None), since[SKU], landing)
        return {} if picked is None else {SKU: picked}

    async def asin_history(self, account: Any, skus: Any) -> Any:
        return {SKU: [(r.created_at, r.asin) for r in self.rows]}

    async def shown_history(self, account: Any, skus: Any, *, shown_of: Any) -> Any:
        return {SKU: [(r.created_at, shown_of(r.offers)) for r in self.rows]}

    async def missing_facts_history(self, account: Any, skus: Any) -> Any:
        noted = [(r.created_at, (r.changes or {}).get("missing_facts")) for r in self.rows]
        return {SKU: [(at, n) for at, n in noted if n]}

    async def monitor_watermarks(self, account: Any, *, since: datetime) -> Any:
        return self.passes


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    one = _Store()

    @asynccontextmanager
    async def uow(*args: Any, **kw: Any) -> Any:
        yield SimpleNamespace(
            listing_issues=one, listing_snapshots=one, listings=one, job_runs=one, health_scans=one
        )

    monkeypatch.setattr(monitoring_alerts, "tenant_uow", uow)
    return one


WHO: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())


async def _told(alert: Any) -> MonitoringAlertOut:
    return MonitoringAlertOut.model_validate(await monitoring_alerts.get_alert(WHO, alert.id))


def _short(out: MonitoringAlertOut) -> list[tuple[str, str, list[str] | str, list[str] | str]]:
    """`(field, label, before, after)`, a side without texts as its state."""
    return [
        (c.field, c.label, c.before.texts or c.before.state, c.after.texts or c.after.state)
        for c in out.changes or []
    ]


async def test_a_description_change_names_the_field_and_both_texts(store: _Store) -> None:
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=1), {"product_description": _entry("Hard")})
    out = await _told(store.raised(T))
    # one change, though the text is stored in two places
    assert _short(out) == [("content.description", "Description", ["Soft"], ["Hard"])]
    assert out.changes is not None and out.changes_cut is False
    (one,) = out.changes
    assert (one.kind, one.before.state, one.after.state) == ("text", "known", "known")
    assert (one.before.read_at, one.after.read_at) == (T - 2 * DAY, T - timedelta(hours=1))
    assert one.before.cut is one.after.cut is False


async def test_every_changed_field_is_named_in_the_sellers_words(store: _Store) -> None:
    store.read(T - 2 * DAY)
    changed = {
        "item_name": _entry("Kurta"),
        "bullet_point": [*_entry("Pure cotton"), *_entry("No pockets")],
        "fabric_type": _entry("Viscose"),
        MAIN: _link("other"),
        "care_label_note": _entry("Dry clean"),
    }
    store.rows[-1].attributes["care_label_note"] = _entry("Wash")
    store.read(T - timedelta(hours=1), changed, kind="SHIRT", price="399.00")
    out = await _told(store.raised(T, "content.title"))
    assert _short(out) == [
        ("content.title", "Title", ["Cotton kurta"], ["Kurta"]),
        (
            "content.bullets",
            "Bullet points",
            ["Pure cotton", "Side pockets"],
            ["Pure cotton", "No pockets"],
        ),
        ("product_type", "Product type", ["Kurta (KURTA)"], ["Shirt (SHIRT)"]),
        ("facts.selling_price", "Price", ["INR 499.00"], ["INR 399.00"]),
        (
            "attributes.care_label_note",
            "Product detail (care label note)",
            ["Wash"],
            ["Dry clean"],
        ),
        ("attributes.fabric_type", "Fabric", ["Cotton"], ["Viscose"]),
        (
            "images[0]",
            "Main image",
            ["https://img.example/front.jpg"],
            ["https://img.example/other.jpg"],
        ),
    ]
    assert [c.kind for c in out.changes or []][-1] == "image"


async def test_what_the_alert_rule_ignores_is_not_named(store: _Store) -> None:
    """An attribute that only came or went is Amazon's own merge, never drift."""
    store.read(T - 2 * DAY)
    more = {"product_description": None, "style": _entry("Straight"), "fabric_type": None}
    store.read(T - timedelta(hours=1), more)
    out = await _told(store.raised(T))
    assert _short(out) == [("content.description", "Description", ["Soft"], "none")]


async def test_two_alerts_of_one_listing_do_not_tell_the_same_change(store: _Store) -> None:
    store.read(T - 2 * DAY)
    both = {"item_name": _entry("Kurta"), "product_description": _entry("Hard")}
    store.read(T - timedelta(hours=1), both)
    title = store.raised(T, "content.title")
    assert [c[1] for c in _short(await _told(title))] == ["Title", "Description"]
    rest = store.raised(T)
    assert [c[1] for c in _short(await _told(title))] == ["Title"]
    assert [c[1] for c in _short(await _told(rest))] == ["Description"]


async def test_an_alert_tells_its_own_time_open_or_closed(store: _Store) -> None:
    """Our later send, and any later read, never show as the change of the alert."""
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=1), {"product_description": _entry("Hard")})
    alert = store.raised(T)
    before = _short(await _told(alert))
    store.published.append(T + timedelta(hours=1))
    store.read(T + timedelta(hours=2), {"product_description": _entry("Ours again")})
    assert _short(await _told(alert)) == before
    alert.status, alert.resolution, alert.resolved_at = "resolved", "revalidated_clean", T + DAY
    assert _short(await _told(alert)) == before != []


@pytest.mark.parametrize("third_send", [False, True])
async def test_a_send_after_the_newest_read_never_moves_the_old_value(
    store: _Store, third_send: bool
) -> None:
    """The daily look can raise the alert after a send that no read shows yet. The old value is
    still what the send before that read put there, and what only Kuinn changed is not named."""

    def ours(text: str, *points: str) -> dict[str, Any]:
        bullets = [e for p in points for e in _entry(p)]
        return {"product_description": _entry(text), "bullet_point": bullets}

    store.published = [T - 200 * DAY, T - 30 * DAY]
    store.read(T - 199 * DAY, ours("v1 January", "Pure cotton", "Side pockets"))
    store.read(T - 31 * DAY, ours("v1 January", "Pure cotton", "Side pockets"))
    store.read(T - 29 * DAY, ours("v2 June", "June points"))
    store.read(T - timedelta(hours=9), ours("changed by another", "June points"))
    if third_send:
        store.published.append(T - timedelta(hours=2))
    alert = store.raised(T)
    want = [("content.description", "Description", ["v2 June"], ["changed by another"])]
    assert _short(await _told(alert)) == want
    # and it stays so once the send shows and the alert is closed
    store.read(T + timedelta(hours=20), ours("v3", "June points"))
    alert.status, alert.resolution, alert.resolved_at = "resolved", "revalidated_clean", T + DAY
    assert _short(await _told(alert)) == want


async def test_an_old_read_no_longer_stored_is_said_to_be_not_known(store: _Store) -> None:
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=1), {"product_description": _entry("Hard")})
    del store.rows[0]
    out = await _told(store.raised(T))
    assert _short(out) == [("content.description", "Description", "not_known", ["Hard"])]
    assert out.changes is not None and out.changes[0].before.read_at is None
    # the oldest read left is already the new one
    store.read(T + timedelta(hours=20), {"product_description": _entry("Hard")})
    again = store.raised(T + DAY, "content.title")
    assert _short(await _told(again)) == [("content.title", "Title", "not_known", ["Cotton kurta"])]
    store.rows.clear()
    assert (await _told(again)).changes is None


async def test_a_read_with_nothing_in_it_is_never_shown_as_a_removal(store: _Store) -> None:
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=9), {"product_description": _entry("Hard")})
    store.read(T - timedelta(hours=1), whole=False)
    out = await _told(store.raised(T))
    assert _short(out) == [("content.description", "Description", ["Soft"], ["Hard"])]


async def test_long_texts_and_lists_are_cut_with_a_mark(store: _Store) -> None:
    many = [e for i in range(30) for e in _entry(f"Point {i}")]
    store.read(T - 2 * DAY, {"product_description": _entry("a" * 9_000)})
    store.read(
        T - timedelta(hours=1), {"product_description": _entry("b" * 4_000), "bullet_point": many}
    )
    points, text = (await _told(store.raised(T))).changes or []
    assert (len(points.after.texts), points.after.cut, points.before.cut) == (20, True, False)
    assert (text.before.texts, text.before.cut) == (["a" * 4_000], True)
    assert (text.after.texts, text.after.cut) == (["b" * 4_000], False)


async def test_many_changed_fields_are_cut_with_a_mark(store: _Store) -> None:
    names = [f"detail_{i}" for i in range(60)]
    store.read(T - 2 * DAY, {n: _entry("old") for n in names})
    store.read(T - timedelta(hours=1), {n: _entry("new") for n in names})
    out = await _told(store.raised(T))
    assert out.changes is not None and (len(out.changes), out.changes_cut) == (50, True)


@pytest.mark.parametrize(
    ("old", "new", "want"),
    [
        (
            [{"length": {"value": 10, "unit": "centimeters"}, "marketplace_id": IN}],
            [{"length": {"value": 12, "unit": "centimeters"}, "marketplace_id": IN}],
            (["length 10 centimeters"], ["length 12 centimeters"]),
        ),
        ([{"value": True}], [{"value": False}], (["Yes"], ["No"])),
        # it moved where no text tells it: named, and never shown as JSON or as "no change"
        ([{"value": "A", "language_tag": "en_IN"}], [{"value": "A"}], ("not_known", "not_known")),
        ([{"value": None}], [{"value": "A"}], ("not_known", ["A"])),
        ([{"value": "A", "marketplace_id": "X"}], _entry("B"), ("not_known", ["B"])),
        ({"odd": [[[[[[[["deep"]]]]]]]]}, 7, ("not_known", ["7"])),
    ],
)
async def test_any_stored_shape_gives_a_text_or_not_known(
    store: _Store, old: Any, new: Any, want: Any
) -> None:
    store.read(T - 2 * DAY, {"odd_one": old})
    store.read(T - timedelta(hours=1), {"odd_one": new})
    ((field, _label, before, after),) = _short(await _told(store.raised(T)))
    assert (field, before, after) == ("attributes.odd_one", *want)


async def test_another_product_number_shows_both(store: _Store) -> None:
    store.passes = [T - DAY]
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=26))
    store.read(T - timedelta(hours=1), asin="B0B")
    alert = store.raised(T, "asin")
    out = await _told(alert)
    assert _short(out) == [("asin", "Product number (ASIN)", ["B0A"], ["B0B"])]
    assert out.changes is not None
    assert out.changes[0].before.read_at == T - timedelta(hours=26)
    assert out.changes[0].after.read_at == T - timedelta(hours=1)
    del store.rows[:2]
    assert _short(await _told(alert))[0][2:] == ("not_known", ["B0B"])


@pytest.mark.parametrize(
    ("field", "gone", "want"),
    [
        ("images[0]", {MAIN: None}, ("Main image", ["https://img.example/front.jpg"], "none")),
        (
            "images",
            {PHOTO + "2": None},
            (
                "Other images",
                ["https://img.example/back.jpg", "https://img.example/side.jpg"],
                ["https://img.example/back.jpg"],
            ),
        ),
        ("attributes.fabric_type", {"fabric_type": None}, ("Fabric", ["Cotton"], "none")),
    ],
)
async def test_a_lost_fact_shows_what_it_was(
    store: _Store, field: str, gone: dict[str, Any], want: Any
) -> None:
    store.read(T - 3 * DAY)
    store.read(T - timedelta(hours=25), gone)
    store.read(T - timedelta(hours=1), gone)
    alert = store.raised(T, field)
    out = await _told(alert)
    assert _short(out) == [(field, *want)]
    assert out.changes is not None
    assert out.changes[0].before.read_at == T - 3 * DAY
    assert out.changes[0].after.read_at == T - timedelta(hours=1)
    del store.rows[0]
    assert _short(await _told(alert))[0][2] == "not_known"


@pytest.mark.parametrize(
    ("field", "label", "kind", "old", "new"),
    [
        ("amazon_title", "Title on Amazon", "text", "Kurta", "Kurta by Brand"),
        (
            "amazon_main_image",
            "Main image on Amazon",
            "image",
            "https://img.example/I/71a._SL1500_.jpg?sig=1",
            "https://img.example/I/72b.jpg",
        ),
    ],
)
async def test_what_amazon_shows_itself_before_and_after(
    store: _Store, field: str, label: str, kind: str, old: str, new: str
) -> None:
    """V2 week 2 T53. The seller's own title and image did not move."""

    def shown(value: str) -> dict[str, Any]:
        return {"itemName": value} if kind == "text" else {"mainImage": {"link": value}}

    store.passes = [T - DAY]
    store.read(T - 3 * DAY)
    store.read(T - 2 * DAY, shown=shown(old))
    store.read(T - timedelta(hours=1), shown=shown(new))
    alert = store.raised(T, field)
    store.read(T + timedelta(hours=9), shown=shown("https://img.example/I/later.jpg"))
    out = await _told(alert)
    assert _short(out) == [(field, label, [old], [new])]
    assert out.changes is not None and out.changes[0].kind == kind
    assert out.changes[0].before.read_at == T - 2 * DAY
    assert out.changes[0].after.read_at == T - timedelta(hours=1)
    del store.rows[:2]
    assert _short(await _told(alert))[0][2:] == ("not_known", [new])


async def test_only_the_answer_of_one_alert_carries_the_values(store: _Store) -> None:
    """Not the list; the answer to "mark as seen" does, since the screen puts it in place of the
    alert it read before. Any other alert has none, and asks for no read."""
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=1), {"product_description": _entry("Hard")})
    alert = store.raised(T)
    listed, _next = await monitoring_alerts.list_alerts(
        WHO, listing_id=None, open_only=True, after=None, limit=5
    )
    assert (
        "Hard" not in repr(listed) and MonitoringAlertOut.model_validate(listed[0]).changes is None
    )
    seen = await monitoring_alerts.acknowledge(WHO, alert.id)
    assert "Hard" in repr(seen["changes"]) and "Hard" not in seen["message"]
    store.calls.clear()
    for other in (
        {"error_code": "LISTING_SUPPRESSED", "dedupe_key": f"monitor|listing|X|sku:{SKU}"},
        {"source": "amazon_adapter", "dedupe_key": "amazon_adapter|attributes|CONTENT_DRIFT|1"},
    ):
        assert (await _told(store.raised(T, **other))).changes is None
    assert store.calls == []


async def test_no_value_is_logged_and_a_bad_read_never_hides_the_alert(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.read(T - 2 * DAY)
    store.read(T - timedelta(hours=1), {"product_description": _entry("Hard secret")})
    alert = store.raised(T)

    def broken(*args: Any) -> Any:
        raise ValueError("Hard secret")

    with structlog.testing.capture_logs() as logs:
        assert (await _told(alert)).changes is not None
        assert logs == []
        monkeypatch.setattr(alert_changes, "snapshot_texts", broken)
        out = await _told(alert)
    assert out.changes is None and out.message
    assert logs == [
        {
            "event": "alert.changes_failed",
            "alert_id": str(alert.id),
            "error": "ValueError",
            "log_level": "warning",
        }
    ]


async def test_the_reads_are_asked_of_one_brand_account_and_sku() -> None:
    from sqlalchemy.dialects import postgresql

    tenant, asked = uuid.uuid4(), []

    class _Session:
        def __init__(self) -> None:
            self.info: dict[str, Any] = {}

        async def execute(self, stmt: Any) -> Any:
            asked.append(stmt)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    repo = ListingSnapshotRepository(_Session(), tenant)  # type: ignore[arg-type]
    newest = partial(repo.newest_read, ACCOUNT, SKU)
    assert await newest(stored_until=T) is None and await newest(fetched_before=T) is None
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    until, before = (" ".join(str(s.compile(dialect=dialect)).split()) for s in asked)
    for sql in (until, before):
        assert "listing_snapshots.tenant_id = " in sql and "seller_sku = " in sql
        assert "marketplace_account_id = " in sql and "listing_snapshots.attributes != " in sql
        assert "ORDER BY listing_snapshots.fetched_at DESC, listing_snapshots.id DESC" in sql
    assert "created_at <= " in until and "fetched_at < " not in until
    assert "fetched_at < " in before and "created_at <= " not in before
