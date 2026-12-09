"""Week 1 item 6 (DOC:398, :402; design 2.3) against the real database: every stored snapshot
records its per-field digests and its normalised errors, and either is SQL NULL (never JSON
`null`, which the 0046 CHECKs refuse) when not recorded.

1. a status sync row carries `field_digests` (each value a 64-hex sha256, the shape
   `ck_listing_snapshots_field_digests` checks) equal to `adapters.snapshots.field_digests`;
2. a read that recorded no normalised errors (this stand-in read builds the snapshot with
   `normalise_item` alone; the Amazon adapter always records a list, maybe empty) stores
   `normalised_errors` as SQL NULL;
3. a snapshot whose issues were normalised stores them as a JSON array of `NormalisedError`
   objects; the raw `issues` column is unchanged;
4. a snapshot whose digest map is too large stores `field_digests` as SQL NULL and the sync still
   succeeds;
5. the real `AmazonAdapter._snapshot` (the status sync's `get_listing(with_snapshot=True)` path)
   over the committed error map: a mapped and an unmapped issue land in the column as the
   adapter normalised them, INFO is left out, and the raw issues stay as read.
"""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import httpx
import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.base import RawIssue, unknown_error
from app.adapters.snapshots import field_digests
from mkos_schemas.marketplace_config import NormalisedError

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import IN, SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]


def _stored(pub: PubWorld, listing_id: uuid.UUID) -> list[dict[str, Any]]:
    cur = pub.conn.execute(
        "SELECT field_digests, normalised_errors, issues, "
        "field_digests IS NULL AS digests_null, normalised_errors IS NULL AS errors_null "
        "FROM listing_snapshots WHERE listing_id = %s ORDER BY fetched_at, created_at",
        [listing_id],
    )
    names = [d.name for d in cur.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


async def test_a_synced_snapshot_records_its_field_digests_and_null_when_not_normalised(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    await _sync(pub, made.listing_id)
    (row,) = _stored(pub, made.listing_id)
    read = normalise_item(reads.body(sku), marketplace_id=IN, secrets=())
    assert read is not None
    expected = field_digests(read)
    assert row["field_digests"] == expected
    assert all(len(v) == 64 for v in row["field_digests"].values())
    assert {"title", "price", "status", "attributes.item_name"} <= set(row["field_digests"])
    assert row["errors_null"] is True  # not normalised: SQL NULL, "not recorded"


async def test_normalised_errors_are_stored_beside_the_raw_issues(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    body = reads.body(sku)
    body["issues"] = [{"code": "77777", "message": "odd", "severity": "ERROR"}]
    base = normalise_item(body, marketplace_id=IN, secrets=())
    assert base is not None
    error = unknown_error("amazon", RawIssue("77777", "odd", "ERROR"))
    reads.override[sku] = dataclasses.replace(
        base, normalised_errors=(error.model_dump(mode="json"),)
    )
    await _sync(pub, made.listing_id)
    (row,) = _stored(pub, made.listing_id)
    (stored,) = row["normalised_errors"]
    assert NormalisedError.model_validate(stored) == error
    assert stored["actor"] == "staff" and stored["blocking"] is True
    assert row["issues"][0]["code"] == "77777"  # the raw issue column is unchanged


async def test_an_oversized_digest_map_is_null_and_the_sync_succeeds(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.listing_snapshots as service

    SnapshotReads(pub, monkeypatch)
    monkeypatch.setattr(service, "field_digests", lambda _snapshot: None)
    made = await _published(api, pub)
    await _sync(pub, made.listing_id)
    (row,) = _stored(pub, made.listing_id)
    assert row["digests_null"] is True and row["errors_null"] is True


async def test_the_amazon_adapter_snapshot_stores_its_normalised_errors(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.adapters.amazon_support import amazon_adapter, seed_error_rows
    from tests.support.fake_marketplace import build_fake

    reads = SnapshotReads(pub, monkeypatch)
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    body = reads.body(sku)
    body["issues"] = [
        {
            "code": "99300",
            "message": "Colour not accepted",
            "severity": "ERROR",
            "attributeNames": ["color"],
            "categories": ["INVALID_ATTRIBUTE"],
        },
        {"code": "77777", "message": "odd", "severity": "WARNING"},
        {"code": "1", "message": "for your information", "severity": "INFO"},
    ]
    adapter = amazon_adapter(build_fake(), rows=seed_error_rows())
    snapshot = adapter._snapshot(body, made.listing_id)
    assert snapshot is not None and snapshot.normalised_errors is not None
    reads.override[sku] = snapshot
    await _sync(pub, made.listing_id)
    (row,) = _stored(pub, made.listing_id)
    stored = row["normalised_errors"]
    assert isinstance(stored, list) and stored == list(snapshot.normalised_errors)
    got = [NormalisedError.model_validate(e) for e in stored]
    assert [(e.raw_code, e.error_code.value, e.blocking, e.actor) for e in got] == [
        ("99300", "VALUE_NOT_ALLOWED", True, "staff"),  # no template: placed on the listing
        ("77777", "MARKETPLACE_UNKNOWN_ERROR", False, "staff"),
    ]
    assert [i["code"] for i in row["issues"]] == ["99300", "77777", "1"]  # raw: as read
    assert row["digests_null"] is False and row["field_digests"] == field_digests(snapshot)
