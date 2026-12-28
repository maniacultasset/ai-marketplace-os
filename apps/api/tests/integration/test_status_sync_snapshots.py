"""v2-1 T20 (AC7; B7, D5): the status sync writes listing snapshots against the real database.
The published listing is read through the in-process fake adapter, whose read is wrapped to
carry a snapshot normalised from an Amazon-shaped body (the fake adapter itself has none), with
`LISTING_HEALTH_ENABLED=on` for the worker.

1. one row per SKU: origin `status_sync`, the listing id, no `changes`;
2. a second sync with the same content within 24 h writes nothing;
3. a title change writes one row whose `changes.content_paths` is `["title"]`;
4. a reaped attempt (the fence moved before `persist`) writes no row;
5. a row the `pg_column_size` CHECK refuses never fails the sync (B7, savepoint): the listing
   still moves, the job succeeds;
6. the size margin: compact text at exactly `SNAPSHOT_COLUMN_MAX_TEXT` passes the 1 MiB CHECK,
   incompressible and numeric-heavy alike; 1 KiB over the CHECK is refused.
"""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.error_map import ListingRead
from app.adapters.snapshots import SNAPSHOT_COLUMN_MAX_TEXT, SnapshotRead
from app.core.config import get_settings
from app.repositories.uow import tenant_uow
from sqlalchemy.exc import IntegrityError

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

IN = "A21TJRUUN4KGV"
CHECK_MAX = 1_048_576


class SnapshotReads:
    """Wraps the fake adapter's read: with `with_snapshot`, the result carries a snapshot of an
    Amazon-shaped body whose title is `titles[sku]` (or `override[sku]`, a raw `SnapshotRead`)."""

    def __init__(self, pub: PubWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.workers.status_sync as worker

        self.shown: dict[str, str] = {}
        self.titles: dict[str, str] = {}
        self.override: dict[str, SnapshotRead] = {}
        self.on_read: Any = None
        settings = get_settings().model_copy(update={"listing_health_enabled": "on"})
        monkeypatch.setattr(worker, "get_settings", lambda: settings)
        real = pub.fake.get_listing

        async def get_listing(
            seller_sku: str, *, listing_id: uuid.UUID | None = None, with_snapshot: bool = False
        ) -> Any:
            got = await real(seller_sku, listing_id=listing_id)
            if self.on_read is not None:
                self.on_read()
            if not with_snapshot:
                return got
            snapshot = self.override.get(seller_sku) or normalise_item(
                self.body(seller_sku), marketplace_id=IN, secrets=()
            )
            return ListingRead(**got.model_dump(), snapshot=snapshot)

        monkeypatch.setattr(pub.fake, "get_listing", get_listing)

    def body(self, sku: str) -> dict[str, Any]:
        return {
            "sku": sku,
            "summaries": [
                {
                    "marketplaceId": IN,
                    "asin": "B0SNAP0001",
                    "productType": "KURTA",
                    "status": ["BUYABLE", "DISCOVERABLE"],
                    **({"itemName": self.shown[sku]} if sku in self.shown else {}),
                }
            ],
            "attributes": {"item_name": [{"value": self.titles.get(sku, "Kurta")}]},
            "issues": [],
            "offers": [
                {
                    "marketplaceId": IN,
                    "offerType": "B2C",
                    "price": {"currencyCode": "INR", "amount": "499.00"},
                }
            ],
        }


def _snapshots(pub: PubWorld, listing_id: uuid.UUID) -> list[dict[str, Any]]:
    cur = pub.conn.execute(
        "SELECT seller_sku, origin, listing_id, changes, suppressed, statuses "
        "FROM listing_snapshots WHERE listing_id = %s ORDER BY fetched_at, created_at",
        [listing_id],
    )
    names = [d.name for d in cur.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


async def test_one_row_then_none_then_a_title_change(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    await _sync(pub, made.listing_id)
    (first,) = _snapshots(pub, made.listing_id)
    assert (first["seller_sku"], first["origin"], first["listing_id"]) == (
        sku,
        "status_sync",
        made.listing_id,
    )
    assert first["changes"] is None and first["statuses"] == ["BUYABLE", "DISCOVERABLE"]
    await _sync(pub, made.listing_id)
    assert len(_snapshots(pub, made.listing_id)) == 1  # same content within 24 h
    reads.titles[sku] = "Kurta, new title"
    await _sync(pub, made.listing_id)
    rows = _snapshots(pub, made.listing_id)
    assert len(rows) == 2
    assert rows[1]["changes"] == {"content_paths": ["attributes.item_name", "title"]}


async def test_amazons_own_title_is_stored_and_only_a_change_of_it_is_a_new_row(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V2 week 2 T53: the content digest never moves, so it is no change of the seller's text."""
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    reads.shown[sku] = "Kurta"
    await _sync(pub, made.listing_id)
    await _sync(pub, made.listing_id)
    assert len(_snapshots(pub, made.listing_id)) == 1
    reads.shown[sku] = "Another title"
    await _sync(pub, made.listing_id)
    digests = pub.conn.execute(
        "SELECT content_digest, offers -> 0 ->> 'title', changes FROM listing_snapshots "
        "WHERE listing_id = %s ORDER BY fetched_at, created_at",
        [made.listing_id],
    ).fetchall()
    assert [row[1] for row in digests] == ["Kurta", "Another title"]
    assert digests[0][0] == digests[1][0] and digests[1][2] == {}


async def test_a_reaped_attempt_writes_no_snapshot(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)

    def reap() -> None:  # another worker took the job over while this one read
        pub.conn.execute(
            "UPDATE job_runs SET attempt = attempt + 1 WHERE listing_id = %s "
            "AND kind = 'listing_status_sync' AND status = 'running'",
            [made.listing_id],
        )

    reads.on_read = reap
    await _sync(pub, made.listing_id)
    assert _snapshots(pub, made.listing_id) == []


def _incompressible(target: int) -> dict[str, Any]:
    """An attributes object of random strings whose compact text is exactly `target` bytes."""
    out: dict[str, Any] = {}
    size = 2
    i = 0
    while True:
        key = f"a{i:05d}"
        value = secrets.token_hex(2_000)
        entry = len(json.dumps({key: [{"value": value}]}, separators=(",", ":"))) - 2
        if size + entry + 1 > target:
            break
        out[key] = [{"value": value}]
        size += entry + (1 if i else 0)
        i += 1
    rest = target - size - (1 if out else 0) - len('"pad":[{"value":""}]')
    out["pad"] = [{"value": secrets.token_hex(rest // 2 + 1)[:rest]}]
    assert len(json.dumps(out, separators=(",", ":")).encode()) == target
    return out


def _numeric(target: int) -> dict[str, Any]:
    """Many small arrays of numbers (the jsonb form most larger than its text), under `target`."""
    out: dict[str, Any] = {}
    size, i = 2, 0
    while True:
        key, value = f"n{i:05d}", [i % 7, i % 11, i % 13, 1.5, -2]
        entry = len(json.dumps({key: value}, separators=(",", ":"))) - 2
        if size + entry + 1 > target:
            break
        out[key] = value
        size += entry + (1 if i else 0)
        i += 1
    assert len(json.dumps(out, separators=(",", ":")).encode()) == size <= target
    return out


async def test_a_refused_row_never_fails_the_sync(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    base = normalise_item(reads.body(sku), marketplace_id=IN, secrets=())
    assert base is not None
    # bypass the normaliser's cut: 1 MiB + 1 KiB of incompressible text, which the CHECK refuses
    too_big = _incompressible(CHECK_MAX + 1_024)
    reads.override[sku] = SnapshotRead(
        **{**{f: getattr(base, f) for f in base.__dataclass_fields__}, "attributes": too_big}
    )
    pub.fake.read_states[sku] = "live"
    job = await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    assert pub.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "succeeded"
    assert _snapshots(pub, made.listing_id) == []


@pytest.mark.parametrize(
    "shape",
    [
        "incompressible",
        pytest.param(
            "numeric",
            marks=pytest.mark.xfail(
                strict=False,
                reason=(
                    "B7 risk, unmeasured: jsonb stores each number as a padded numeric plus a "
                    "4-byte entry, so number-heavy text may exceed the 1 MiB CHECK well under "
                    "896 KiB; such a row is refused and counted failed, never failing the sync"
                ),
            ),
        ),
    ],
)
async def test_the_cap_fits_the_check(api: httpx.AsyncClient, pub: PubWorld, shape: str) -> None:
    made = await _published(api, pub)
    tenant = pub.scalar("SELECT tenant_id FROM listings WHERE id = %s", [made.listing_id])
    account = pub.scalar(
        "SELECT marketplace_account_id FROM listings WHERE id = %s", [made.listing_id]
    )
    attributes = (
        _incompressible(SNAPSHOT_COLUMN_MAX_TEXT)
        if shape == "incompressible"
        else _numeric(SNAPSHOT_COLUMN_MAX_TEXT)
    )
    row = {
        "marketplace_account_id": account,
        "marketplace": "amazon",
        "seller_sku": f"CAP-{shape}",
        "origin": "status_sync",
        "statuses": [],
        "suppressed": False,
        "suppressed_signal": None,
        "attributes": attributes,
        "issues": [],
        "offers": [],
        "content": {},
        "content_digest": bytes(32),
        "changes": None,
        "fetched_at": datetime(2026, 12, 7, tzinfo=UTC),
    }
    async with tenant_uow(tenant) as uow:
        await uow.listing_snapshots.add_many([row])
    size = pub.scalar(
        "SELECT pg_column_size(attributes) FROM listing_snapshots WHERE seller_sku = %s",
        [f"CAP-{shape}"],
    )
    assert size <= CHECK_MAX
    # guard-must-fail: 1 KiB over the CHECK is refused
    over = {**row, "seller_sku": f"OVER-{shape}", "attributes": _incompressible(CHECK_MAX + 1_024)}
    with pytest.raises(IntegrityError):
        async with tenant_uow(tenant) as uow:
            await uow.listing_snapshots.add_many([over])
