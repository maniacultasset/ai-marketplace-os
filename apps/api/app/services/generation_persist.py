"""The generation job's writes, inside its one fenced terminal transaction (S18 T15; D7; CP2, CP10;
CANON.md:113: the backend is the only writer of listing versions, `validation_runs` and
`agent_runs`).

`make_persist(plan)` returns the `persist(uow)` the wrapper runs after the fence lock:

1. the listing `FOR UPDATE`; it must still be `generating` and owned by this job (the newest
   `listing_generate` job of the listing), else nothing is written;
2. a saved version (`plan.move.saves_version`): `origin` `regeneration` when a
   `regenerate_requested` row names the job, else `generation`; `parent_version_id` the old
   current version; `generated_by_user_id` the human who triggered the job; the job id,
   `attempts_used` (CP2: the port calls the deps saw), the rules and template pins, the locale
   and the pipeline's image reports as given; the listing's `version` and `status` are stamped
   (CP3) and it becomes current;
3. one `rules_engine` run per recorded `validate_rules` call (attempt k, version NULL) and, with a
   version, the backend's re-check (attempt n+1, linked to it), each with the pins and the
   `facts_digest`;
3b. SI9 B4: before the version insert, the marketplace check (`adapter_check`) on the content;
   a blocking check turns the move into `blocked` (`escalate`, CP-D1), and its items are synced
   under source `schema` after the image findings;
4. SI4 A10: the fix pass's trail (`record_auto_fixes`: each fixed item's row closed
   `auto_fixed` with its `action_taken`, one `listing.auto_fixed` audit row per fix), then the
   re-check's issue sync; then A13's questions: tasks whose issues all closed are cancelled, and
   the open error rows only the seller can fix open or reuse one task each (the move becomes
   `blocked/human_task_open`);
5. one `agent_runs` row per record (`ON CONFLICT (id) DO NOTHING`), linked to the version when
   one was saved, with the job's `run_reason` and `run_scope` (0033, client feedback 14);
6. the move, with the job as actor.

v2-5 W2-A (review gap A): on an adopted listing the move and the three issue syncs of steps 3b
and 4 read the reports through `adopted_checks` (only what its PATCH would send blocks or opens
a row, `adopted_move`; no `vision_model` sync, as its photos are never sent), unless the plan's
`firm_block` keeps a `blocked` move. The runs keep the whole report. Published text the generation left out is
kept in the saved version (`adopted_generated`): the PATCH cannot remove it, and the approve
refuses a version that removes it.

SI3: when the plan carries a photo decision, `apply_photo_decision` runs first, right after the
listing lock (`services/photo_facts_store.py`: the product lock, the superseded check, the guarded
photo writes and questions, their audit rows, the re-read). The version-linked re-check then
stamps `recheck_digest(pre, reread, pinned, children)` (a family's children as read with `pre`,
SI2 D9), so a listing generated with photo facts stays approvable, while a seller change made
during the run still voids it. The applied photo set is written into the job's result dict as
`photo_set` (the skip rule's record). Photo questions never block the listing (SI3 shared
blocking rule).

Every insert is idempotent or fenced, so a replayed terminal write writes nothing twice.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.enums import ErrorSource, ListingStatus, Marketplace
from mkos_schemas.errors import ErrorReport
from mkos_schemas.images import ImageReport
from mkos_schemas.jobs import CategoryTemplate
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.validation import ValidationResult

from app.core.logging import get_logger
from app.core.resolved_facts import ProductFacts, recheck_digest
from app.core.run_tags import NO_TAGS, RunTags
from app.repositories.listings import JobActor, NewVersion, SourceVersion
from app.repositories.uow import TenantUnitOfWork
from app.services.adapter_check import adapter_check, without_repeats
from app.services.auto_fix.fixers import FixRecord
from app.services.generation_result import Move, escalate
from app.services.image_gate import image_issue_report
from app.services.issue_questions import QUESTION_MOVE, open_questions, reconcile_tasks
from app.services.issues import record_auto_fixes, sync_issues
from app.services.keyword_reasons import refresh_keyword_reasons
from app.services.listing_health.fixes import reconcile as reconcile_fix
from app.services.photo_facts import PhotoDecision, PhotoSet
from app.services.photo_facts_store import apply_photo_decision
from app.services.photo_views import listing_findings
from app.services.pipeline_deps import RulesCall
from app.services.remote_preview import request_preview
from app.services.rules_engine import warning_count

log = get_logger(__name__)
GENERATING: Final = "generating"


@dataclass(frozen=True, slots=True)
class Pins:
    rules_version: int
    template_id: uuid.UUID | None
    template_version: int | None
    facts_digest: bytes


@dataclass(frozen=True)
class PersistPlan:
    tenant_id: uuid.UUID
    job_id: uuid.UUID
    listing_id: uuid.UUID
    marketplace: Marketplace
    request_id: str
    created_by: uuid.UUID | None
    move: Move | None
    pins: Pins
    rules_calls: Sequence[RulesCall] = ()
    records: Sequence[AgentRunRecord] = ()
    listing: CanonicalListing | None = None
    image_reports: Sequence[ImageReport] = ()
    recheck: ErrorReport | None = None
    image_reports_stored: Sequence[ImageReport] = ()  # SI4 A14: the deps' preloaded reports
    fixes: tuple[FixRecord, ...] = ()  # SI4 A9/A10: the fix pass's records, for the trail
    attempts_used: int = 0
    version_id: uuid.UUID = field(default_factory=uuid.uuid4)
    # the Outcome's result dict: a persist that finds the listing taken empties its version id
    result: dict[str, Any] | None = None
    # SI3: the photo decision of a trusted result, the facts the context was built from, the photo
    # set the job saw at read time and the one it sent
    photo: PhotoDecision | None = None
    pre_facts: ProductFacts | None = None
    # SI2 D9: a family's children as read with `pre_facts` (empty for a standalone)
    pre_children: Sequence[ProductFacts] = ()
    seen_set: PhotoSet | None = None
    sent_set: PhotoSet = ()
    # SI9 CP-D23: the template the questions offer their answers from
    template: CategoryTemplate | None = None
    # SI11: the dry run the saved version asks for (`resolution` after an automatic fix)
    preview_trigger: Literal["system", "resolution"] = "system"
    # SI11 T15: an auto-fix version (`regeneration` with only `changed_paths` changed, its
    # parent the base version) and the marketplace rows it fixed, closed `deterministic_fix`
    origin: Literal["generation", "regeneration"] | None = None
    changed_paths: tuple[str, ...] | None = None
    closes: tuple[tuple[uuid.UUID, str], ...] = ()
    close_resolution: Literal["deterministic_fix", "ai_correction"] = "deterministic_fix"
    # client feedback 14 (0033): why the job ran and the paths it could change (None: whole)
    run_reason: str | None = None
    run_scope: tuple[str, ...] | None = None
    # 0046 (DOC:412, 462): the cost tags each stored record gets (none known: all NULL, never
    # what the pipeline sent)
    run_tags: RunTags = NO_TAGS
    # v2-5 (PLAN D23): a health fix built on the published version while a rejected fix's
    # version is current names its base as the parent (None: the old current version)
    parent_version_id: uuid.UUID | None = None
    # v2-5 W2-A: a `blocked` move no adopted scope relaxes (a fix whose deterministic re-check
    # failed at apply time, `health_fix_job`)
    firm_block: bool = False


def _run(
    plan: PersistPlan,
    report: ErrorReport,
    attempt: int,
    version_id: uuid.UUID | None,
    duration_ms: int = 0,
) -> ValidationResult:
    return ValidationResult(
        tenant_id=plan.tenant_id,
        listing_id=plan.listing_id,
        listing_version_id=version_id,
        marketplace=plan.marketplace,
        source=ErrorSource.RULES_ENGINE,
        passed=report.passed,
        attempt=attempt,
        rules_version=plan.pins.rules_version,
        duration_ms=duration_ms,
        report=report,
        created_at=datetime.now(UTC),
    )


async def _insert_runs(
    uow: TenantUnitOfWork,
    plan: PersistPlan,
    version_id: uuid.UUID | None,
    recheck_pin: bytes | None = None,
) -> Any:
    """The per-attempt runs (no version) and, with a version, the linked re-check, which it
    returns (None otherwise). The re-check stamps `recheck_pin` when given (SI3), else the
    pre-pipeline pin; the per-attempt runs always keep the pin."""
    pins = plan.pins
    for call in plan.rules_calls:
        await uow.validation_runs.insert(
            _run(plan, call.report, call.attempt, None, call.duration_ms),
            template_id=pins.template_id,
            template_version=pins.template_version,
            facts_digest=pins.facts_digest,
            request_id=plan.request_id,
            warnings=warning_count(call.report),
        )
    if version_id is None or plan.recheck is None:
        return None
    return await uow.validation_runs.insert(
        _run(plan, plan.recheck, min(4, len(plan.rules_calls) + 1), version_id),
        template_id=pins.template_id,
        template_version=pins.template_version,
        facts_digest=pins.facts_digest if recheck_pin is None else recheck_pin,
        request_id=plan.request_id,
        warnings=warning_count(plan.recheck),
    )


async def insert_records(
    uow: TenantUnitOfWork, plan: PersistPlan, version_id: uuid.UUID | None
) -> None:
    for record in plan.records:
        await uow.agent_runs.insert(
            plan.run_tags.apply(record).model_copy(update={"listing_version_id": version_id}),
            reason=plan.run_reason,
            scope=plan.run_scope,
        )


async def _owned(uow: TenantUnitOfWork, plan: PersistPlan) -> Any:
    listing = await uow.listings.get_for_update(plan.listing_id)
    if listing is None or listing.status != GENERATING:
        return None
    if await uow.listings.latest_generate_job_id(listing.id) != plan.job_id:
        return None
    return listing


def _discard(plan: PersistPlan) -> None:
    log.warning(
        "generation.persist_not_owner", job_id=str(plan.job_id), listing_id=str(plan.listing_id)
    )
    if plan.result is not None:
        plan.result.update({"listing_version_id": None, "discarded": True})
        plan.result.pop("photo_read", None)  # SI9 CP-D19: recorded on a saved version only


async def _ask(
    uow: TenantUnitOfWork,
    listing: Any,
    plan: PersistPlan,
    move: Move,
    canonical: CanonicalListing,
    critical: frozenset[str],
) -> Move:
    """SI4 A13 (CP-D6, CP-D14; the shared blocking rule): after the syncs, cancel the questions
    whose issues all closed, then open the questions behind the open error rows whatever the
    rules verdict. Any question means an open blocking issue stands behind it, so the move is
    the seeded `generating → blocked/human_task_open`."""
    await reconcile_tasks(uow, listing)
    asked = await open_questions(
        uow, listing, critical_keys=critical, template=plan.template, images=canonical.images
    )
    if not asked:
        return move
    if plan.result is not None:
        plan.result["status"] = QUESTION_MOVE.to
    return QUESTION_MOVE


async def _apply_photo(uow: TenantUnitOfWork, plan: PersistPlan, listing: Any) -> bytes | None:
    """SI3: the photo decision (module docstring); the re-check digest, or None without one."""
    if plan.photo is None or plan.pre_facts is None:
        return None
    recorded = plan.result is not None and "photo_read" in plan.result  # a saved version only
    if recorded and plan.photo.run_id is None and plan.result is not None:
        # SI9 B7: the photo call failed (no completed record); the listing is still saved
        plan.result["photo_read"] = {"status": "failed", "written": 0, "asked": 0}
    applied = await apply_photo_decision(
        uow,
        job_id=plan.job_id,
        product_id=listing.product_id,
        decision=plan.photo,
        pre_facts=plan.pre_facts,
        seen_set=plan.seen_set,
        sent_set=plan.sent_set,
        now=datetime.now(UTC),
    )
    if applied.record_set is not None and plan.result is not None:
        plan.result["photo_set"] = [list(pair) for pair in applied.record_set]
    if recorded and plan.photo.run_id is not None and plan.result is not None:
        plan.result["photo_read"] = {
            "status": "read",
            "written": min(len(applied.written), 16),
            "asked": min(int(applied.tasks), 16),
        }
    log.info(
        "generation.photo_applied",
        job_id=str(plan.job_id),
        written=len(applied.written),
        tasks=applied.tasks,
        recorded=applied.record_set is not None,
    )
    return recheck_digest(plan.pre_facts, applied.reread, plan.pins.facts_digest, plan.pre_children)


def make_persist(plan: PersistPlan) -> Any:
    """The `registry.Persist` of one generation job (module docstring)."""

    async def persist(uow: TenantUnitOfWork) -> None:
        listing = await _owned(uow, plan)
        saves = plan.move is not None and plan.move.saves_version and plan.listing is not None
        if listing is None:
            if saves:
                _discard(plan)
            return
        digest = await _apply_photo(uow, plan, listing)
        if not saves or plan.listing is None or plan.move is None:
            await _insert_runs(uow, plan, None)
            await insert_records(uow, plan, None)
            return  # the job's terminal hook moves the listing to failed/generation_failed
        if plan.created_by is None:
            raise ValueError("a generation job needs the human who triggered it")
        number = await uow.listing_versions.next_version(listing.id)
        regeneration = await uow.review_decisions.has_regenerate_for_job(plan.job_id)
        # v2-5 W2-A (review gap A): an adopted listing is judged by what its PATCH would send
        # (`adopted_checks`, imported here to break an import cycle): a seller fact it never
        # sends (MRP, price, colour) opens no row, no question and no publish-gate block, and
        # its photos are not checked. The runs keep the whole report. Published text the
        # generation left out (search terms, an imported attribute) is kept in the version, as
        # the PATCH cannot remove it and the approve refuses a removal.
        from app.services.adopted_checks import adopted_generated, adopted_move, adopted_view

        generated, scope = await adopted_generated(uow, listing, plan.listing)
        # SI9 B4 (CP-D2): the marketplace check on the content before the insert, so the
        # version's status stamp is the move's
        adapter = await adapter_check(
            uow,
            listing.id,
            version=SourceVersion(
                plan.version_id,
                number,
                generated.model_dump(mode="json"),
                plan.pins.template_id,
            ),
        )
        rules_issues, market, base = plan.recheck, adapter, plan.move
        if scope is not None:
            if not plan.firm_block:
                base = adopted_move(plan.move, plan.recheck, adapter, scope)
            rules_issues = None if plan.recheck is None else adopted_view(plan.recheck, scope)
            market = None if adapter is None else adopted_view(adapter, scope)
        move = escalate(base, market)
        if plan.result is not None and move is not plan.move:
            plan.result["status"] = move.to
        # client feedback 11: `used_in` of each keyword reason on the copy this version stores,
        # for every generation version (the auto-fix job's trim included), terms no longer
        # listed dropped
        content = refresh_keyword_reasons(generated).model_copy(
            update={
                "version": number,
                "status": ListingStatus(move.to),
                "listing_id": listing.id,
            }
        )
        version = await uow.listing_versions.insert(
            NewVersion(
                id=plan.version_id,
                listing_id=listing.id,
                version=number,
                content_json=content.model_dump(mode="json"),
                image_reports_json=[
                    r.model_dump(mode="json", by_alias=True) for r in plan.image_reports
                ],
                generated_by_user_id=plan.created_by,
                origin=plan.origin or ("regeneration" if regeneration else "generation"),
                parent_version_id=plan.parent_version_id or listing.current_version_id,
                changed_paths=plan.changed_paths,
                locale=content.locale,
                rules_version=plan.pins.rules_version,
                category_template_id=plan.pins.template_id,
                job_id=plan.job_id,
                attempts_used=plan.attempts_used,
            )
        )
        recheck = await _insert_runs(uow, plan, version.id, digest)
        critical = await uow.product_facts.critical_keys()
        if plan.fixes:
            # SI4 A10 (CP-D2): the trail first, so a same-key row an older version left open is
            # the one closed `auto_fixed`, not closed by the sync and then reopened
            await record_auto_fixes(
                uow,
                listing,
                plan.fixes,
                run_id=None if recheck is None else recheck.id,
                version_id=version.id,
                version=number,
                status=move.to,
                job_id=plan.job_id,
                critical_keys=critical,
                cause="regenerate" if regeneration else "generate",
            )
        if recheck is not None and rules_issues is not None:
            # S19 T18 (CP-D2): only the version-linked re-check feeds the issue inbox
            await sync_issues(
                uow,
                listing,
                "rules_engine",
                rules_issues,
                run_id=recheck.id,
                cause="regenerate" if regeneration else "generate",
                version_id=version.id,
                job_id=plan.job_id,
                critical_keys=critical,
            )
        if recheck is not None and scope is None:
            # SI4 A14 (CP-D1): the stored image findings, full scope on `vision_model`
            stored = {r.image_id: r for r in plan.image_reports_stored}
            await sync_issues(
                uow,
                listing,
                "vision_model",
                image_issue_report(
                    content, stored, plan.image_reports, await listing_findings(uow, content)
                ),
                run_id=None,
                cause="regenerate" if regeneration else "generate",
                version_id=version.id,
                job_id=plan.job_id,
                critical_keys=critical,
            )
        if market is not None:
            # SI9 B4 (D6): the check's items under `schema`, full scope
            await sync_issues(
                uow,
                listing,
                "schema",
                without_repeats(market, rules_issues),
                run_id=None,
                cause="regenerate" if regeneration else "generate",
                version_id=version.id,
                job_id=plan.job_id,
                critical_keys=critical,
            )
        move = await _ask(uow, listing, plan, move, generated, critical)
        await insert_records(uow, plan, version.id)
        moved = await uow.listings.move(
            listing,
            to=move.to,
            event=move.event,
            reason=move.reason,
            actor=JobActor(plan.job_id),
            current_version_id=version.id,
        )
        # v2-5 T23 (CD9): a drafted fix whose version is no longer current is superseded (an
        # in-flight fix, this job's own included, has no version yet and is left alone)
        await reconcile_fix(uow, moved)
        for issue_id, action in plan.closes:  # SI11 T15: the refusals the fix version answers
            if plan.close_resolution == "ai_correction":  # `resolved` (ck_listing_issues_resolved)
                await uow.listing_issues.close_open(issue_id, "ai_correction")
            else:
                await uow.listing_issues.close_auto_fixed(issue_id, action)
        # SI11 T7: ask the marketplace's dry run about the new version (it never fails the save)
        await request_preview(uow, moved, version.id, trigger=plan.preview_trigger)
        log.info(
            "generation.persisted",
            job_id=str(plan.job_id),
            listing_id=str(listing.id),
            version_id=str(version.id),
            status=move.to,
        )

    return persist
