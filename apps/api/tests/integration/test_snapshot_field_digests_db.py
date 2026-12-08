"""Week 1 item 6 (DOC:398, :402; design 2.3) against the real database: every stored snapshot
records its per-field digests and its normalised errors, and either is SQL NULL (never JSON
`null`, which the 0046 CHECKs refuse) when not recorded.

1. a status sync row carries `field_digests` (each value a 64-hex sha256, the shape
   `ck_listing_snapshots_field_digests` checks) equal to `adapters.snapshots.field_digests`;
2. a snapshot read without normalisation stores `normalised_errors` as SQL NULL;
3. a snapshot whose issues were normalised stores them as a JSON array of `NormalisedError`
   objects; the raw `issues` column is unchanged;
4. a snapshot whose digest map is too large stores `field_digests` as SQL NULL and the sync still
   succeeds.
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


async def test_a_synced_snapshot_records_its_field_digests(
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
