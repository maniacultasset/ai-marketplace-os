"""V2 M1-04 release guard: with the `checks load` definitions in place and the frozen pre-engine
pipeline in prod (no `evaluate_listing`; V2-DECISIONS 39-40), a scan still ends `unavailable`:
never `failed`, never an exception (a 5xx on the read). Loading the definitions takes a scan past
`CATEGORY_NOT_MAPPED`, builds a real `EvaluateRequest` from them, reserves the scan budget and
reaches the real seam, which finds no entry point; the reservation is zeroed and one
`unavailable` row is written. Every unit of work is faked; the definitions are the seed's own for
every seeded pair, in the order `EvaluationDefsRepository.current` reads them (ORDER BY dimension,
check_id: A, C, K, S, T), not the file's order."""

from __future__ import annotations

import sys
import types
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.platform_loads import PairDefs, load_check_file
from app.repositories.evaluation_defs import CurrentDefinitions
from app.services.listing_health.findings import draft_findings
from app.services.listing_health.inputs import ScanInputs
from app.workers import health_jobs, health_seam
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.health import HealthListing, HealthListingRef
from mkos_schemas.jobs import ModelCredentials

TENANT = UUID("22222222-2222-2222-2222-222222222222")
JOB = UUID("33333333-3333-3333-3333-333333333333")
LISTING = UUID("44444444-4444-4444-4444-444444444444")
PAIRS = load_check_file()


def _defs(pair: PairDefs) -> CurrentDefinitions:
    return CurrentDefinitions(
        checks_version=pair.checks_version,
        dimensions=tuple(sorted(pair.dimensions, key=lambda d: d.dimension)),
        checks=tuple(sorted(pair.checks, key=lambda c: c.check_id)),
    )


def _inputs(pair: PairDefs, version: UUID) -> ScanInputs:
    marketplace = Marketplace(pair.marketplace)
    defs = _defs(pair)
    return ScanInputs(
        listing=HealthListing(
            source="kuinn_draft", marketplace=marketplace, title="Women's Black Cotton T-Shirt"
        ),
        ref=HealthListingRef(
            source="kuinn_draft",
            listing_id=LISTING,
            listing_version_id=version,
            marketplace=marketplace,
            category=pair.category,
        ),
        category=pair.category,
        defs=defs,
        # the rules and the PTD check could not run: A01/A03/A08/C03/C05 no_data, C01/C02/C04 n/a
        finding_set=draft_findings(None, None, defs={c.check_id for c in defs.checks}),
    )


@dataclass
class _Scans:
    added: dict[UUID, dict[str, Any]] = field(default_factory=dict)

    async def add_finished(self, scan_id: UUID, **kw: Any) -> UUID:
        self.added.setdefault(scan_id, kw)
        return scan_id

    async def get(self, scan_id: UUID) -> Any:
        return self.added.get(scan_id)

    async def reusable(self, *_args: Any) -> None:
        return None  # nothing to reuse: the scan goes on to the seam


@dataclass
class _World:
    scans: _Scans
    job: Any
    reserved: list[Any] = field(default_factory=list)
    seam_calls: list[Any] = field(default_factory=list)

    @asynccontextmanager
    async def uow(self, tenant_id: UUID) -> AsyncIterator[Any]:
        assert tenant_id == TENANT

        async def get_by_id(_job_id: UUID) -> Any:
            return self.job

        yield SimpleNamespace(
            job_runs=SimpleNamespace(get_by_id=get_by_id), health_scans=self.scans
        )

    async def persist(self, outcome: Any) -> None:
        @asynccontextmanager
        async def savepoint() -> AsyncIterator[None]:
            yield

        session = SimpleNamespace(begin_nested=savepoint)
        await outcome.persist(SimpleNamespace(health_scans=self.scans, session=session))


@pytest.fixture
def frozen_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The prod pin (v0.8.4 3ed2bf6): an `mkos_pipeline` with no `evaluate_listing`. The test
    env installs the stub, which has one, so the module is swapped; `health_seam` stays real."""
    monkeypatch.setitem(sys.modules, "mkos_pipeline", types.ModuleType("mkos_pipeline"))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, frozen_pipeline: None) -> _World:
    from app.services import pipeline_deps
    from app.workers import budget

    w = _World(scans=_Scans(), job=None)
    monkeypatch.setattr(health_jobs, "tenant_uow", w.uow)
    # prod at that pin: Listing Health on for all brands, every later V2 switch off
    monkeypatch.setattr(
        health_jobs, "v2_feature_on", lambda flag, *_a: flag == "LISTING_HEALTH_ENABLED"
    )

    async def no_mirror(*_a: Any) -> None:
        return None

    async def sku(*_a: Any, **_k: Any) -> None:
        return None

    async def no_refresh(*_a: Any, **_k: Any) -> None:
        return None  # no fresh read planned: today's path

    monkeypatch.setattr(health_jobs, "_mirror_target", no_mirror)
    monkeypatch.setattr(health_jobs, "scan_sku", sku)
    monkeypatch.setattr(health_jobs, "plan_refresh", no_refresh)  # P0-3's fresh read: its own tests
    monkeypatch.setattr(
        pipeline_deps,
        "health_credentials",
        lambda _s: ModelCredentials(provider="openai", api_key="sk-test-not-real", model="m"),
    )

    async def reserve(*args: Any, **kw: Any) -> bool:
        w.reserved.append((args, kw))
        return True

    monkeypatch.setattr(budget, "reserve", reserve)
    real = health_seam.call_evaluate_listing

    async def seam(request: Any, credentials: Any) -> Any:
        w.seam_calls.append(request)
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", seam)
    return w


def _ctx(payload: dict[str, Any]) -> JobContext:
    return JobContext(
        job_run_id=JOB,
        tenant_id=TENANT,
        kind=JobKind.HEALTH_SCAN,
        request_id="req-m1-04",
        payload=payload,
        attempt=1,
    )


@pytest.mark.parametrize("pair", PAIRS, ids=[f"{p.marketplace}-{p.category}" for p in PAIRS])
async def test_loaded_definitions_with_the_frozen_pipeline_end_unavailable(
    world: _World, monkeypatch: pytest.MonkeyPatch, pair: PairDefs
) -> None:
    scan_id, version = uuid4(), uuid4()
    world.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=LISTING, started_at=None
    )

    async def inputs(_uow: Any, listing_id: UUID, version_id: UUID) -> ScanInputs:
        assert (listing_id, version_id) == (LISTING, version)
        return _inputs(pair, version)

    monkeypatch.setattr(health_jobs, "draft_scan_inputs", inputs)
    payload = {"scan_id": str(scan_id), "listing_version_id": str(version), "reason": "manual"}

    outcome = await health_jobs.run_health_scan(_ctx(payload))

    assert (outcome.status, outcome.result) == (
        "succeeded",
        {"status": "unavailable", "scan_id": str(scan_id)},
    )
    assert outcome.zero_reservation and outcome.persist is not None
    # it got past CATEGORY_NOT_MAPPED: the seed built a real request that reached the seam
    assert len(world.reserved) == 1 and len(world.seam_calls) == 1
    sent = world.seam_calls[0]
    assert sent.checks_version == pair.checks_version
    assert {c.check_id for c in sent.checks} == {c.check_id for c in pair.checks}
    await world.persist(outcome)
    assert list(world.scans.added) == [scan_id]
    assert world.scans.added[scan_id]["status"] == "unavailable"


async def test_without_definitions_the_scan_fails_category_not_mapped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today's prod (no definitions loaded): the scan never reaches the budget or the seam."""
    from app.workers.errors import JobFailed

    scan_id, version = uuid4(), uuid4()
    world.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=LISTING, started_at=None
    )
    loaded = _inputs(PAIRS[0], version)

    async def inputs(*_a: Any) -> ScanInputs:
        return ScanInputs(loaded.listing, loaded.ref, loaded.category, None, loaded.finding_set)

    monkeypatch.setattr(health_jobs, "draft_scan_inputs", inputs)
    payload = {"scan_id": str(scan_id), "listing_version_id": str(version), "reason": "manual"}
    with pytest.raises(JobFailed):
        await health_jobs.run_health_scan(_ctx(payload))
    assert world.reserved == [] and world.seam_calls == []


SNAPSHOT_PAIRS = [p for p in PAIRS if p.category == "tshirts"]


def _snapshot_inputs(pair: PairDefs, snapshot_id: UUID) -> ScanInputs:
    """A live snapshot of a Kuinn listing, its findings gated by the real capability seed (the
    `capabilities load` file prod holds): Amazon measures C01/C02/C05/K06
    (C04 is never measured), Flipkart none."""
    import json
    from datetime import UTC, datetime

    from app.adapters.capabilities import CHECK_CAPABILITIES, CapabilityMatrix, unsupported_checks
    from app.db.platform_loads import CAPABILITIES_PATH
    from app.services.listing_health.findings import SnapshotSignals, snapshot_findings
    from mkos_schemas.marketplace_config import MarketplaceCapabilities

    seed = [
        MarketplaceCapabilities.model_validate(e)
        for e in json.loads(CAPABILITIES_PATH.read_text(encoding="utf-8"))
    ]
    entry = next(e for e in seed if e.marketplace.value == pair.marketplace)
    matrix = CapabilityMatrix(entry.marketplace, {r.capability: r for r in entry.capabilities})
    fetched = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    check_ids = {c.check_id for c in pair.checks}
    marketplace = Marketplace(pair.marketplace)
    found = snapshot_findings(
        SnapshotSignals(("BUYABLE", "DISCOVERABLE"), False, (), fetched),
        rules_view=None,
        schema_items=None,
        imported=False,
        defs=check_ids,
        unsupported=unsupported_checks(matrix, check_ids & set(CHECK_CAPABILITIES)),
    )
    return ScanInputs(
        listing=HealthListing(
            source="live_snapshot", marketplace=marketplace, title="Women's Black Cotton T-Shirt"
        ),
        ref=HealthListingRef(
            source="live_snapshot",
            snapshot_id=snapshot_id,
            listing_id=LISTING,
            marketplace=marketplace,
            category=pair.category,
            fetched_at=fetched,
        ),
        category=pair.category,
        defs=_defs(pair),
        finding_set=found,
    )


@pytest.mark.parametrize("pair", SNAPSHOT_PAIRS, ids=[p.marketplace for p in SNAPSHOT_PAIRS])
async def test_snapshot_scan_with_loaded_definitions_ends_unavailable(
    world: _World, monkeypatch: pytest.MonkeyPatch, pair: PairDefs
) -> None:
    """The main prod path (a Kuinn listing with a snapshot is scanned as the snapshot)."""
    scan_id, snapshot = uuid4(), uuid4()
    world.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=None, started_at=None
    )

    async def inputs(_uow: Any, snapshot_id: UUID, *, missing: Any) -> ScanInputs:
        assert snapshot_id == snapshot
        return _snapshot_inputs(pair, snapshot)

    monkeypatch.setattr(health_jobs, "snapshot_scan_inputs", inputs)
    payload = {"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "manual"}

    outcome = await health_jobs.run_health_scan(_ctx(payload))

    assert outcome.result == {"status": "unavailable", "scan_id": str(scan_id)}
    assert outcome.status == "succeeded" and outcome.zero_reservation
    assert len(world.reserved) == 1 and len(world.seam_calls) == 1
    sent = {f.check_id: f.result for f in world.seam_calls[0].deterministic_findings}
    if pair.marketplace == "flipkart":  # nothing measurable on Flipkart yet
        assert {sent[c] for c in ("C01", "C02", "C04", "C05")} == {"no_data"}
    else:
        assert sent["C01"] == "score"
    await world.persist(outcome)
    assert world.scans.added[scan_id]["status"] == "unavailable"


# ---- the real input builders, over the input tests' fake units of work ----
# The cases above fake `draft_scan_inputs` / `snapshot_scan_inputs`. These run the real builders
# (canonical draft, health listing, findings, capability gate) with the seed's definitions, so the
# code a prod scan first reaches once definitions exist is covered end to end with them. The
# rules, PTD and schema-check loaders stay patched, as in the input tests.


@pytest.fixture
def draft_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.listing_health import inputs as inputs_module
    from mkos_schemas.codes import ErrorCode
    from mkos_schemas.enums import ErrorSource
    from mkos_schemas.errors import ErrorItem, ErrorReport

    missing = ErrorItem(
        field="attributes.color",
        error_code=ErrorCode.MISSING_ATTRIBUTE,
        message="Colour is required.",
        source=ErrorSource.SCHEMA,
        retryable=False,
    )

    async def rules_check(*_a: Any) -> Any:
        return SimpleNamespace(
            report=ErrorReport(status="failed", errors=[missing]),
            ruleset=SimpleNamespace(rules=[]),
        )

    async def schemas(*_a: Any, **_k: Any) -> tuple[Any, None]:
        return object(), None

    monkeypatch.setattr(inputs_module, "rules_check", rules_check)
    monkeypatch.setattr(inputs_module, "current_schemas", schemas)
    monkeypatch.setattr(
        inputs_module, "check_source", lambda *_a: ErrorReport(status="passed", errors=[])
    )


async def test_the_real_draft_builder_with_loaded_definitions_ends_unavailable(
    world: _World, monkeypatch: pytest.MonkeyPatch, draft_loaders: None
) -> None:
    from app.services.listing_health import inputs as inputs_module

    from .test_health_draft_scan_inputs import LISTING as DRAFT_LISTING
    from .test_health_draft_scan_inputs import VERSION as DRAFT_VERSION
    from .test_health_draft_scan_inputs import _Uow as _DraftUow

    pair = next(
        p for p in PAIRS if (p.marketplace, p.category) == ("amazon", "ethnic_wear_kurta_sets")
    )
    scan_id = uuid4()
    world.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=DRAFT_LISTING, started_at=None
    )
    built: list[ScanInputs] = []

    async def inputs(_uow: Any, listing_id: UUID, version_id: UUID) -> ScanInputs | None:
        got = await inputs_module.draft_scan_inputs(
            _DraftUow(defs=_defs(pair)),  # type: ignore[arg-type]
            listing_id,
            version_id,
        )
        assert got is not None
        built.append(got)
        return got

    monkeypatch.setattr(health_jobs, "draft_scan_inputs", inputs)
    payload = {
        "scan_id": str(scan_id),
        "listing_version_id": str(DRAFT_VERSION),
        "reason": "manual",
    }

    outcome = await health_jobs.run_health_scan(_ctx(payload))

    assert outcome.result == {"status": "unavailable", "scan_id": str(scan_id)}
    assert outcome.status == "succeeded" and outcome.zero_reservation
    assert len(world.reserved) == 1 and len(world.seam_calls) == 1
    sent = {f.check_id: f for f in world.seam_calls[0].deterministic_findings}
    assert sent["A01"].status == "fail"  # the real findings, from the real draft
    assert {sent[c].result for c in ("C01", "C02", "C04")} == {"not_applicable"}
    assert built[0].defs is not None and built[0].defs.checks_version == pair.checks_version
    await world.persist(outcome)
    assert world.scans.added[scan_id]["status"] == "unavailable"


@pytest.mark.parametrize("marketplace", ["amazon", "flipkart"])
async def test_the_real_snapshot_builder_with_loaded_definitions_ends_unavailable(
    world: _World, monkeypatch: pytest.MonkeyPatch, marketplace: str
) -> None:
    from app.services.listing_health import inputs as inputs_module
    from mkos_schemas.errors import ErrorReport

    from .test_health_scan_inputs import _Capabilities, _Row, _seeded
    from .test_health_scan_inputs import _Uow as _SnapshotUow

    pair = next(
        p for p in PAIRS if (p.marketplace, p.category) == (marketplace, "ethnic_wear_kurta_sets")
    )
    state: dict[str, Any] = {"capabilities": _seeded()}

    async def load_rules(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(ruleset=None, template=None)

    async def schemas(*_a: Any, **_k: Any) -> tuple[Any, None]:
        return object(), None

    monkeypatch.setattr(inputs_module, "load_rules", load_rules)
    monkeypatch.setattr(inputs_module, "current_schemas", schemas)
    monkeypatch.setattr(inputs_module, "rules_view", lambda *_a, **_k: ErrorReport(status="passed"))
    monkeypatch.setattr(inputs_module, "snapshot_schema_items", lambda *_a: [])
    monkeypatch.setattr(inputs_module, "_capability_source", lambda _uow: _Capabilities(state))

    row = _Row(marketplace=marketplace, issues=[{"code": "1", "severity": "WARNING"}])
    scan_id = uuid4()
    world.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=None, started_at=None
    )

    async def inputs(_uow: Any, snapshot_id: UUID, *, missing: Any) -> ScanInputs | None:
        got = await inputs_module.snapshot_scan_inputs(
            _SnapshotUow(row, defs=_defs(pair)),  # type: ignore[arg-type]
            snapshot_id,
        )
        assert got is not None and got.defs is not None
        return got

    monkeypatch.setattr(health_jobs, "snapshot_scan_inputs", inputs)
    payload = {"scan_id": str(scan_id), "snapshot_id": str(row.id), "reason": "manual"}

    outcome = await health_jobs.run_health_scan(_ctx(payload))

    assert outcome.result == {"status": "unavailable", "scan_id": str(scan_id)}
    assert outcome.status == "succeeded" and outcome.zero_reservation
    assert len(world.reserved) == 1 and len(world.seam_calls) == 1
    sent = {f.check_id: f for f in world.seam_calls[0].deterministic_findings}
    if marketplace == "flipkart":  # the seeded matrix measures nothing on Flipkart yet
        assert {sent[c].result for c in ("C01", "C02", "C05")} == {"no_data"}
    else:
        assert sent["C02"].status == "warn"  # the real issues finding, from the row
    await world.persist(outcome)
    assert world.scans.added[scan_id]["status"] == "unavailable"
