"""V2 M1-04 release guard: with the `checks load` definitions in place and the frozen pre-engine
pipeline in prod (no `evaluate_listing`; V2-DECISIONS 39-40), a scan still ends `unavailable`:
never `failed`, never an exception (a 5xx on the read). Loading the definitions takes a scan past
`CATEGORY_NOT_MAPPED`, builds a real `EvaluateRequest` from them, reserves the scan budget and
reaches the real seam, which finds no entry point; the reservation is zeroed and one
`unavailable` row is written. Every unit of work is faked; the definitions are the seed's own, as
`EvaluationDefsRepository.current` hands them back, for every seeded pair."""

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
        checks_version=pair.checks_version, dimensions=pair.dimensions, checks=pair.checks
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
    monkeypatch.setattr(health_jobs, "v2_feature_on", lambda *_a: True)  # prod: on, all brands

    async def no_mirror(*_a: Any) -> None:
        return None

    async def sku(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(health_jobs, "_mirror_target", no_mirror)
    monkeypatch.setattr(health_jobs, "scan_sku", sku)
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
