"""v2-1 Week 1 slice, tester attacks (AC4, AC6, AC7, AC11).

- Proof 1, whole call: with `LISTING_HEALTH_ENABLED` off (or the tenant outside the pilot) the
  status sync's Amazon request is the V1 one on every recorded part (method, raw path, raw
  query, empty body), pinned to the V1 literals, and the read the sync hands on is the one a
  plain V1 `get_listing` returns.
- Proof 2 with the real `listing_snapshots.record`: whatever database or value error the snapshot
  repository raises (the latest-row read or every insert), the sync outcome is the switch-off
  one and `apply_sync` has run first.
- The normaliser is total on arbitrary JSON (Hypothesis): it never raises, every jsonb column
  fits its cap and the digest is deterministic; the digest ignores offers, statuses, issues and
  the offer/stock attributes on raw Amazon bodies.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.snapshots import SNAPSHOT_COLUMN_MAX_TEXT
from app.core.config import get_settings
from app.services import listing_snapshots
from app.workers import status_sync as worker
from app.workers.readers import ReaderView
from app.workers.registry import JobContext
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mkos_schemas.enums import JobKind
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from tests.adapters.amazon_support import SELLER, amazon_adapter
from tests.support.fake_marketplace import build_fake

TENANT = uuid.UUID("00000000-0000-4000-8000-00000000ab01")
OTHER = uuid.UUID("00000000-0000-4000-8000-00000000ab02")
LISTING = uuid.UUID("00000000-0000-4000-8000-00000000ab03")
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000ab04")
MARKET = "A21TJRUUN4KGV"
SKUS = ("SKU-P", "SKU/C 1")  # a child SKU that needs quoting in the path
V1_QUERY = "marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cattributes%2Cissues"
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
REAL_RECORD = listing_snapshots.record


class _NoListings:
    """v2-5: the fix-verify hook reads the listing first; none here, so it records nothing."""

    async def get(self, listing_id: object) -> None:
        return None


_NO_LISTINGS = _NoListings()


def _v1_raw_path(sku: str) -> str:
    from urllib.parse import quote

    return f"/listings/2021-08-01/items/{quote(SELLER, safe='')}/{quote(sku, safe='')}"


class _Harness:
    def __init__(self) -> None:
        self.app = build_fake()
        for sku in SKUS:
            self.app.state.fake.spapi_items[(SELLER, sku)] = {
                "productType": "KURTA",
                "attributes": {"item_name": [{"value": f"Kurta {sku}"}]},
                "issues": [],
            }
            self.app.state.fake.spapi_summary[sku] = "BUYABLE"
        self.log: list[str] = []
        self.reads: list[Any] = []

    def gets(self) -> list[dict[str, Any]]:
        return [c for c in self.app.state.fake.calls if c["method"] == "GET"]


def _install(h: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Listing:
        id = LISTING
        status = "published"
        live_confirmed_at = None
        last_published_at = None
        paused_at = None
        archived_at = None
        marketplace_account_id = ACCOUNT
        marketplace = "amazon"

    class _Uow:
        class listings:  # noqa: N801
            @staticmethod
            async def get(listing_id: uuid.UUID) -> Any:
                return _Listing()

        class marketplace_accounts:  # noqa: N801
            @staticmethod
            async def active_by_id(account_id: uuid.UUID) -> Any:
                return type("S", (), {"status": "active"})()

        class listing_items:  # noqa: N801
            @staticmethod
            async def for_listing(listing_id: uuid.UUID) -> list[Any]:
                return [
                    type("I", (), {"seller_sku": s, "item_role": r, "live_confirmed_at": None})()
                    for s, r in zip(SKUS, ("parent", "child"), strict=True)
                ]

    @asynccontextmanager
    async def step_one(tenant_id: uuid.UUID) -> AsyncIterator[Any]:
        yield _Uow()

    async def open_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> ReaderView:
        return ReaderView(amazon_adapter(h.app))

    async def apply_sync(
        uow: Any, job_id: uuid.UUID, listing_id: uuid.UUID, reads: Any, *, look: Any
    ) -> Any:
        h.log.append("apply_sync")
        h.reads = list(reads)
        return "decision"

    monkeypatch.setattr(worker, "tenant_uow", step_one)
    monkeypatch.setattr(worker, "open_reader", open_reader)
    monkeypatch.setattr(worker, "apply_sync", apply_sync)
    monkeypatch.setattr(listing_snapshots, "record", REAL_RECORD)


def _switch(
    monkeypatch: pytest.MonkeyPatch, value: str, pilot: frozenset[uuid.UUID] = frozenset()
) -> None:
    s = get_settings().model_copy(
        update={"listing_health_enabled": value, "v2_pilot_tenant_ids": pilot}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: s)


class _Session:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def flush(self) -> None:
        self.log.append("flush")

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.log.append("savepoint")
        try:
            yield
        except BaseException:
            self.log.append("rollback_to_savepoint")
            raise
        self.log.append("release")


class _FailingSnapshots:
    def __init__(self, log: list[str], *, on_latest: Exception | None, on_add: Exception | None):
        self.log, self.on_latest, self.on_add = log, on_latest, on_add

    async def latest_for_skus(self, account_id: uuid.UUID, skus: Any, **readers: Any) -> Any:
        self.log.append("latest_for_skus")
        if self.on_latest is not None:
            raise self.on_latest
        return {}

    async def add_many(self, rows: Any) -> int:
        self.log.append(f"add_many:{len(rows)}")
        if self.on_add is not None:
            raise self.on_add
        return len(rows)


async def _run(h: _Harness, snapshots: Any = None, tenant: uuid.UUID = TENANT) -> Any:
    ctx = JobContext(
        job_run_id=uuid.uuid4(),
        tenant_id=tenant,
        kind=JobKind.LISTING_STATUS_SYNC,
        request_id="req-attack",
        payload={"listing_id": str(LISTING)},
    )
    outcome = await worker.run_listing_status_sync(ctx)
    uow = type(
        "U",
        (),
        {"session": _Session(h.log), "listing_snapshots": snapshots, "listings": _NO_LISTINGS},
    )()
    assert outcome.persist is not None
    await outcome.persist(uow)
    return outcome


# ---- proof 1, the whole recorded call ----


@pytest.mark.parametrize(
    ("value", "pilot"),
    [("off", frozenset()), ("off", frozenset({TENANT})), ("pilot", frozenset({OTHER}))],
)
async def test_off_sync_request_is_v1_on_every_recorded_part(
    monkeypatch: pytest.MonkeyPatch, value: str, pilot: frozenset[uuid.UUID]
) -> None:
    h = _Harness()
    _install(h, monkeypatch)
    _switch(monkeypatch, value, pilot)
    outcome = await _run(h)
    calls = [(c["method"], c["raw_path"], c["query"], c["body_sha256"]) for c in h.gets()]
    assert calls == [("GET", _v1_raw_path(s), V1_QUERY, EMPTY_SHA) for s in SKUS]
    assert outcome.status == "succeeded" and outcome.result == {"skus": 2}
    assert h.log == ["apply_sync"]

    # the sync's reads are the ones a plain V1 adapter read gives
    plain = _Harness()
    adapter = amazon_adapter(plain.app)
    for sku in SKUS:
        plain.app.state.fake.spapi_items[(SELLER, sku)] = h.app.state.fake.spapi_items[
            (SELLER, sku)
        ]
        plain.app.state.fake.spapi_summary[sku] = "BUYABLE"
    v1 = [await adapter.get_listing(s, listing_id=LISTING) for s in SKUS]
    assert [(c["raw_path"], c["query"]) for c in plain.gets()] == [
        (c["raw_path"], c["query"]) for c in h.gets()
    ]
    for read, ref in zip(h.reads, v1, strict=True):
        assert read.snapshot is None
        assert read.state == ref.marketplace_state
        assert read.not_buyable == ref.not_buyable
        assert read.product_type == ref.product_type
        assert getattr(ref, "snapshot", None) is None


# ---- proof 2 with the real snapshot writer ----


_DB_ERRORS = [
    pytest.param(OperationalError("SELECT", {}, Exception("timeout")), None, id="latest-timeout"),
    pytest.param(None, DataError("INSERT", {}, Exception("jsonb cap")), id="insert-data"),
    pytest.param(None, IntegrityError("INSERT", {}, Exception("check")), id="insert-integrity"),
    pytest.param(None, ValueError("bad row"), id="insert-value"),
    pytest.param(
        DataError("SELECT", {}, Exception("x")),
        DataError("INSERT", {}, Exception("y")),
        id="both",
    ),
]


@pytest.mark.parametrize(("on_latest", "on_add"), _DB_ERRORS)
async def test_real_writer_db_errors_never_change_the_sync(
    monkeypatch: pytest.MonkeyPatch, on_latest: Exception | None, on_add: Exception | None
) -> None:
    off = _Harness()
    _install(off, monkeypatch)
    _switch(monkeypatch, "off")
    off_outcome = await _run(off)

    on = _Harness()
    _install(on, monkeypatch)
    _switch(monkeypatch, "pilot", frozenset({TENANT}))
    repo = _FailingSnapshots(on.log, on_latest=on_latest, on_add=on_add)
    outcome = await _run(on, repo)

    assert (outcome.status, outcome.result) == (off_outcome.status, off_outcome.result)
    assert on.log[0] == "apply_sync" and on.log[1] == "flush"
    assert "rollback_to_savepoint" in on.log
    # the outermost (worker) savepoint is always closed by a rollback, never left open
    assert on.log.count("savepoint") == on.log.count("rollback_to_savepoint") + on.log.count(
        "release"
    )
    if on_add is not None and on_latest is None:
        # batch, then one retry per SKU, each in its own savepoint
        assert on.log.count("add_many:2") == 1 and on.log.count("add_many:1") == 2


async def test_real_writer_happy_path_inserts_one_row_per_sku(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    _install(h, monkeypatch)
    _switch(monkeypatch, "on")
    repo = _FailingSnapshots(h.log, on_latest=None, on_add=None)
    outcome = await _run(h, repo)
    assert outcome.result == {"skus": 2}
    assert h.log == [
        "apply_sync",
        "flush",
        "savepoint",
        "latest_for_skus",
        "savepoint",
        "add_many:2",
        "release",
        "release",
    ]


# ---- the normaliser is total (Hypothesis) ----

_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**18), max_value=10**18),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=40),
)
_json = st.recursive(
    _scalars,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=12), inner, max_size=4)
    ),
    max_leaves=30,
)
_issue = st.fixed_dictionaries(
    {},
    optional={
        "code": _json,
        "message": st.one_of(st.text(max_size=60), _json),
        "severity": _json,
        "categories": _json,
        "attributeNames": _json,
        "enforcements": st.one_of(
            _json,
            st.fixed_dictionaries(
                {
                    "actions": st.lists(
                        st.fixed_dictionaries(
                            {
                                "action": st.sampled_from(
                                    ["SEARCH_SUPPRESSED", "LISTING_SUPPRESSED", "OTHER", 7]
                                )
                            }
                        ),
                        max_size=3,
                    ),
                    "exemption": st.one_of(
                        _json,
                        st.fixed_dictionaries(
                            {
                                "status": st.sampled_from(
                                    ["EXEMPT", "EXEMPT_UNTIL_EXPIRY_DATE", "NOT_EXEMPT", None]
                                )
                            }
                        ),
                    ),
                }
            ),
        ),
    },
)
_item = st.fixed_dictionaries(
    {"sku": st.one_of(st.text(min_size=1, max_size=20), _json)},
    optional={
        "summaries": st.one_of(
            _json,
            st.lists(
                st.fixed_dictionaries(
                    {
                        "marketplaceId": st.sampled_from([MARKET, "OTHER", None]),
                        "status": st.one_of(
                            _json, st.lists(st.sampled_from(["BUYABLE", "DISCOVERABLE", "X"]))
                        ),
                        "asin": _json,
                        "productType": _json,
                    }
                ),
                max_size=3,
            ),
        ),
        "attributes": st.one_of(_json, st.dictionaries(st.text(max_size=20), _json, max_size=6)),
        "issues": st.one_of(_json, st.lists(_issue, max_size=4)),
        "offers": st.one_of(
            _json,
            st.lists(
                st.fixed_dictionaries(
                    {
                        "marketplaceId": st.sampled_from([MARKET, "OTHER"]),
                        "offerType": st.sampled_from(["B2C", "B2B", None]),
                        "price": st.one_of(
                            _json,
                            st.fixed_dictionaries(
                                {
                                    "currencyCode": st.sampled_from(["INR", "USD", None]),
                                    "amount": st.one_of(
                                        _scalars, st.sampled_from(["1e3", "-1", "NaN", " 9.5 "])
                                    ),
                                }
                            ),
                        ),
                    }
                ),
                max_size=3,
            ),
        ),
    },
)


def _fits(value: Any) -> bool:
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return "\x00" not in text and len(text.encode("utf-8")) <= SNAPSHOT_COLUMN_MAX_TEXT


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(item=st.one_of(_json, _item))
@example(item=float("nan"))
@example(item={"sku": "A", "attributes": {"x": [float("nan"), float("inf")]}})
def test_normalise_item_is_total_and_every_column_fits(item: Any) -> None:
    original = copy.deepcopy(item)
    snap = normalise_item(item, marketplace_id=MARKET, secrets=("tok-secret",))
    assert repr(item) == repr(original)  # input never mutated (repr, since NaN != NaN)
    if snap is None:
        return
    for column in (snap.attributes, snap.issues, snap.offers, snap.content):
        assert _fits(column)
    assert snap.suppressed is (snap.suppressed_signal is not None)
    again = normalise_item(copy.deepcopy(item), marketplace_id=MARKET, secrets=("tok-secret",))
    assert again is not None
    assert listing_snapshots.content_digest(again) == listing_snapshots.content_digest(snap)


_BASE: dict[str, Any] = {
    "sku": "SKU-1",
    "summaries": [
        {
            "marketplaceId": MARKET,
            "asin": "B0X",
            "productType": "KURTA",
            "status": ["BUYABLE", "DISCOVERABLE"],
        }
    ],
    "attributes": {
        "item_name": [{"value": "Kurta", "marketplace_id": MARKET}],
        "bullet_point": [{"value": "Soft"}],
        "purchasable_offer": [{"our_price": [{"schedule": [{"value_with_tax": 499}]}]}],
        "fulfillment_availability": [{"quantity": 3}],
    },
    "issues": [],
    "offers": [
        {
            "marketplaceId": MARKET,
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": "499"},
        }
    ],
}


@settings(max_examples=150, deadline=None)
@given(
    statuses=st.lists(st.sampled_from(["BUYABLE", "DISCOVERABLE"]), unique=True),
    amount=st.decimals(min_value=0, max_value=10**6, places=2),
    qty=st.integers(min_value=0, max_value=1000),
    issue_code=st.text(min_size=1, max_size=8),
    enforced=st.booleans(),
)
def test_raw_offer_stock_status_and_issue_changes_keep_the_digest(
    statuses: list[str], amount: Any, qty: int, issue_code: str, enforced: bool
) -> None:
    base = normalise_item(copy.deepcopy(_BASE), marketplace_id=MARKET, secrets=())
    item = copy.deepcopy(_BASE)
    item["summaries"][0]["status"] = statuses
    item["offers"][0]["price"]["amount"] = str(amount)
    item["attributes"]["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"] = (
        float(amount)
    )
    item["attributes"]["fulfillment_availability"][0]["quantity"] = qty
    item["issues"] = [
        {
            "code": issue_code,
            "message": "m",
            "enforcements": {"actions": [{"action": "SEARCH_SUPPRESSED"}]} if enforced else {},
        }
    ]
    moved = normalise_item(item, marketplace_id=MARKET, secrets=())
    assert base is not None and moved is not None
    assert listing_snapshots.content_digest(moved) == listing_snapshots.content_digest(base)


def test_title_change_on_raw_body_moves_the_digest() -> None:
    base = normalise_item(copy.deepcopy(_BASE), marketplace_id=MARKET, secrets=())
    item = copy.deepcopy(_BASE)
    item["attributes"]["item_name"][0]["value"] = "Kurta set"
    moved = normalise_item(item, marketplace_id=MARKET, secrets=())
    assert base is not None and moved is not None
    assert listing_snapshots.content_digest(moved) != listing_snapshots.content_digest(base)


def test_session_token_in_issue_message_is_scrubbed_and_suppression_exempt_mix() -> None:
    item = copy.deepcopy(_BASE)
    item["issues"] = [
        {
            "code": "1",
            "message": "token Atza|SECRETTOKEN leaked",
            "enforcements": {
                "actions": [{"action": "SEARCH_SUPPRESSED"}],
                "exemption": {"status": "EXEMPT"},
            },
        },
        {
            "code": "2",
            "message": "m",
            "enforcements": {
                "actions": [{"action": "SEARCH_SUPPRESSED"}],
                "exemption": {"status": "NOT_EXEMPT"},
            },
        },
    ]
    snap = normalise_item(item, marketplace_id=MARKET, secrets=("Atza|SECRETTOKEN",))
    assert snap is not None
    assert "SECRETTOKEN" not in json.dumps(snap.issues)
    assert snap.suppressed and snap.suppressed_signal == "search_suppressed"


def test_out_of_stock_only_is_not_suppressed() -> None:
    item = copy.deepcopy(_BASE)
    item["summaries"][0]["status"] = ["DISCOVERABLE"]
    snap = normalise_item(item, marketplace_id=MARKET, secrets=())
    assert snap is not None and not snap.suppressed and snap.suppressed_signal is None


@pytest.mark.parametrize("hours", [24, 24.0001])
def test_refresh_rule_clock_edge(hours: float) -> None:
    from datetime import timedelta

    from app.repositories.listing_health import LatestSnapshot

    snap = normalise_item(copy.deepcopy(_BASE), marketplace_id=MARKET, secrets=())
    assert snap is not None
    now = datetime(2026, 12, 6, tzinfo=UTC)
    latest = LatestSnapshot(
        id=uuid.uuid4(),
        seller_sku=snap.seller_sku,
        content_digest=listing_snapshots.content_digest(snap),
        statuses=snap.statuses,
        suppressed=snap.suppressed,
        issue_codes=frozenset(),
        price=snap.price,
        fetched_at=now - timedelta(hours=hours),
        content=snap.content,
        attributes=snap.attributes,
    )
    # exactly 24 h old is not "more than 24 h" (D5); a moment later is
    assert listing_snapshots.should_insert(snap, latest, now) is (hours > 24)
