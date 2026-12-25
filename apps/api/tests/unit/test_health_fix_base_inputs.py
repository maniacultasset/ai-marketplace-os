"""A health fix is judged on the inputs of its base scan, or refused before it spends anything.

The check job builds the base scan's request again and compares its input digest and the engine
version with the stored ones (`health_fix_job._scan_truth`). These tests run the real loaders,
rules engine, seller overlay, marketplace check, builders and digest over a fake unit of work, and
take each base's digest from the job that makes it (the scan job, or the fix's own re-score);
only the rows, the rule and capability loaders and the engine are stand-ins. They prove that the
digest builds again for an unchanged listing whatever the base is (a draft scan, a snapshot scan,
a fix's own after-scan) and that a change of any input refuses the fix. Proved over the database
in `tests/integration/test_health_fix_base_inputs_db.py`."""

from __future__ import annotations

import copy
import dataclasses
import json
import types
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.core.resolved_facts import FamilySummary, ResolvedFact, for_rules
from app.repositories.listings import PreviewSource, SourceProduct
from app.repositories.templates import PinnedTemplate
from app.services import listings as listings_service
from app.services import pipeline_deps
from app.services.generation_result import recheck
from app.services.listing_health import inputs as inputs_module
from app.services.listing_health import report_fields as rf
from app.services.listing_health.findings import Missing
from app.services.listing_health.fix_apply import apply_changes
from app.services.listing_health.seller_truth import NO_TRUTH
from app.services.listing_health.store import input_digest
from app.services.listing_health.trust import check_report
from app.services.publish_rules import keep_published_text
from app.services.rules_loader import LoadedRules
from app.workers import health_fix_job as job
from app.workers import health_jobs, health_seam, scan_refresh
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload
from app.workers.registry import JobContext
from mkos_pipeline import evaluate_listing
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, ListingStatus
from mkos_schemas.health import FixChange, HealthReport
from mkos_schemas.jobs import ModelCredentials
from tests.adapters.amazon_support import template as seeded_template
from tests.rules_engine_builders import rule, ruleset
from tests.unit.test_health_pack_version import released
from tests.unit.test_health_scan_inputs import DEFS, FETCHED, KURTA, _Capabilities, _Row, _seeded
from tests.unit.test_photo_targets import _facts

TENANT, LISTING, PRODUCT = uuid.uuid4(), uuid.uuid4(), uuid.UUID(int=1)
VERSION, TEMPLATE = uuid.uuid4(), uuid.uuid4()
ENGINE = "health-1.0"
FIXTURES = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures"
REPORT = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
VOICE = {"audience": "Working women", "words_to_avoid": ["cheap"]}
CONTENT: dict[str, Any] = {
    "content": {
        "title": "Navy Cotton Kurta for Women",
        "bullets": ["Soft cotton"],
        "description": "A navy kurta.",
    },
    "keywords": {"search_terms": ["kurta"], "hidden_terms": []},
    # the version holds an AI fabric the seller never gave, and a colour the seller spells
    # otherwise: the overlay drops the first and replaces the second
    "attributes": {"color": "navy blue", "fabric_type": "Cotton"},
}


def _fact(key: str, value: Any, source: str = "seller") -> ResolvedFact:
    return ResolvedFact(key=key, value=value, normalized=value, source=source)


class _DigestMadeError(Exception):
    """Ends the scan job at the read it hands its request's digest to."""

    def __init__(self, digest: bytes) -> None:
        super().__init__("digest")
        self.digest = digest


class World:
    """One listing, its product, versions, snapshots and scans, as the job's reads see them."""

    def __init__(self) -> None:
        seeded = seeded_template()
        self.pinned = PinnedTemplate(TEMPLATE, 1, "KURTA", None, seeded.template)
        self.rules = LoadedRules(
            ruleset=ruleset(rule({"type": "max_length", "limit": 120})),
            template=seeded.template,
            template_id=TEMPLATE,
            template_version=1,
        )
        self.facts = _facts(color=_fact("color", "Navy"), neckline=_fact("neckline", "Mandarin"))
        self.voice: Any = VOICE
        self.rejections: dict[str, str] = {}
        self.adopted = False
        self.defs: Any = DEFS
        self.versions: dict[uuid.UUID, Any] = {}
        self.snapshots: dict[uuid.UUID, Any] = {}
        self.scan: Any = None
        self.scan_uow: Any = None
        self.listing = types.SimpleNamespace(
            id=LISTING,
            tenant_id=TENANT,
            product_id=PRODUCT,
            marketplace="amazon",
            category=KURTA,
            status="generating",
            status_reason=None,
            current_version_id=VERSION,
            published_version_id=None,
            approved_version_id=None,
            paused_at=None,
            archived_at=None,
            locked_paths=[],
        )
        self.job_id, self.fix_id = uuid.uuid4(), uuid.uuid4()
        self.add_version(VERSION, 1, CONTENT)

    def add_version(self, version_id: uuid.UUID, number: int, content: Any) -> None:
        self.versions[version_id] = types.SimpleNamespace(
            id=version_id,
            version=number,
            content_json=json.loads(json.dumps(content)),
            category_template_id=TEMPLATE,
            locale="en-IN",
        )
        self.listing.current_version_id = version_id

    def stored(self, *, reason: str = "manual", **target: Any) -> Any:
        columns = {"listing_id": None, "listing_version_id": None, "snapshot_id": None, **target}
        self.scan = types.SimpleNamespace(
            id=uuid.uuid4(),
            status="succeeded",
            reason=reason,
            report=REPORT,
            engine_version=ENGINE,
            input_digest=None,
            **columns,
        )
        return self.scan

    async def scanned(self, **target: Any) -> Any:
        """A finished scan of `target`, with the digest the scan job itself (`_run_health_scan`)
        makes of its request: the one it asks for a reusable scan with."""
        scan = self.stored(**target)
        payload = {"scan_id": str(scan.id), "reason": "manual"}
        for name in ("listing_version_id", "snapshot_id"):
            if getattr(scan, name) is not None:
                payload[name] = str(getattr(scan, name))
        job_id = uuid.uuid4()
        uow = self.uow()
        entity = types.SimpleNamespace(
            entity_type="health_scan",
            entity_id=scan.id,
            listing_id=scan.listing_id,
            started_at=None,
        )

        async def job_row(_id: uuid.UUID) -> Any:
            return entity

        async def no_scan(_id: uuid.UUID) -> None:
            return None

        async def reusable(digest: bytes, *_a: Any) -> Any:
            raise _DigestMadeError(digest)

        uow.job_runs = types.SimpleNamespace(get_by_id=job_row)
        uow.health_scans = types.SimpleNamespace(get=no_scan, reusable=reusable)
        self.scan_uow = uow
        with pytest.raises(_DigestMadeError) as made:
            await health_jobs._run_health_scan(
                JobContext(job_id, TENANT, JobKind.HEALTH_SCAN, "req-scan", payload)
            )
        scan.input_digest = made.value.digest
        return scan

    def ctx(self, **extra: Any) -> JobContext:
        payload = {
            "mode": "health_fix",
            "listing_id": str(LISTING),
            "fix_id": str(self.fix_id),
            "scan_id": str(self.scan.id),
            "base_version_id": str(self.listing.current_version_id),
            "issue_keys": ["t03:title_missing_fit"],
            "target_fields": ["content.title"],
            **extra,
        }
        return JobContext(self.job_id, TENANT, JobKind.LISTING_GENERATE, "req-fix", payload)

    async def load(self, **extra: Any) -> Any:
        ctx = self.ctx(**extra)
        return await job._load(ctx, HealthFixPayload.model_validate(ctx.payload))

    def uow(self) -> Any:
        world = self

        def found(value: Any) -> Any:
            async def read(*_a: Any, **_k: Any) -> Any:
                return value() if callable(value) else value

            return read

        async def preview(listing_id: uuid.UUID, *, version: Any) -> PreviewSource:
            return PreviewSource(
                listing_id=listing_id,
                marketplace="amazon",
                category=KURTA,
                status=world.listing.status,
                product=SourceProduct(id=PRODUCT, sku="SKU-1", variation_theme=None),
                version=version,
                template=world.pinned,
                live=world.listing.published_version_id is not None,
            )

        async def version(_listing_id: uuid.UUID, version_id: uuid.UUID) -> Any:
            return world.versions.get(version_id)

        async def snapshot(snapshot_id: uuid.UUID) -> Any:
            return world.snapshots.get(snapshot_id)

        space = types.SimpleNamespace
        return space(
            session=None,
            job_runs=space(
                get_by_id=found(space(listing_id=LISTING, created_by=uuid.uuid4(), started_at=None))
            ),
            listings=space(
                get=found(world.listing),
                preview_source=preview,
                latest_generate_job_id=found(world.job_id),
                import_rooted=found(lambda: world.adopted),
                brought_in_titles=found(frozenset()),
            ),
            listing_versions=space(get=version),
            listing_snapshots=space(get=snapshot, tenant_id=TENANT),
            listing_items=space(for_listing=found([])),
            optimization_versions=space(
                get=found(
                    space(
                        listing_id=LISTING,
                        state="proposed",
                        after_version_id=None,
                        before_version_id=world.listing.current_version_id,
                    )
                )
            ),
            health_scans=space(get=found(lambda: world.scan)),
            product_facts=space(
                resolve=found(lambda: world.facts),
                resolve_family=found(lambda: (world.facts, ())),
                critical_keys=found(frozenset({"fabric_type"})),
            ),
            products=space(photo_rejections=found(lambda: world.rejections)),
            brand_profile=space(for_prompt=found(lambda: {"brand_voice": world.voice})),
            evaluation_defs=space(current=found(lambda: world.defs)),
            templates=space(
                current=found(space(id=TEMPLATE, version=1, template=world.pinned.template)),
                categories_for_product_type=found([KURTA]),
            ),
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    made = World()

    class Scope:
        async def __aenter__(self) -> Any:
            return made.uow()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    class ScanScope(Scope):
        async def __aenter__(self) -> Any:
            return made.scan_uow

    async def load_rules(*_a: Any, **_k: Any) -> LoadedRules:
        # a real load stamps its own time
        fresh = made.rules.ruleset.model_copy(update={"loaded_at": datetime.now(UTC)})
        return dataclasses.replace(made.rules, ruleset=fresh)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def no_schema(*_a: Any, **_k: Any) -> tuple[None, None]:
        return None, None

    async def sku(*_a: Any) -> str:
        return "SKU-1"

    state = {"capabilities": _seeded()}
    monkeypatch.setattr(job, "tenant_uow", lambda _t: Scope())
    monkeypatch.setattr(health_jobs, "tenant_uow", lambda _t: ScanScope())
    monkeypatch.setattr(health_jobs, "v2_feature_on", lambda *_a, **_k: True)
    for name in ("plan_refresh", "_mirror_target", "_keyword_target", "scan_sku"):
        monkeypatch.setattr(health_jobs, name, nothing)
    for module in (job, listings_service, inputs_module):
        monkeypatch.setattr(module, "load_rules", load_rules)
    monkeypatch.setattr(inputs_module, "current_schemas", no_schema)
    monkeypatch.setattr(inputs_module, "_capability_source", lambda _u: _Capabilities(state))
    monkeypatch.setattr(job, "product_sku", sku)
    monkeypatch.setattr(health_seam, "engine_version", lambda: ENGINE)
    return made


def _snapshot(world: World, **over: Any) -> uuid.UUID:
    row = _Row(id=uuid.uuid4(), **{"listing_id": LISTING, **over})
    world.snapshots[row.id] = row
    return row.id


async def _refused(world: World, message: str = job.STALE_SCAN) -> None:
    with pytest.raises(JobFailed) as caught:
        await world.load()
    failed = caught.value
    assert failed.report.error_code == ErrorCode.GENERATION_FAILED
    assert [e.message for e in failed.report.errors] == [message]
    assert failed.zero_reservation is True and failed.persist is None


DRAFT = {"listing_id": LISTING, "listing_version_id": VERSION}


# ---- the digest builds again for every kind of base scan ----


async def test_an_unchanged_draft_scan_builds_again(world: World) -> None:
    await world.scanned(**DRAFT)
    loaded = await world.load()
    assert loaded.truth.facts == {"color": "Navy", "neckline": "Mandarin"}
    assert loaded.truth.brand_profile["brand_voice"]["audience"] == "Working women"


@pytest.mark.parametrize("linked", [True, False])
async def test_an_unchanged_snapshot_scan_builds_again(world: World, linked: bool) -> None:
    """An imported snapshot (no Kuinn listing on its row) was judged with no seller facts or
    voice, so its fix is too, though the listing's product has both."""
    snapshot = _snapshot(world, listing_id=LISTING if linked else None)
    await world.scanned(snapshot_id=snapshot)
    loaded = await world.load()
    assert (loaded.truth == NO_TRUTH) is not linked


READ_AT = datetime.now(UTC) - timedelta(minutes=1)


@pytest.mark.parametrize(
    "missing", [Missing(READ_AT), Missing(READ_AT, "SKU-1")], ids=["listing", "size"]
)
async def test_a_scan_of_a_gone_listing_builds_again_from_its_own_report(
    world: World, monkeypatch: pytest.MonkeyPatch, missing: Missing
) -> None:
    """What the live read no longer found is in no row: the stored C01 evidence, echoed by the
    engine and kept as JSON, is what the digest is built from again. Without it every fix of a gone
    listing would be refused with "scan again", for ever."""
    # the listing's row is days old; a size is named only on a row the 24-hour rule still takes
    fetched = FETCHED if missing.seller_sku is None else READ_AT - timedelta(hours=1)
    snapshot = _snapshot(world, fetched_at=fetched)
    sent: list[Any] = []

    async def plan(*_a: Any, **_k: Any) -> Any:
        return types.SimpleNamespace()

    async def refresh(*_a: Any) -> Any:
        return scan_refresh.Refreshed(snapshot, "not_found", "none", missing=missing)

    def request(*args: Any, **kwargs: Any) -> Any:
        sent.append(inputs_module.evaluate_request(*args, **kwargs))
        return sent[-1]

    monkeypatch.setattr(health_jobs, "plan_refresh", plan)
    monkeypatch.setattr(health_jobs, "refresh_snapshot", refresh)
    monkeypatch.setattr(health_jobs, "evaluate_request", request)
    scan = await world.scanned(snapshot_id=snapshot)
    credentials = ModelCredentials(provider="openai", api_key="sk-test-not-real", model="m")
    report = await evaluate_listing(sent[0], credentials)
    gates = {c.check_id for c in DEFS.checks if c.hard_gate}
    checked = check_report(report, sent[0], defs_hard_gates=gates)
    assert isinstance(checked, HealthReport)  # trusted: the read's time was sent
    assert ("C01" in checked.hard_gates) is (missing.seller_sku is None)
    stored = json.loads(json.dumps(rf.stored_report(checked)))

    scan.report = stored
    assert (await world.load()).truth != NO_TRUTH
    # a report without that evidence was made from another request
    plain = copy.deepcopy(stored)
    for dim in plain["dimensions"]:
        for check in dim["checks"]:
            if check["id"] == "C01":
                check["evidence"] = check["evidence"][:0]
    scan.report = plain
    await _refused(world)


@pytest.mark.parametrize("approval", [None, "open", "approval_required", "not_eligible", "unknown"])
async def test_a_scan_that_read_the_approval_builds_again_from_its_own_report(
    world: World, monkeypatch: pytest.MonkeyPatch, approval: Any
) -> None:
    """The approval is in no row: the stored C04 evidence is what the digest is built from again.
    Without it every fix of such a scan would be refused with "scan again", for ever."""
    snapshot = _snapshot(world)
    sent: list[Any] = []

    async def plan(*_a: Any, **_k: Any) -> Any:
        return types.SimpleNamespace()

    async def refresh(*_a: Any) -> Any:
        return scan_refresh.Refreshed(snapshot, "read", "skipped", approval=approval)

    def request(*args: Any, **kwargs: Any) -> Any:
        sent.append(inputs_module.evaluate_request(*args, **kwargs))
        return sent[-1]

    monkeypatch.setattr(health_jobs, "plan_refresh", plan)
    monkeypatch.setattr(health_jobs, "refresh_snapshot", refresh)
    monkeypatch.setattr(health_jobs, "evaluate_request", request)
    scan = await world.scanned(snapshot_id=snapshot)
    credentials = ModelCredentials(provider="openai", api_key="sk-test-not-real", model="m")
    report = await evaluate_listing(sent[0], credentials)
    gates = {c.check_id for c in DEFS.checks if c.hard_gate}
    checked = check_report(report, sent[0], defs_hard_gates=gates)
    assert isinstance(checked, HealthReport)
    assert "C04" not in checked.hard_gates  # a missing approval never makes a listing Critical
    scan.report = json.loads(json.dumps(rf.stored_report(checked)))
    assert (await world.load()).truth != NO_TRUTH


async def _rescored(
    world: World, monkeypatch: pytest.MonkeyPatch, *changes: FixChange, merge: Any = job._merged
) -> Any:
    """The check job's own re-score of a title fix, by its real code: `_rules`, the marketplace
    check and `_rescore`. Then the fix's version is stored as the persist stores it (its number
    and status stamped) with the after-scan's digest, and is the listing's current version."""

    async def evaluate(*_a: Any) -> Any:
        return HealthReport.model_validate(REPORT)

    async def no_records(*_a: Any) -> Decimal:
        return Decimal("0")

    monkeypatch.setattr(health_seam, "call_evaluate_listing", evaluate)
    monkeypatch.setattr(job, "check_report", lambda report, *_a, **_k: report)
    monkeypatch.setattr(job, "_store_records", no_records)
    loaded = await world.load()
    title = FixChange(field_path="content.title", after="Navy Cotton Straight Kurta for Women")
    merged = merge(loaded, changes or [title])
    version_id = uuid.uuid4()
    report = job._rules(loaded, merged)
    credentials = types.SimpleNamespace(timeout_seconds=1)
    score = await job._rescore(world.ctx(), loaded, merged, version_id, report, credentials)
    # an adopted listing's persist (`adopted_generated`) keeps the published text left out
    kept = keep_published_text(loaded.published, merged)
    kept = kept.model_copy(update={"version": 9, "status": ListingStatus.NEEDS_REVIEW})
    world.add_version(version_id, 9, kept.model_dump(mode="json"))
    scan = world.stored(reason="fix_verify", listing_id=LISTING, listing_version_id=version_id)
    scan.input_digest = score.digest
    return loaded


async def test_a_fixs_after_scan_is_a_base_that_builds_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.scanned(**DRAFT)
    first = await _rescored(world, monkeypatch)
    second = await world.load()
    assert second.truth == first.truth != NO_TRUTH


def _adopt(world: World) -> None:
    """The listing came from the marketplace, and its published text has hidden search words."""
    keywords = {"search_terms": ["kurta"], "hidden_terms": ["ethnic", "tunic"]}
    world.add_version(VERSION, 1, {**CONTENT, "keywords": keywords})
    world.adopted, world.listing.published_version_id = True, VERSION


BLANKED = FixChange(field_path="keywords.hidden_terms", after=[])
LONGER = FixChange(field_path="content.description", after="A navy cotton kurta for work.")


async def test_an_adopted_listings_blanked_text_is_scored_as_it_is_saved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _adopt(world)
    await world.scanned(**DRAFT)
    loaded = await _rescored(world, monkeypatch, BLANKED, LONGER)
    merged = job._merged(loaded, [BLANKED, LONGER])
    assert merged.keywords.hidden_terms == ["ethnic", "tunic"]
    assert merged.content.description == LONGER.after
    assert job._restored(loaded, merged) == ["content.description"]
    assert (await world.load()).truth == loaded.truth


async def test_guard_must_fail_an_adopted_fix_scored_without_the_kept_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _adopt(world)
    await world.scanned(**DRAFT)

    def bare(loaded: Any, changes: Any) -> Any:
        return apply_changes(loaded.base, list(changes), loaded.locked)

    await _rescored(world, monkeypatch, BLANKED, LONGER, merge=bare)
    await _refused(world)


async def test_a_kuinn_listing_may_drop_its_own_text(world: World) -> None:
    _adopt(world)
    world.adopted = False
    await world.scanned(**DRAFT)
    loaded = await world.load()
    assert loaded.published is None
    assert job._restored(loaded, job._merged(loaded, [LONGER])) == []
    assert job._merged(loaded, [BLANKED]).keywords.hidden_terms == []


async def test_guard_must_fail_without_the_seller_overlay_the_after_scan_does_not(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-score's rules report before the overlay: another set of findings than a draft scan
    of the same version has, so its digest would refuse an honest second fix."""

    def bare(loaded: Any, merged: Any) -> Any:
        facts = for_rules(loaded.family[0])
        return recheck(merged, loaded.rules, facts, rejections=loaded.rejections)

    await world.scanned(**DRAFT)
    monkeypatch.setattr(job, "_rules", bare)
    await _rescored(world, monkeypatch)
    await _refused(world)


async def test_an_imported_listings_after_scan_keeps_building_without_the_truth(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first fix's base is an imported snapshot, so its after-scan has no facts or voice. The
    draft's own inputs now carry the product's: the second fix is still accepted, and it is
    judged without them, as its base was. A third one too."""
    await world.scanned(snapshot_id=_snapshot(world, listing_id=None))
    await _rescored(world, monkeypatch)
    second = await _rescored(world, monkeypatch)
    assert second.truth == NO_TRUTH
    assert (await world.load()).truth == NO_TRUTH


@pytest.mark.parametrize("base", ["draft", "linked", "imported"])
async def test_an_after_scan_with_a_brand_name_builds_again(
    world: World, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    """The re-score sends the product's brand name, as a draft scan does, whatever brand its base
    carried (a snapshot has the marketplace's own spelling)."""
    identity = world.facts.identity.model_copy(update={"brand_name": "Pure Threads"})
    world.facts = world.facts.model_copy(update={"identity": identity})
    if base == "draft":
        await world.scanned(**DRAFT)
    else:
        linked = LISTING if base == "linked" else None
        await world.scanned(snapshot_id=_snapshot(world, listing_id=linked))
    sent: list[Any] = []
    digest = input_digest

    def spy(request: Any) -> bytes:
        sent.append(request.listing.brand)
        return digest(request)

    monkeypatch.setattr(job, "input_digest", spy)
    await _rescored(world, monkeypatch)
    await _rescored(world, monkeypatch)
    await world.load()
    assert sent == ["Pure Threads", "Pure Threads"]


@pytest.mark.parametrize("base", ["draft", "linked", "imported"])
async def test_a_fix_is_judged_with_the_products_name_as_its_base_was(
    world: World, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    """The seller's "Printed Kurta" excuses "Printed" in the copy. A re-score without the name would
    charge the word again and refuse a good fix, and one that does not know what the variants differ
    in would ask the main title for the colour. An imported base had no name, so its fix has none;
    every score of a draft says what its variants differ in."""
    name = "Printed Kurta"
    identity = world.facts.identity.model_copy(update={"title": name})
    family = FamilySummary(theme="size", colours=["navy"], size_run=["m", "l"], cells=[])
    update = {"identity": identity, "level": "style", "family": family}
    world.facts = world.facts.model_copy(update=update)
    if base == "draft":
        await world.scanned(**DRAFT)
    else:
        linked = LISTING if base == "linked" else None
        await world.scanned(snapshot_id=_snapshot(world, listing_id=linked))
    sent: list[Any] = []
    digest = input_digest

    def spy(request: Any) -> bytes:
        sent.append((request.listing.product_name, request.listing.varies_by))
        return digest(request)

    monkeypatch.setattr(job, "input_digest", spy)
    await _rescored(world, monkeypatch)
    await _rescored(world, monkeypatch)
    await world.load()
    assert sent == [(None if base == "imported" else name, ["size"])] * 2


async def test_only_a_fixs_after_scan_may_match_without_the_truth(world: World) -> None:
    facts, world.facts = world.facts, _facts()
    voice, world.voice = world.voice, None
    await world.scanned(**DRAFT)
    assert (await world.load()).truth == NO_TRUTH
    world.facts, world.voice = facts, voice  # the seller added them after the scan
    await _refused(world)


# ---- a changed input refuses the fix ----


def _facts_edited(world: World, _patch: Any) -> None:
    world.facts = _facts(color=_fact("color", "Maroon"), neckline=_fact("neckline", "Mandarin"))


def _voice_edited(world: World, _patch: Any) -> None:
    world.voice = {**VOICE, "words_to_avoid": ["cheap", "best"]}


def _rules_changed(world: World, _patch: Any) -> None:
    world.rules = LoadedRules(
        ruleset=ruleset(rule({"type": "max_length", "limit": 5})),
        template=world.rules.template,
        template_id=TEMPLATE,
        template_version=1,
    )


def _pack_released(_world: World, patch: Any) -> None:
    released(patch, KURTA)


def _engine_moved(_world: World, patch: Any) -> None:
    patch.setattr(health_seam, "engine_version", lambda: "health-2.0")


def _engine_unknown(world: World, patch: Any) -> None:
    patch.setattr(health_seam, "engine_version", lambda: None)
    world.scan.engine_version = None


def _no_digest(world: World, _patch: Any) -> None:
    world.scan.input_digest = None


def _unreadable(_world: World, patch: Any) -> None:
    def refuse(_source: Any) -> Any:
        raise ValueError("not a listing")

    patch.setattr(inputs_module, "canonical_listing", refuse)


CHANGES = [
    _facts_edited,
    _voice_edited,
    _rules_changed,
    _pack_released,
    _engine_moved,
    _engine_unknown,
    _no_digest,
    _unreadable,
]


@pytest.mark.parametrize("change", CHANGES)
async def test_a_changed_input_refuses_the_fix(
    world: World, monkeypatch: pytest.MonkeyPatch, change: Any
) -> None:
    await world.scanned(**DRAFT)
    await world.load()  # guard: accepted before the change
    change(world, monkeypatch)
    await _refused(world)


async def test_a_gone_snapshot_refuses_the_fix(world: World) -> None:
    snapshot = _snapshot(world)
    await world.scanned(snapshot_id=snapshot)
    del world.snapshots[snapshot]
    await _refused(world)


async def test_the_refusal_comes_before_any_reservation_or_model_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_a: Any) -> Any:
        raise AssertionError("spent on a stale scan")

    def no_credentials(_s: Any) -> Any:
        raise AssertionError("read the seam credentials")

    await world.scanned(**DRAFT)
    world.voice = None
    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(pipeline_deps, "health_credentials", no_credentials)
    monkeypatch.setattr(job, "_reserve", never)
    monkeypatch.setattr(job, "_propose", never)
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(world.ctx())
    assert [e.message for e in caught.value.report.errors] == [job.STALE_SCAN]


async def test_the_apply_job_is_never_compared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its check job passed and moved the listing: a facts edit since must not fail it."""

    def never() -> str:
        raise AssertionError("the apply job read the engine version")

    await world.scanned(**DRAFT)
    _facts_edited(world, None)
    monkeypatch.setattr(health_seam, "engine_version", never)
    loaded = await world.load(checked_event_id=str(uuid.uuid4()))
    assert loaded.truth == NO_TRUTH


async def test_no_definitions_keep_their_own_refusal(world: World) -> None:
    """A category with no checks now: the job's "could not check this fix", not "scan again"."""
    await world.scanned(**DRAFT)
    world.defs = None
    assert (await world.load()).defs is None
