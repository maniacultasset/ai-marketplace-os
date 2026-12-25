"""v2-6 T29, keyword half (V2-W2-0047-DESIGN 6.5; CODE-PLAN CD7), without a database.

- `keyword_target`: no set with the switch off, for a creation-gate scan, without a Kuinn
  listing or without a current version (logged); otherwise the listing's current version and the
  scanned snapshot.
- `store_keyword_set`: one row for a trusted part, nothing for an absent one (engine-neutral).
- `copy_keyword_set`: the source scan's clusters under the new scan's id, version and snapshot,
  never the source's (guard-must-fail: copying the source's version would read `stale`); nothing
  when the source has none.
- a scan that read no copy stores no set and copies none, whatever its rating.
- a write that fails inside its SAVEPOINT is logged and swallowed; a cross-tenant write is
  re-raised.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.db.guard import CrossTenantQueryError
from app.services.listing_health import keyword_store as ks
from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import KeywordIntel
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

LISTING = uuid.uuid4()
VERSION = uuid.uuid4()
SNAPSHOT = uuid.uuid4()
SCAN = uuid.uuid4()
SOURCE_SCAN = uuid.uuid4()
INTEL = KeywordIntel.model_validate(
    {
        "clusters": [
            {
                "kind": "primary",
                "terms": [{"term": "linen shirt", "source": "facts", "relevance": "high"}],
            }
        ],
        "coverage": [{"kind": "primary", "covered_in": ["title"]}],
    }
)


class _Sets:
    def __init__(self, source: Any = None, fail: BaseException | None = None) -> None:
        self.rows: list[Any] = []
        self.source = source
        self.fail = fail

    async def add(self, row: Any) -> Any:
        if self.fail is not None:
            raise self.fail
        self.rows.append(row)
        return row

    async def for_scan(self, scan_id: uuid.UUID) -> Any:
        return self.source if scan_id == SOURCE_SCAN else None


class _Session:
    def __init__(self) -> None:
        self.savepoints = 0
        self.rolled_back = 0
        self.flushed = 0

    async def flush(self) -> None:
        self.flushed += 1

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.savepoints += 1
        try:
            yield
        except BaseException:
            self.rolled_back += 1
            raise


def _uow(sets: _Sets) -> Any:
    return SimpleNamespace(session=_Session(), keyword_sets=sets)


def _target(snapshot: uuid.UUID | None = SNAPSHOT) -> ks.KeywordTarget:
    return ks.KeywordTarget(LISTING, VERSION, snapshot)


@pytest.mark.parametrize(
    ("enabled", "reason", "listing", "version"),
    [
        (False, "manual", LISTING, VERSION),
        (True, "creation_gate", LISTING, VERSION),
        (True, "manual", None, VERSION),  # an imported SKU's snapshot
        (True, "monitor", LISTING, None),  # no current version
    ],
    ids=["switch_off", "creation_gate", "no_kuinn_listing", "no_current_version"],
)
def test_no_target_without_its_preconditions(
    enabled: bool, reason: str, listing: uuid.UUID | None, version: uuid.UUID | None
) -> None:
    with capture_logs() as logs:
        found = ks.keyword_target(
            enabled=enabled,
            reason=reason,
            listing_id=listing,
            current_version_id=version,
            snapshot_id=SNAPSHOT,
        )
    assert found is None
    skipped = [e for e in logs if e["event"] == "keyword_set.skipped"]
    assert len(skipped) == (1 if version is None and enabled and listing else 0)


@pytest.mark.parametrize("reason", ["manual", "bulk", "monitor", "fix_verify"])
def test_a_snapshot_scan_of_a_kuinn_listing_gets_its_current_version(reason: str) -> None:
    found = ks.keyword_target(
        enabled=True,
        reason=reason,
        listing_id=LISTING,
        current_version_id=VERSION,
        snapshot_id=SNAPSHOT,
    )
    assert found == ks.KeywordTarget(LISTING, VERSION, SNAPSHOT)


def test_a_draft_scan_names_the_version_it_scanned_not_the_current_one() -> None:
    # an edit landed between the enqueue and the inputs: the set describes the scanned version,
    # so the read calls it stale (guard-must-fail: the current version would read fresh)
    scanned = uuid.uuid4()
    found = ks.keyword_target(
        enabled=True,
        reason="manual",
        listing_id=LISTING,
        current_version_id=VERSION,
        snapshot_id=None,
        scanned_version_id=scanned,
    )
    assert found == ks.KeywordTarget(LISTING, scanned, None)


def test_only_the_creation_gate_stores_no_set_by_reason() -> None:
    # a post-publish verify scan (reason fix_verify, a fresh snapshot of the live listing) stores
    # a set; the fix job's rescores never reach the hook (no target)
    assert {"creation_gate"} == ks.NO_SET_REASONS
    found = ks.keyword_target(
        enabled=True,
        reason="creation_gate",
        listing_id=LISTING,
        current_version_id=VERSION,
        snapshot_id=None,
        scanned_version_id=VERSION,
    )
    assert found is None


async def test_a_trusted_part_stores_one_set_in_a_savepoint() -> None:
    sets = _Sets()
    uow = _uow(sets)
    assert await ks.store_keyword_set(uow, SCAN, _target(), INTEL, engine_version="health-1.0")
    assert (uow.session.flushed, uow.session.savepoints) == (1, 1)  # the scan's writes first
    (row,) = sets.rows
    assert (row.listing_id, row.scan_id, row.listing_version_id, row.snapshot_id) == (
        LISTING, SCAN, VERSION, SNAPSHOT,
    )  # fmt: skip
    assert row.engine_version == "health-1.0"
    assert row.clusters[0]["terms"][0]["source"] == "facts"
    assert row.clusters[0]["terms"][0]["volume"] is None
    assert row.coverage == [{"kind": "primary", "covered_in": ["title"]}]


@pytest.mark.parametrize(("target", "part"), [(None, INTEL), (_target(), None)])
async def test_nothing_is_written_without_a_target_or_a_part(
    target: ks.KeywordTarget | None, part: KeywordIntel | None
) -> None:
    sets = _Sets()
    uow = _uow(sets)
    assert not await ks.store_keyword_set(uow, SCAN, target, part, engine_version="e")
    assert sets.rows == [] and uow.session.savepoints == 0


@pytest.mark.parametrize(
    "error",
    [
        IntegrityError("INSERT", {}, Exception("check")),
        ConflictError(ErrorCode.INTERNAL_ERROR, "ck_listing_keyword_sets_clusters"),
        ValueError("a keyword set names the listing version it was read from"),
    ],
    ids=["sqlalchemy", "mapped_check", "value"],
)
async def test_a_failed_write_is_logged_and_the_scan_goes_on(error: BaseException) -> None:
    uow = _uow(_Sets(fail=error))
    with capture_logs() as logs:
        assert not await ks.store_keyword_set(uow, SCAN, _target(), INTEL, engine_version="e")
    assert uow.session.rolled_back == 1
    failed = [e for e in logs if e["event"] == "keyword_set.write_failed"]
    assert len(failed) == 1 and failed[0]["scan_id"] == str(SCAN)
    assert "linen" not in str(failed[0])  # ids and the error type only, never engine text


async def test_a_cross_tenant_write_is_re_raised() -> None:
    uow = _uow(_Sets(fail=CrossTenantQueryError("another tenant")))
    with pytest.raises(CrossTenantQueryError):
        await ks.store_keyword_set(uow, SCAN, _target(), INTEL, engine_version="e")


def _source(**extra: Any) -> Any:
    clusters, coverage = [{"kind": "primary", "terms": []}], [{"kind": "primary", "covered_in": []}]
    values = {
        "listing_id": LISTING,
        "listing_version_id": uuid.uuid4(),  # the source scan's (older) version
        "snapshot_id": uuid.uuid4(),
        "engine_version": "health-0.9",
        "clusters": clusters,
        "coverage": coverage,
        **extra,
    }
    return SimpleNamespace(**values)


async def test_a_reused_scan_copies_the_set_under_its_own_target() -> None:
    source = _source()
    sets = _Sets(source=source)
    assert await ks.copy_keyword_set(_uow(sets), SCAN, _target(), SOURCE_SCAN)
    (row,) = sets.rows
    assert row.scan_id == SCAN
    # guard-must-fail: the source's version would read `stale` right after the reuse
    assert row.listing_version_id == VERSION != source.listing_version_id
    assert row.snapshot_id == SNAPSHOT != source.snapshot_id
    assert (row.engine_version, row.clusters, row.coverage) == (
        source.engine_version, source.clusters, source.coverage,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("source", "target"),
    [(None, _target()), (_source(), None), (_source(listing_id=uuid.uuid4()), _target())],
    ids=["source_has_no_set", "no_target", "another_listing"],
)
async def test_nothing_is_copied_without_a_source_set_or_a_target(
    source: Any, target: ks.KeywordTarget | None
) -> None:
    sets = _Sets(source=source)
    assert not await ks.copy_keyword_set(_uow(sets), SCAN, target, SOURCE_SCAN)
    assert sets.rows == []


@pytest.mark.parametrize("rated", [True, False])
async def test_a_scan_that_read_no_copy_stores_no_set(rated: bool) -> None:
    """Its coverage says that no keyword is used, when the copy was not read. The engine still rates
    most such scans, so the rating alone does not tell."""
    target = ks.KeywordTarget(LISTING, VERSION, SNAPSHOT, copy_read=False)
    sets = _Sets(source=_source())
    with capture_logs() as logs:
        assert not await ks.store_keyword_set(
            _uow(sets), SCAN, target, INTEL, engine_version="e", rated=rated
        )
        assert not await ks.copy_keyword_set(_uow(sets), SCAN, target, SOURCE_SCAN, rated=rated)
    assert sets.rows == []
    skipped = [e["cause"] for e in logs if e["event"] == "keyword_set.skipped"]
    assert skipped == ["copy_not_read"] * 2


@pytest.mark.parametrize(
    ("overall", "rated"), [("critical", True), ("healthy", True), ("insufficient_data", False)]
)
def test_only_a_scan_with_too_little_data_is_not_rated(overall: str, rated: bool) -> None:
    from app.services.listing_health.store import is_rated

    report: Any = SimpleNamespace(overall=overall)
    assert is_rated(report) is rated
