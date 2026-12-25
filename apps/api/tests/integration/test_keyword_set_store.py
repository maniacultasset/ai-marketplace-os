"""v2-6 T29, keyword half [DB] (V2-W2-0047-DESIGN 6.5; CODE-PLAN CD7): the scan store's keyword
hook through the real job wrapper and the stub pipeline, as app_rw.

- A snapshot scan of a Kuinn listing whose report carries a keyword part stores one set: the
  listing, its current version at input time, the snapshot, the scan; terms keep their `source`
  and their demand fields are empty; `health_scans.report` has no `keywords`.
- No set with `KEYWORDS_ENABLED` off, with an engine that sends no part, or for a listing with
  no current version; the scan is stored in every case. (An imported SKU's snapshot, no Kuinn
  listing, is a unit case: `test_health_keyword_store.py`.)
- A reused scan copies the source's set under its own scan and the listing's version now.
- For a category with a pack, a scan that never looked for keywords (made with the switch off) is
  not reused: one new scan, then copies again. A scan the engine gave no keywords is reused, copy
  after copy, so such a listing never pays per click, and its version reads `found_no_keywords`.
- A scan that read no copy stores no set and a scan too thin to rate replaces none; both are reused,
  copy after copy, and neither makes the version read `found_no_keywords`.
- A write the database refuses (a forced CHECK failure) in either writer leaves the scan stored
  and logs `keyword_set.write_failed`.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories.market import ListingKeywordSetRepository
from app.repositories.uow import tenant_uow
from app.services import category_pack_index
from app.services.listing_health import keyword_store, store
from app.workers import health_jobs, health_seam
from pydantic import BaseModel, ConfigDict
from structlog.testing import capture_logs

from . import factories as f
from .conftest import LOCAL_HOSTS
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .jobs_support import JobWorld, jobs_db
from .review_support import run_job

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

PART: dict[str, Any] = {
    "clusters": [
        {
            "kind": "primary",
            "terms": [
                {"term": "linen kurta", "source": "facts", "relevance": "high", "volume": 900,
                 "provider": "x", "fetched_at": "2026-12-01T00:00:00Z"},
                {"term": "trend kurta", "source": "external_demand", "relevance": "high"},
                {"term": "summer kurta", "source": "keyword_writer", "relevance": "medium"},
            ],
        }
    ],
    "coverage": [{"kind": "primary", "covered_in": ["title"]}],
}  # fmt: skip


class _Engine(BaseModel):
    model_config = ConfigDict(extra="allow")


def _on(monkeypatch: pytest.MonkeyPatch, keywords: str = "on") -> None:
    import app.workers.health_jobs as body

    settings = switch(monkeypatch).model_copy(update={"keywords_enabled": keywords})
    monkeypatch.setattr(body, "get_settings", lambda: settings)


def _sending(monkeypatch: pytest.MonkeyPatch, part: Any = PART) -> list[Any]:
    """The stub's report with `part` as its keyword part (None: an engine that sends none)."""
    real = health_seam.call_evaluate_listing
    calls: list[Any] = []

    async def sending(request: Any, credentials: Any) -> Any:
        calls.append(request)
        report = await real(request, credentials)
        assert report is not None
        return _Engine(**{**report.model_dump(mode="json"), "keywords": part})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", sending)
    return calls


def _unrated(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (store, health_jobs):
        monkeypatch.setattr(module, "is_rated", lambda report: False)


def _pack(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scanned listing's category has a released pack (a test category has none)."""
    monkeypatch.setattr(category_pack_index, "pack_version", lambda category, as_of: 1)


def _missing(logs: Any) -> list[Any]:
    return [e for e in logs if e["event"] == "health_scan.keywords_missing"]


async def _found_none(jw: JobWorld, listing: uuid.UUID, version: uuid.UUID) -> bool:
    async with tenant_uow(jw.tenant("acme")) as uow:
        return await uow.health_scans.found_no_keywords(listing, version)


def _current(jw: JobWorld, listing: uuid.UUID) -> uuid.UUID:
    tenant = jw.tenant("acme")
    version = f.version(jw.conn, tenant, listing)
    jw.conn.execute("UPDATE listings SET current_version_id = %s WHERE id = %s", (version, listing))
    return version


def _world(jw: JobWorld) -> tuple[uuid.UUID, uuid.UUID]:
    category = seed_defs(jw.conn)
    return live_snapshot(jw.conn, jw.tenant("acme"), category=category)


async def _scan(jw: JobWorld, snapshot: uuid.UUID) -> uuid.UUID:
    job, scan_id = await enqueue_scan(jw.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    return scan_id


def _status(jw: JobWorld, scan_id: uuid.UUID) -> tuple[Any, Any]:
    row = jw.conn.execute(
        "SELECT status, report FROM health_scans WHERE id = %s", [scan_id]
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _sets(jw: JobWorld, listing: uuid.UUID | None = None) -> list[dict[str, Any]]:
    rows = jw.conn.execute(
        "SELECT listing_id, scan_id, listing_version_id, snapshot_id, engine_version, clusters,"
        " coverage FROM listing_keyword_sets WHERE %s::uuid IS NULL OR listing_id = %s"
        " ORDER BY created_at, id",
        [listing, listing],
    ).fetchall()
    keys = ("listing_id", "scan_id", "listing_version_id", "snapshot_id", "engine_version",
            "clusters", "coverage")  # fmt: skip
    return [dict(zip(keys, r, strict=True)) for r in rows]


async def test_a_snapshot_scan_stores_the_trusted_set(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch)
    _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    version = _current(jobs_db, listing)
    scan_id = await _scan(jobs_db, snapshot)
    status, report = _status(jobs_db, scan_id)
    assert status == "succeeded" and "keywords" not in report
    (row,) = _sets(jobs_db)
    assert (row["listing_id"], row["scan_id"], row["listing_version_id"], row["snapshot_id"]) == (
        listing, scan_id, version, snapshot,
    )  # fmt: skip
    terms = row["clusters"][0]["terms"]
    assert [t["term"] for t in terms] == ["linen kurta", "summer kurta"]  # external_demand dropped
    assert [t["source"] for t in terms] == ["facts", "keyword_writer"]
    assert all(t[k] is None for t in terms for k in ("volume", "trend", "provider", "fetched_at"))
    assert row["coverage"] == [{"kind": "primary", "covered_in": ["title"]}]


@pytest.mark.parametrize("case", ["switch_off", "no_part", "no_current_version"])
async def test_no_set_and_the_scan_is_stored(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _on(monkeypatch, "off" if case == "switch_off" else "on")
    _sending(monkeypatch, None if case == "no_part" else PART)
    listing, snapshot = _world(jobs_db)
    if case != "no_current_version":
        _current(jobs_db, listing)
    scan_id = await _scan(jobs_db, snapshot)
    assert _status(jobs_db, scan_id)[0] == "succeeded"
    assert _sets(jobs_db) == []


async def test_a_reused_scan_copies_the_set_with_the_version_now(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch)
    calls = _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    first = await _scan(jobs_db, snapshot)
    edited = _current(jobs_db, listing)  # an edit lands after the first scan
    second = await _scan(jobs_db, snapshot)
    assert len(calls) == 1  # the second scan reused the first, at no cost
    old, new = _sets(jobs_db, listing)
    assert (old["scan_id"], new["scan_id"]) == (first, second)
    # guard-must-fail: the source's version would read `stale` right after the reuse
    assert new["listing_version_id"] == edited != old["listing_version_id"]
    assert new["clusters"] == old["clusters"] and new["snapshot_id"] == snapshot


async def test_a_scan_with_too_little_data_never_replaces_a_set(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live read that came back without its copy would say that no keyword is used."""
    _on(monkeypatch)
    calls = _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    first = await _scan(jobs_db, snapshot)
    _unrated(monkeypatch)
    # another live read of the same listing, with other content
    row = jobs_db.conn.execute(
        "SELECT marketplace_account_id FROM listings WHERE id = %s", [listing]
    ).fetchone()
    assert row is not None
    _, later = live_snapshot(
        jobs_db.conn,
        jobs_db.tenant("acme"),
        category=seed_defs(jobs_db.conn),
        title="Another title",
        listing_id=listing,
        account=row[0],
    )
    second = await _scan(jobs_db, later)
    assert len(calls) == 2 and _status(jobs_db, second)[0] == "succeeded"
    third = await _scan(jobs_db, later)  # a free copy of the thin scan
    assert len(calls) == 2 and _status(jobs_db, third)[0] == "succeeded"
    assert [row["scan_id"] for row in _sets(jobs_db, listing)] == [first]


async def test_the_first_set_is_stored_even_from_a_scan_with_too_little_data(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch)
    _sending(monkeypatch)
    _unrated(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    scan_id = await _scan(jobs_db, snapshot)
    assert [row["scan_id"] for row in _sets(jobs_db, listing)] == [scan_id]


async def test_a_refused_set_leaves_the_fresh_scan_stored(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch)
    _sending(monkeypatch)
    six = [{"kind": "primary", "terms": []}] * 6  # ck_listing_keyword_sets_clusters refuses it
    monkeypatch.setattr(keyword_store, "stored_part", lambda _intel: (six, []))
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    with capture_logs() as logs:
        scan_id = await _scan(jobs_db, snapshot)
    assert _status(jobs_db, scan_id)[0] == "succeeded"
    assert _sets(jobs_db) == []
    assert any(e["event"] == "keyword_set.write_failed" for e in logs)


async def test_a_refused_copy_leaves_the_reused_scan_stored(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch)
    _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    await _scan(jobs_db, snapshot)

    async def oversized(self: Any, scan_id: uuid.UUID) -> Any:
        return SimpleNamespace(
            listing_id=listing,
            engine_version="health-stub-1",
            clusters=[{"kind": "primary", "terms": []}] * 6,
            coverage=[],
        )

    monkeypatch.setattr(ListingKeywordSetRepository, "for_scan", oversized)
    with capture_logs() as logs:
        second = await _scan(jobs_db, snapshot)
    assert _status(jobs_db, second)[0] == "succeeded"
    assert len(_sets(jobs_db, listing)) == 1
    assert any(e["event"] == "keyword_set.write_failed" for e in logs)


async def test_a_scan_from_before_the_switch_is_not_reused_once(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seller who scanned the day before keywords went on, and scans again as the screen says."""
    _pack(monkeypatch)
    _on(monkeypatch, "off")
    calls = _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    version = _current(jobs_db, listing)
    await _scan(jobs_db, snapshot)
    await _scan(jobs_db, snapshot)  # a free copy, as ever while keywords are off
    assert len(calls) == 1 and _sets(jobs_db, listing) == []
    _on(monkeypatch)
    with capture_logs() as logs:
        first = await _scan(jobs_db, snapshot)
    assert _missing(logs) == []  # the engine sent a part
    # guard-must-fail: a copy of the scan with no set left the Keywords screen empty
    assert len(calls) == 2
    assert [row["scan_id"] for row in _sets(jobs_db, listing)] == [first]
    await _scan(jobs_db, snapshot)
    await _scan(jobs_db, snapshot)
    assert len(calls) == 2 and len(_sets(jobs_db, listing)) == 3  # copies again, with the set
    assert not await _found_none(jobs_db, listing, version)


async def test_a_listing_the_engine_gives_no_keywords_never_pays_per_click(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pack(monkeypatch)
    _on(monkeypatch, "off")
    calls = _sending(monkeypatch, None)
    listing, snapshot = _world(jobs_db)
    version = _current(jobs_db, listing)
    await _scan(jobs_db, snapshot)
    assert not await _found_none(jobs_db, listing, version)  # that scan never looked
    _on(monkeypatch)
    scans = []
    with capture_logs() as logs:
        for _ in range(4):
            scans.append(await _scan(jobs_db, snapshot))
            assert _status(jobs_db, scans[-1])[0] == "succeeded"
            assert len(calls) == 2  # the one new scan, then copies of it, and copies of a copy
    (line,) = _missing(logs)  # the new scan's line; a copy logs none
    assert (line["scan_id"], line["listing_id"]) == (str(scans[0]), str(listing))
    assert _sets(jobs_db, listing) == []
    assert await _found_none(jobs_db, listing, version)
    # an edit: the answer was for the older text
    assert not await _found_none(jobs_db, listing, _current(jobs_db, listing))
    # another brand never reads it
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert not await uow.health_scans.found_no_keywords(listing, version)


async def test_without_a_pack_a_scan_that_never_looked_is_reused(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, "off")
    calls = _sending(monkeypatch, None)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    await _scan(jobs_db, snapshot)
    _on(monkeypatch)
    await _scan(jobs_db, snapshot)
    assert len(calls) == 1


async def test_a_thin_scan_with_a_pack_is_reused_too(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan too thin to rate keeps the older set, so it has none of its own: still no new scan
    per click, and it never reads as a listing without keywords."""
    _pack(monkeypatch)
    _on(monkeypatch)
    calls = _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    first = await _scan(jobs_db, snapshot)
    _unrated(monkeypatch)
    row = jobs_db.conn.execute(
        "SELECT marketplace_account_id FROM listings WHERE id = %s", [listing]
    ).fetchone()
    assert row is not None
    _, later = live_snapshot(
        jobs_db.conn,
        jobs_db.tenant("acme"),
        category=seed_defs(jobs_db.conn),
        title="Another title",
        listing_id=listing,
        account=row[0],
    )
    edited = _current(jobs_db, listing)  # the older set is stale now
    for _ in range(3):
        await _scan(jobs_db, later)
        assert len(calls) == 2
    assert [r["scan_id"] for r in _sets(jobs_db, listing)] == [first]
    # guard-must-fail: the screen said that a scan found no keywords and another will not help
    assert not await _found_none(jobs_db, listing, edited)


async def test_a_scan_that_read_no_copy_stores_no_set_and_is_reused(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live read came back without the copy. The stub rates the scan, as the engine does."""
    _pack(monkeypatch)
    _on(monkeypatch)
    calls = _sending(monkeypatch)
    category = seed_defs(jobs_db.conn)
    tenant = jobs_db.tenant("acme")
    listing, empty = live_snapshot(jobs_db.conn, tenant, category=category, content={})
    version = _current(jobs_db, listing)
    for _ in range(3):
        assert _status(jobs_db, await _scan(jobs_db, empty))[0] == "succeeded"
        assert len(calls) == 1  # one new scan, then copies of it, and copies of a copy
    assert calls[0].listing.title is None and not calls[0].listing.bullets
    # guard-must-fail: the coverage map said the main terms are not in the copy
    assert _sets(jobs_db, listing) == []
    assert not await _found_none(jobs_db, listing, version)
    # the next read has the copy: another input, so a new scan, which stores its set
    row = jobs_db.conn.execute(
        "SELECT marketplace_account_id FROM listings WHERE id = %s", [listing]
    ).fetchone()
    assert row is not None
    _, full = live_snapshot(
        jobs_db.conn, tenant, category=category, listing_id=listing, account=row[0]
    )
    found = await _scan(jobs_db, full)
    assert len(calls) == 2
    assert [r["scan_id"] for r in _sets(jobs_db, listing)] == [found]


async def test_a_set_the_database_refused_is_looked_for_again(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pack(monkeypatch)
    _on(monkeypatch)
    calls = _sending(monkeypatch)
    listing, snapshot = _world(jobs_db)
    _current(jobs_db, listing)
    with monkeypatch.context() as broken:
        six = [{"kind": "primary", "terms": []}] * 6
        broken.setattr(keyword_store, "stored_part", lambda _intel: (six, []))
        await _scan(jobs_db, snapshot)
    assert _sets(jobs_db, listing) == []
    second = await _scan(jobs_db, snapshot)
    assert len(calls) == 2
    assert [row["scan_id"] for row in _sets(jobs_db, listing)] == [second]
