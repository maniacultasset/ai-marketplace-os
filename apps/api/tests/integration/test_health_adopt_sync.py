"""v2-5 W2-B (AC4 after the write; part of T38) [DB]: what follows Bring into Kuinn, on the
in-process fake marketplace.

The adopted listing has no submission row: its queued status sync (reason `refresh`) reads the
SKU, finds it live, stamps the `import` version as the live version and records the next
snapshot against the new listing (CR6: the read now names the listing even though its content is
the same). A raw attribute the dictionary takes from a marketplace lands on the product as a
marketplace Fact naming the snapshot. Nothing is sent to the marketplace by the adopt.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .review_support import run_job
from .test_status_sync_snapshots import SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

OPERATOR = "operator@acme.test"
CONTENT = {
    "title": "Kurta",
    "bullets": ["100% cotton"],
    "description": "A navy kurta.",
    "backend_terms": "kurta cotton",
}


@pytest.fixture
def adopt_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ADOPT_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _snapshot(pub: PubWorld, sku: str, **columns: Any) -> uuid.UUID:
    tenant = pub.world.tenant("acme")
    values: dict[str, Any] = {
        "seller_sku": sku,
        "product_type": "KURTA",
        "origin": "catalog_import",
        "asin": "B0SNAP0001",
        "content": CONTENT,
        "attributes": {},
        **columns,
    }
    return f.listing_snapshot(pub.conn, tenant, pub.accounts["acme"], **values)


async def _adopt(api: httpx.AsyncClient, pub: PubWorld, snapshot_id: uuid.UUID) -> dict[str, Any]:
    response = await api.post(
        f"/api/v1/listing-health/snapshots/{snapshot_id}/adopt",
        headers=pub.world.headers(OPERATOR),
    )
    assert response.status_code == 201, response.text
    out: dict[str, Any] = response.json()
    return out


async def test_the_first_sync_makes_the_import_version_live_and_names_the_listing(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.adapters.fake import _Stored

    SnapshotReads(pub, monkeypatch)  # the sync's read carries a snapshot of the SKU
    sku = f"ADOPT-{uuid.uuid4().hex[:8]}"
    calls_before = len(pub.fake.calls)
    out = await _adopt(api, pub, _snapshot(pub, sku))
    assert len(pub.fake.calls) == calls_before  # the adopt sent nothing
    listing_id, version_id = uuid.UUID(out["listing_id"]), uuid.UUID(out["listing_version_id"])
    assert (
        pub.scalar("SELECT count(*) FROM listing_submissions WHERE listing_id = %s", [listing_id])
        == 0
    )
    # the SKU already lives on the marketplace (the fake holds it, as a catalog import found it)
    pub.fake._store[sku] = _Stored(listing_id=listing_id)
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'"
        " AND status = 'queued'",
        [listing_id],
    )
    assert job is not None
    await run_job(job)
    assert pub.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "succeeded"
    listing = pub.listing(listing_id)
    assert (listing["status"], listing["marketplace_state"]) == ("published", "live")
    assert listing["live_version_id"] == version_id
    assert listing["live_confirmed_at"] is not None
    item = pub.conn.execute(
        "SELECT marketplace_state, live_version_id FROM listing_items WHERE listing_id = %s",
        [listing_id],
    ).fetchone()
    assert item is not None and (item[0], item[1]) == ("live", version_id)
    newest = pub.conn.execute(
        "SELECT listing_id, origin FROM listing_snapshots WHERE seller_sku = %s"
        " ORDER BY fetched_at DESC, created_at DESC LIMIT 1",
        [sku],
    ).fetchone()
    assert newest is not None and newest[0] == listing_id and newest[1] == "status_sync"


async def test_a_marketplace_fact_lands_on_the_product_with_its_evidence(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None
) -> None:
    sku = f"ADOPT-{uuid.uuid4().hex[:8]}"
    sid = _snapshot(
        pub, sku, attributes={"color": [{"value": "Navy", "marketplace_id": "A21TJRUUN4KGV"}]}
    )
    out = await _adopt(api, pub, sid)
    sources = pub.scalar(
        "SELECT allowed_sources FROM attribute_definitions WHERE key = 'color' AND enabled"
    )
    fact = pub.scalar(
        "SELECT attributes -> 'color' FROM products WHERE id = %s", [out["product_id"]]
    )
    if sources is not None and "marketplace" in sources:
        assert fact["value"] == "Navy"
        assert (fact["source"], fact["captured_via"]) == ("marketplace", "import")
        assert fact["evidence_ref"] == f"listing:{sid}"
    else:  # the dictionary takes no marketplace value for the key: nothing written (B10)
        assert fact is None
    version = pub.scalar(
        "SELECT content_json FROM listing_versions WHERE id = %s", [out["listing_version_id"]]
    )
    assert version["attributes"].get("color") == "Navy"  # the listing's text keeps it either way
