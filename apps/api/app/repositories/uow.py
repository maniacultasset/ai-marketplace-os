"""`tenant_uow`: the tenant transaction services open (CODE-PLAN S12 T6; PLAN D6).

One `unit_of_work(tenant_id, user_id=...)` (S9) and the repositories a product write needs, all
on that one session, so the product row, its facts and its audit row commit or roll back
together. `user_id` is optional: API services pass `principal.user_id`; a worker job with no
user (`job_runs.created_by` NULL) opens it with the tenant alone and no `app.user_id` is set.
Services import this module, never `app.db`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.agent_runs import AgentRunRepository
from app.repositories.attribute_definitions import AttributeDefinitionRepository
from app.repositories.audit_log import AuditLogRepository
from app.repositories.batches import BatchRepository
from app.repositories.brand_chunks import BrandChunkRepository
from app.repositories.brand_documents import BrandDocumentRepository
from app.repositories.brand_profile import BrandPromptRepository
from app.repositories.budget import BudgetRepository
from app.repositories.category_requests import CategoryRequestRepository
from app.repositories.column_maps import ImportColumnMapRepository
from app.repositories.dictionary import DictionaryRevisionRepository
from app.repositories.error_map import ErrorMapRepository
from app.repositories.evaluation_defs import EvaluationDefsRepository
from app.repositories.facts import FactWriter
from app.repositories.fix_events import FixEventRepository
from app.repositories.human_tasks import HumanTaskRepository
from app.repositories.identity import AuditRepository
from app.repositories.image_candidates import ImageCandidateRepository
from app.repositories.images import ImageRepository
from app.repositories.inbox_groups import InboxGroupReads, inbox_group_reads
from app.repositories.jobs import JobRunRepository
from app.repositories.listing_health import (
    HealthCheckResultRepository,
    HealthIssueRepository,
    HealthScanRepository,
    ListingSnapshotRepository,
    OptimizationVersionRepository,
)
from app.repositories.listing_issues import ListingIssueRepository
from app.repositories.listings import ListingRepository, ListingVersionRepository
from app.repositories.market import (
    ComparableRepository,
    FeeTableRepository,
    ListingKeywordSetRepository,
)
from app.repositories.marketplace_accounts import MarketplaceAccountRepository
from app.repositories.members import MembersRepository
from app.repositories.oauth_states import OAuthStateRepository
from app.repositories.parties import BrandProfileRepository, BusinessPartyRepository
from app.repositories.photo_links import PhotoLinkRepository
from app.repositories.product_facts import ProductFactsRepository
from app.repositories.product_type_definitions import ProductTypeDefinitionRepository
from app.repositories.products import ProductRepository
from app.repositories.repairs import RepairRepository
from app.repositories.resolution import ResolutionRepository
from app.repositories.review_decisions import ReviewDecisionRepository
from app.repositories.rules import RuleRepository
from app.repositories.submissions import (
    ListingItemRepository,
    ListingSubmissionRepository,
    PublishFieldResultRepository,
)
from app.repositories.templates import CategoryTemplateRepository
from app.repositories.tenants import TenantProfileRepository
from app.repositories.transactions import unit_of_work
from app.repositories.validation_runs import ValidationRunRepository
from app.repositories.variants import ColourwayRepository

__all__ = ["TenantUnitOfWork", "repositories_on", "tenant_uow"]


@dataclass(frozen=True, slots=True)
class TenantUnitOfWork:
    session: AsyncSession
    products: ProductRepository
    attribute_definitions: AttributeDefinitionRepository
    audit: AuditRepository
    marketplace_accounts: MarketplaceAccountRepository
    oauth_states: OAuthStateRepository
    human_tasks: HumanTaskRepository
    # S14b T5 (C4): the seam and the rules API read these on the same session.
    rules: RuleRepository
    brand_chunks: BrandChunkRepository
    job_runs: JobRunRepository
    images: ImageRepository
    templates: CategoryTemplateRepository
    dictionary: DictionaryRevisionRepository
    # S20 T4: the adapter's error map (platform-global, SELECT only).
    error_map: ErrorMapRepository
    # S16: telemetry, brand documents and the brand profile.
    agent_runs: AgentRunRepository
    brand_documents: BrandDocumentRepository
    tenants: TenantProfileRepository
    # S18: generation reads and writes; S20 T18: the adapter input (`listings.preview_source`).
    product_facts: ProductFactsRepository
    brand_profile: BrandPromptRepository
    listings: ListingRepository
    listing_versions: ListingVersionRepository
    validation_runs: ValidationRunRepository
    review_decisions: ReviewDecisionRepository
    budget: BudgetRepository
    # S19: approve/reject batches and the listing history read.
    batches: BatchRepository
    audit_log: AuditLogRepository
    members: MembersRepository
    listing_issues: ListingIssueRepository
    # S21: the submission ledger, its field verdicts and the marketplace items.
    submissions: ListingSubmissionRepository
    field_results: PublishFieldResultRepository
    listing_items: ListingItemRepository
    # DW2: the stored Amazon Product Type Definitions (platform-global, SELECT only).
    ptd: ProductTypeDefinitionRepository
    # SI1: the fact writer, the address book, the brand profile row and the colourways.
    facts: FactWriter
    parties: BusinessPartyRepository
    brand_profiles: BrandProfileRepository
    colourways: ColourwayRepository
    # SI7: the proposed images
    image_candidates: ImageCandidateRepository
    # SI11: the adapter-side repairs
    listing_repairs: RepairRepository
    resolution: ResolutionRepository
    # SI14: the spreadsheet column maps
    column_maps: ImportColumnMapRepository
    # G1: the grouped Inbox reads
    inbox_groups: InboxGroupReads
    # G2: the photo links from spreadsheet imports
    photo_links: PhotoLinkRepository
    # V2 (0042): listing health; the definitions are platform-global (SELECT only)
    listing_snapshots: ListingSnapshotRepository
    health_scans: HealthScanRepository
    health_check_results: HealthCheckResultRepository
    health_issues: HealthIssueRepository
    optimization_versions: OptimizationVersionRepository
    fix_events: FixEventRepository
    evaluation_defs: EvaluationDefsRepository
    # V2 (0047, v2-6): the keyword sets
    keyword_sets: ListingKeywordSetRepository
    # V2 (0050, v2-6 W3CA-13): the stored competitor refreshes
    comparables: ComparableRepository
    # V2 (0048, v2-7 P4): the seller's words for a missing category
    category_requests: CategoryRequestRepository
    # V2 (0051, v2-6 PROFIT-07): a brand's own fee tables
    fee_tables: FeeTableRepository


def repositories_on(session: AsyncSession, tenant_id: UUID) -> TenantUnitOfWork:
    """The repositories on a session another helper opened for `tenant_id` (the
    `idempotent` transaction, S17b): its unit of work already names the tenant."""
    return TenantUnitOfWork(
        session=session,
        products=ProductRepository(session, tenant_id),
        attribute_definitions=AttributeDefinitionRepository(session),
        audit=AuditRepository(session),
        marketplace_accounts=MarketplaceAccountRepository(session, tenant_id),
        oauth_states=OAuthStateRepository(session, tenant_id),
        human_tasks=HumanTaskRepository(session, tenant_id),
        rules=RuleRepository(session, tenant_id),
        brand_chunks=BrandChunkRepository(session, tenant_id),
        job_runs=JobRunRepository(session, tenant_id),
        images=ImageRepository(session, tenant_id),
        templates=CategoryTemplateRepository(session),
        dictionary=DictionaryRevisionRepository(session),
        agent_runs=AgentRunRepository(session, tenant_id),
        brand_documents=BrandDocumentRepository(session, tenant_id),
        tenants=TenantProfileRepository(session, tenant_id),
        error_map=ErrorMapRepository(session),
        product_facts=ProductFactsRepository(session, tenant_id),
        brand_profile=BrandPromptRepository(session, tenant_id),
        listings=ListingRepository(session, tenant_id),
        listing_versions=ListingVersionRepository(session, tenant_id),
        validation_runs=ValidationRunRepository(session, tenant_id),
        review_decisions=ReviewDecisionRepository(session, tenant_id),
        budget=BudgetRepository(session, tenant_id),
        batches=BatchRepository(session, tenant_id),
        audit_log=AuditLogRepository(session, tenant_id),
        members=MembersRepository(session, tenant_id),
        listing_issues=ListingIssueRepository(session, tenant_id),
        submissions=ListingSubmissionRepository(session, tenant_id),
        field_results=PublishFieldResultRepository(session, tenant_id),
        listing_items=ListingItemRepository(session, tenant_id),
        ptd=ProductTypeDefinitionRepository(session),
        facts=FactWriter(session, tenant_id),
        parties=BusinessPartyRepository(session, tenant_id),
        brand_profiles=BrandProfileRepository(session, tenant_id),
        colourways=ColourwayRepository(session, tenant_id),
        image_candidates=ImageCandidateRepository(session, tenant_id),
        listing_repairs=RepairRepository(session, tenant_id),
        resolution=ResolutionRepository(session, tenant_id),
        column_maps=ImportColumnMapRepository(session, tenant_id),
        inbox_groups=inbox_group_reads(session, tenant_id),
        photo_links=PhotoLinkRepository(session, tenant_id),
        listing_snapshots=ListingSnapshotRepository(session, tenant_id),
        health_scans=HealthScanRepository(session, tenant_id),
        health_check_results=HealthCheckResultRepository(session, tenant_id),
        health_issues=HealthIssueRepository(session, tenant_id),
        optimization_versions=OptimizationVersionRepository(session, tenant_id),
        fix_events=FixEventRepository(session, tenant_id),
        evaluation_defs=EvaluationDefsRepository(session),
        keyword_sets=ListingKeywordSetRepository(session, tenant_id),
        comparables=ComparableRepository(session, tenant_id),
        category_requests=CategoryRequestRepository(session, tenant_id),
        fee_tables=FeeTableRepository(session, tenant_id),
    )


@asynccontextmanager
async def tenant_uow(
    tenant_id: UUID, *, user_id: UUID | None = None
) -> AsyncIterator[TenantUnitOfWork]:
    async with unit_of_work(tenant_id, user_id=user_id) as session:
        yield repositories_on(session, tenant_id)
