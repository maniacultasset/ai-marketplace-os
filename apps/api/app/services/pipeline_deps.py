"""`BackendPipelineDeps`: the backend side of the five AI-seam ports (CANON.md:119; S14b T7-T8).

The generation worker builds one per job with `build_pipeline_deps` and hands it to
`run_listing_pipeline`. It holds only what the ports need, as wire models and private slots:

- public, non-secret ids: `tenant_id`, `job_id`, `marketplace`;
- the loaded RuleSet and template, the product facts and the stored image reports (D6);
- the embedder, and `_ModelConfig`: a snapshot of the model settings with the model keys (D5).
  No `Settings` object, no marketplace account, no ORM instance is kept, so AI code that walks
  the object graph reaches no other secret (invariant 6; PLAN AC 3).

Ports:
- `retrieve_brand_chunks`: validates every input before any SQL (a foreign tenant is an internal
  error, `SeamPortError`), embeds the query through `embed_query` (S16 CP12: one `agent_runs` row
  per query embed, with the job's attempt and the request id), then
  `BrandChunkRepository.search` in one short unit of work.
- `validate_rules`: the Rules Engine on the preloaded RuleSet. A RuleSet holding a foreign rule, a
  listing of another scope or any engine exception gives an `INTERNAL_ERROR` report: never a
  pass (invariant 2; S14a hand-off). S18 (D8): calls 1..3 run the engine on the precomputed
  `for_rules` product mapping (CP13: never the full facts) and are recorded (`rules_calls`); a
  4th call gets an `INTERNAL_ERROR` report without evaluating (the cap lives in the graph,
  this is the backstop).
- `validate_images`: the stored reports of the listing's images, no I/O, no model.
- `get_model_credentials`: `generation` → the `LLM_PROVIDER` key and `LLM_MODEL_DEFAULT`;
  `vision` → the `LLM_PROVIDER_VISION` key (OpenAI only: DeepSeek has no vision model) and
  `LLM_MODEL_VISION` (B2, ai-deps C18); `embedding` → always the OpenAI key (ENV.md:86,
  BA:1538). That is `LLM_GATEWAY=direct`, with `api_base=None`. Under `openrouter` (ADR-0024)
  every purpose gets OPENROUTER_API_KEY and `api_base=OPENROUTER_BASE_URL`, and vision and
  embedding name their OpenAI model as `openai/<model>`; the provider and the generation model
  stay as set. Never a marketplace credential.
- `emit_node_event`: `started` writes `job_runs.node` on the running job (never
  `listings.status`) and opens span `pipeline.<node>` (attributes `job_id`, `tenant_id`, `node`
  only); `ok`/`failed` ends it with that status. `close_spans()` ends any left open. `detail` is
  only logged, redacted and cut to 2 KiB, never a span attribute. The started stages also tell
  the worker whether the run reached a model (`model_stage_reached`): a run that only loaded its
  context and retrieved brand chunks made no generation call, so a failure there gives the
  budget reservation back (the query embeds meter themselves).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, cast, get_args
from uuid import UUID

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorSource, Marketplace, PipelineStage, RetryClass, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.images import ImageReport
from mkos_schemas.jobs import BrandChunkDTO, BrandChunkType, ModelCredentials
from mkos_schemas.listing import CanonicalListing
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode
from pydantic import SecretStr

from app.core.config import (
    OPENROUTER_BASE_URL,
    LlmGateway,
    Settings,
    classify_on_vision,
    effective_gateway,
    gateway_openai_model,
)
from app.core.logging import get_logger
from app.core.redaction import redact
from app.core.request_context import current_request_id, new_request_id
from app.core.resolved_facts import ProductFacts
from app.core.run_tags import RunTags
from app.repositories.uow import tenant_uow
from app.services.ai_credit import EmbedRefusal
from app.services.auto_fix.apply import auto_fix
from app.services.auto_fix.fixers import FixContext
from app.services.embeddings import (
    Embedder,
    EmbedderUnavailable,
    EmbeddingFailed,
    embed_query,
    get_embedder,
)
from app.services.rejected_values import with_rejections
from app.services.rules_engine import evaluate, without_recommendations
from app.services.rules_loader import LoadedRules
from app.services.seller_facts import seller_overlay

log = get_logger(__name__)

QUERY_MAX_CHARS: Final = 2000
K_MIN: Final = 1
K_MAX: Final = 50
DETAIL_MAX_BYTES: Final = 2048
LOCAL_PLACEHOLDER_KEY: Final = "local_only_model_key_unset"
CHUNK_TYPES: Final[frozenset[str]] = frozenset(get_args(BrandChunkType))
PURPOSES: Final = ("generation", "vision", "embedding")
NODE_STATUSES: Final = frozenset({"started", "ok", "failed"})
Purpose = Literal["generation", "vision", "embedding"]
MAX_RULES_CALLS: Final = 3
# The stages before any generation call: their only model spend is the query embed, which writes
# its own `agent_runs` row.
PRE_MODEL_STAGES: Final = frozenset({PipelineStage.LOAD_CONTEXT, PipelineStage.RETRIEVE_BRAND})
TRACER_NAME: Final = "app"
_tracer: trace.Tracer = trace.get_tracer(TRACER_NAME)


def use_tracer(tracer: trace.Tracer) -> None:
    """Install the tracer the node spans use (the worker's provider; an in-memory one in tests)."""
    global _tracer
    _tracer = tracer


@dataclass(frozen=True, slots=True)
class RulesCall:
    """One recorded `validate_rules` port call (D7: one `rules_engine` run each)."""

    attempt: int
    report: ErrorReport
    duration_ms: int


class SeamPortError(Exception):
    """A port call the backend refuses. The message holds the code and the field name only.
    `retryable` is true only for a failure that may pass on a new try (an embeddings 429, 5xx or
    timeout); a missing key, a missing embedder or a refused call is not, whatever its code."""

    def __init__(self, code: ErrorCode, field: str, *, retryable: bool = False) -> None:
        super().__init__(f"{code.value} at {field}")
        self.code = code
        self.field = field
        self.retryable = retryable


def _secret(value: str | None) -> SecretStr | None:
    if value is None or not value.strip():
        return None
    return SecretStr(value)


def _provider_key(settings: Settings, provider: Literal["openai", "deepseek"]) -> SecretStr | None:
    return _secret(settings.openai_api_key if provider == "openai" else settings.deepseek_api_key)


@dataclass(frozen=True)
class _Route:
    """One model purpose's provider, key, model and base, under its own gateway (SI14 D13)."""

    provider: Literal["openai", "deepseek"]
    model: str
    api_base: str | None
    key: SecretStr | None = field(repr=False)


def _route(settings: Settings, kind: Purpose, gateway: LlmGateway) -> _Route:
    """The route of one purpose kind under `gateway`. OpenRouter: the one gateway key and the
    pinned base, vision and embedding as `openai/<model>`, generation as written. Direct: each
    provider's own key and API."""
    if kind == "embedding":
        provider: Literal["openai", "deepseek"] = "openai"
        model, direct_key = settings.embedding_model, settings.openai_api_key
    elif kind == "vision":
        provider, model = settings.llm_provider_vision, settings.llm_model_vision
        direct_key = settings.openai_api_key  # the one vision provider (`openai`)
    else:
        provider, model = settings.llm_provider, settings.llm_model_default
        direct_key = _raw_provider_key(settings, settings.llm_provider)
    if gateway == "openrouter":
        routed = model if kind == "generation" else gateway_openai_model(model)
        return _Route(provider, routed, OPENROUTER_BASE_URL, _secret(settings.openrouter_api_key))
    return _Route(provider, model, None, _secret(direct_key))


def _raw_provider_key(settings: Settings, provider: Literal["openai", "deepseek"]) -> str | None:
    return settings.openai_api_key if provider == "openai" else settings.deepseek_api_key


@dataclass(frozen=True)
class _ModelConfig:
    """The model settings the credential port needs, copied once (no `Settings` is kept): one
    route per purpose, each under its effective gateway (`LLM_GATEWAY_<PURPOSE>`, else
    `LLM_GATEWAY`)."""

    app_env: str
    timeout_seconds: float
    generation: _Route
    vision: _Route
    embedding: _Route

    @classmethod
    def from_settings(cls, settings: Settings) -> _ModelConfig:
        return cls(
            app_env=settings.app_env,
            timeout_seconds=float(settings.llm_timeout_seconds),
            generation=_route(settings, "generation", effective_gateway(settings, "generation")),
            vision=_route(settings, "vision", effective_gateway(settings, "vision")),
            embedding=_route(settings, "embedding", effective_gateway(settings, "embedding")),
        )


def _credentials(models: _ModelConfig, route: _Route, purpose: str) -> ModelCredentials:
    key = route.key
    if key is None:
        if models.app_env != "local":
            raise SeamPortError(ErrorCode.MODEL_UNAVAILABLE, purpose)
        key = SecretStr(LOCAL_PLACEHOLDER_KEY)
    return ModelCredentials(
        provider=route.provider,
        api_key=key,
        api_base=route.api_base,
        model=route.model,
        timeout_seconds=models.timeout_seconds,
    )


def credentials_for(models: _ModelConfig, purpose: Purpose) -> ModelCredentials:
    """The credentials of one model purpose (D5); a missing key outside `local` is
    `MODEL_UNAVAILABLE`, and locally a placeholder stands in (the stub pipeline)."""
    if purpose not in PURPOSES:
        raise SeamPortError(ErrorCode.VALIDATION_FAILED, "purpose")
    route = {"generation": models.generation, "vision": models.vision}.get(
        purpose, models.embedding
    )
    return _credentials(models, route, purpose)


def classify_credentials(settings: Settings) -> ModelCredentials:
    """SI14: the classifier sees photos, so it takes the vision route (provider, model, key)
    under `LLM_GATEWAY_CLASSIFY`, else `LLM_GATEWAY`. With `CATEGORY_SUGGEST_MODEL=text` it takes
    the generation route instead (the worker then sends no photos)."""
    models = _ModelConfig.from_settings(settings)
    kind: Purpose = "vision" if classify_on_vision(settings) else "generation"
    route = _route(settings, kind, effective_gateway(settings, "classify"))
    return _credentials(models, route, kind)


def health_credentials(settings: Settings) -> ModelCredentials:
    """v2-3 T18 (D18): a listing-health judge call is text only, so it takes the generation route
    (provider, model, key, base and timeout). The fix job uses these as they are."""
    return credentials_for(_ModelConfig.from_settings(settings), "generation")


def health_scan_credentials(settings: Settings) -> ModelCredentials:
    """The scan job's credentials: the generation route of `health_credentials` with the scan's own
    budget, `HEALTH_SCAN_TIMEOUT_SECONDS`. The engine gives every judge of a scan that budget as
    one deadline from the start of the judge phase, so 12 judges at 6 at a time need more than two
    30 s calls (Settings.health_scan_timeout_seconds)."""
    return health_credentials(settings).model_copy(
        update={"timeout_seconds": float(settings.health_scan_timeout_seconds)}
    )


def column_map_credentials(settings: Settings) -> ModelCredentials:
    """SI14: the column mapper is one text call, so it takes the generation route under
    `LLM_GATEWAY_COLUMNS`, else `LLM_GATEWAY`."""
    models = _ModelConfig.from_settings(settings)
    route = _route(settings, "generation", effective_gateway(settings, "columns"))
    return _credentials(models, route, "generation")


def diagnosis_credentials(settings: Settings) -> ModelCredentials:
    """SI13: the error-diagnosis call is one text completion, so it uses the generation model and
    key (no new env var)."""
    return credentials_for(_ModelConfig.from_settings(settings), "generation")


def photo_facts_read_credentials(settings: Settings) -> ModelCredentials:
    """V1.1: the photo read on upload is the generation's photo call on its own, so it takes the
    same vision route (provider, model, key, base and timeout)."""
    return credentials_for(_ModelConfig.from_settings(settings), "vision")


def size_chart_read_credentials(settings: Settings) -> ModelCredentials:
    """SI12: the size-chart read is one vision call with the vision key, base and timeout. Its model
    is `LLM_MODEL_VISION_SIZE_CHART` when set (sent as `openai/<model>` under OpenRouter, as the
    vision model is), else `LLM_MODEL_VISION`, so photo facts keep their model either way."""
    models = _ModelConfig.from_settings(settings)
    override = settings.llm_model_vision_size_chart
    if override is not None:
        routed = effective_gateway(settings, "vision") == "openrouter"
        model = gateway_openai_model(override) if routed else override
        models = replace(models, vision=replace(models.vision, model=model))
    return credentials_for(models, "vision")


def image_edit_credentials(settings: Settings) -> ModelCredentials:
    """SI7: the credentials of the image-edit seam call. The edit goes only through OpenRouter
    (`LLM_MODEL_IMAGE_EDIT` is a `vendor/model` id), with the gateway key and base. Locally under
    `direct` (the stub pipeline) a placeholder key stands in; anywhere else there is no edit
    model (`MODEL_UNAVAILABLE`). The `provider` and `purpose` Literals stay unchanged (C:67-68)."""
    key: SecretStr | None
    if settings.llm_gateway == "openrouter":
        key, api_base = _secret(settings.openrouter_api_key), OPENROUTER_BASE_URL
    elif settings.app_env == "local":
        key, api_base = None, None
    else:
        raise SeamPortError(ErrorCode.MODEL_UNAVAILABLE, "image_edit")
    if key is None:
        if settings.app_env != "local":
            raise SeamPortError(ErrorCode.MODEL_UNAVAILABLE, "image_edit")
        key = SecretStr(LOCAL_PLACEHOLDER_KEY)
    return ModelCredentials(
        provider="openai",
        api_key=key,
        api_base=api_base,
        model=settings.llm_model_image_edit,
        timeout_seconds=float(settings.image_edit_timeout_seconds),
    )


def _internal_report(listing: CanonicalListing) -> ErrorReport:
    """`INTERNAL_ERROR` on the whole listing, `source=system` (C2): the run fails, never passes."""
    meta = ERROR_CODE_META[ErrorCode.INTERNAL_ERROR]
    retryable = meta.retry_class in (RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT)
    return ErrorReport(
        status="failed",
        error_code=ErrorCode.INTERNAL_ERROR,
        retryable=retryable,
        errors=[
            ErrorItem(
                field="listing",
                error_code=ErrorCode.INTERNAL_ERROR,
                severity=Severity.ERROR,
                message="The rules check could not run.",
                source=ErrorSource.SYSTEM,
                retryable=retryable,
                retry_class=meta.retry_class,
            )
        ],
        listing_id=listing.listing_id,
    )


class BackendPipelineDeps:
    """Implements `mkos_schemas.pipeline.PipelineDeps` (see the module docstring)."""

    __slots__ = (
        "_attempt",
        "_critical_keys",
        "_embed_refusal",
        "_embedder",
        "_facts",
        "_has_chunks",
        "_image_reports",
        "_job_id",
        "_marketplace",
        "_models",
        "_product",
        "_query_vectors",
        "_rejections",
        "_retrieval_lock",
        "_rules",
        "_rules_calls",
        "_run_tags",
        "_spans",
        "_stages",
        "_tenant_id",
        "_user_id",
        "_validate_calls",
    )

    def __init__(
        self,
        *,
        tenant_id: UUID,
        job_id: UUID,
        user_id: UUID | None,
        marketplace: Marketplace,
        rules: LoadedRules,
        product: Mapping[str, object] | None,
        image_reports: Mapping[UUID, ImageReport],
        embedder: Embedder | None,
        models: _ModelConfig,
        critical_keys: frozenset[str],
        rejections: Mapping[str, str],
        attempt: int = 1,
        facts: ProductFacts | None = None,
        run_tags: RunTags | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        # 0046: the job's cost tags, on the retrieval's embedding row
        self._run_tags = run_tags
        self._facts = facts
        self._critical_keys = frozenset(critical_keys)
        self._job_id = job_id
        self._user_id = user_id
        self._marketplace = marketplace
        self._rules = rules
        self._product = product
        self._rejections: Mapping[str, str] = dict(rejections)
        self._image_reports = dict(image_reports)
        self._embedder = embedder
        self._models = models
        self._attempt = attempt
        self._validate_calls = 0
        self._rules_calls: list[RulesCall] = []
        self._spans: dict[str, Span] = {}
        self._stages: set[PipelineStage] = set()
        # SI10 T9: one query embed per distinct query per run (or none for a brand with no
        # chunks); a failure is remembered and re-raised to every caller.
        self._retrieval_lock = asyncio.Lock()
        self._has_chunks: bool | None = None
        self._query_vectors: dict[str, list[float] | SeamPortError] = {}
        self._embed_refusal: EmbedRefusal | None = None

    def __repr__(self) -> str:
        return f"BackendPipelineDeps(tenant_id={self._tenant_id}, job_id={self._job_id})"

    @property
    def tenant_id(self) -> UUID:
        return self._tenant_id

    @property
    def embed_refusal(self) -> EmbedRefusal | None:
        """SI10: `credit` after a query-embed 402, `key_suspect` after a wire 401/403, else None."""
        return self._embed_refusal

    @property
    def job_id(self) -> UUID:
        return self._job_id

    @property
    def marketplace(self) -> Marketplace:
        return self._marketplace

    @property
    def rules_calls(self) -> tuple[RulesCall, ...]:
        """The engine runs of calls 1..3, in order (read-only)."""
        return tuple(self._rules_calls)

    @property
    def model_stage_reached(self) -> bool:
        """True once a stage past `PRE_MODEL_STAGES` has started. Also True when no stage was
        reported at all: nothing is known then, so a model call is assumed."""
        return not self._stages or not self._stages <= PRE_MODEL_STAGES

    @property
    def stored_image_reports(self) -> tuple[ImageReport, ...]:
        """The product's stored image reports this job preloaded (SI4 A14), read-only."""
        return tuple(self._image_reports.values())

    @property
    def validate_calls(self) -> int:
        """Every `validate_rules` call, the refused ones past the cap included."""
        return self._validate_calls

    # ---- retrieve_brand_chunks (D4) ----

    def _check_search(
        self, tenant_id: UUID, query: object, k: object, types: Sequence[str] | None
    ) -> None:
        if tenant_id != self._tenant_id:
            raise SeamPortError(ErrorCode.INTERNAL_ERROR, "tenant_id")
        if not isinstance(query, str) or not query.strip() or len(query) > QUERY_MAX_CHARS:
            raise SeamPortError(ErrorCode.VALIDATION_FAILED, "query")
        if isinstance(k, bool) or not isinstance(k, int) or not K_MIN <= k <= K_MAX:
            raise SeamPortError(ErrorCode.VALIDATION_FAILED, "k")
        if types is not None and (
            isinstance(types, str)
            or len(types) == 0
            or any(not isinstance(t, str) or t not in CHUNK_TYPES for t in types)
        ):
            raise SeamPortError(ErrorCode.VALIDATION_FAILED, "types")

    async def retrieve_brand_chunks(
        self,
        tenant_id: UUID,
        query: str,
        k: int = 8,
        types: Sequence[str] | None = None,
    ) -> Sequence[BrandChunkDTO]:
        self._check_search(tenant_id, query, k, types)
        async with self._retrieval_lock:
            if self._has_chunks is None:
                async with tenant_uow(self._tenant_id, user_id=self._user_id) as uow:
                    self._has_chunks = await uow.brand_chunks.has_active()
            if not self._has_chunks:  # nothing to find: no embed, no row (CP-D12)
                return []
            vector = await self._query_vector(query)
        wanted = None if types is None else cast(list[BrandChunkType], list(types))
        async with tenant_uow(self._tenant_id, user_id=self._user_id) as uow:
            return await uow.brand_chunks.search(vector, k, wanted)

    async def _query_vector(self, query: str) -> list[float]:
        """The query's vector, embedded once per run; the caller holds `_retrieval_lock`."""
        cached = self._query_vectors.get(query)
        if cached is None:
            embedder = self._embedder
            if embedder is None:
                raise SeamPortError(ErrorCode.MODEL_UNAVAILABLE, "embedding")
            try:
                cached = await embed_query(
                    embedder,
                    query,
                    tenant_id=self._tenant_id,
                    job_id=self._job_id,
                    attempt=self._attempt,
                    request_id=current_request_id() or new_request_id(),
                    tags=self._run_tags,
                )
            except EmbeddingFailed as exc:
                if exc.code is ErrorCode.AI_CREDIT_EXHAUSTED:
                    self._embed_refusal = "credit"
                elif exc.key_suspect and self._embed_refusal is None:
                    self._embed_refusal = "key_suspect"
                cached = SeamPortError(exc.code, "embedding", retryable=exc.retryable)
            self._query_vectors[query] = cached
        if isinstance(cached, SeamPortError):  # a fresh exception for each caller
            raise SeamPortError(cached.code, cached.field, retryable=cached.retryable)
        return cached

    # ---- validate_rules (D7) ----

    async def validate_rules(self, listing: CanonicalListing) -> ErrorReport:
        self._validate_calls += 1
        if self._validate_calls > MAX_RULES_CALLS:
            log.warning("seam.validate_rules_cap", job_id=str(self._job_id))
            return _internal_report(listing)
        started = time.monotonic()
        # the synchronous engine off the event loop (KNOWN-ISSUES §E, S14b): the worker's
        # heartbeats and other jobs keep running while a large ruleset is evaluated
        report = await asyncio.to_thread(self._evaluate, listing)
        self._rules_calls.append(
            RulesCall(
                attempt=self._validate_calls,
                report=report,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        )
        return report

    def _evaluate(self, listing: CanonicalListing) -> ErrorReport:
        ruleset = self._rules.ruleset
        try:
            if any(r.tenant_id not in (None, self._tenant_id) for r in ruleset.rules):
                raise ValueError("the RuleSet holds another tenant's rule")
            if (
                listing.marketplace is not ruleset.marketplace
                or listing.category != ruleset.category
            ):
                raise ValueError("the listing is outside the RuleSet's scope")
            if self._facts is not None:
                # SI2 T16 (D5): the engine judges the seller's factual values, so a correction
                # round never chases an AI fact the seller already gave (invariant 9)
                listing = seller_overlay(listing, self._facts, self._rules.template)
            template, product = self._rules.template, self._product

            rejections = self._rejections

            def engine(candidate: CanonicalListing) -> ErrorReport:
                report = evaluate(candidate, ruleset, template=template, product=product)
                # feedback item 10: a missing recommended attribute is the seller's to add, never
                # the model's to fill, so the pipeline never sees one
                report = without_recommendations(report)
                # SI9 B5 (CP-D13, CP-D26): only the ERROR flags reach the correction loop, so a
                # warning can never loop it into corrections_exhausted
                return with_rejections(report, candidate, rejections, errors_only=True)

            # SI4 A8 (§2 fact 1): the fix pass runs on a copy and the fixed copy's verdict is
            # reported, so the pipeline spends no correction attempt on a fixable item; the
            # worker runs the same pass on the final listing (AC7), after the same overlay
            fixes = FixContext(
                ruleset=ruleset, template=template, critical_keys=self._critical_keys
            )
            return auto_fix(listing, engine, fixes).report
        except Exception as exc:  # fail closed: an internal error is a failed report, never a pass
            log.error(
                "seam.validate_rules_failed", error=type(exc).__name__, job_id=str(self._job_id)
            )
            return _internal_report(listing)

    # ---- validate_images (D6) ----

    async def validate_images(self, listing: CanonicalListing) -> list[ImageReport]:
        if listing.marketplace is not self._marketplace:
            return []
        reports = self._image_reports
        return [reports[i.image_id] for i in listing.images if i.image_id in reports]

    # ---- get_model_credentials (D5) ----

    async def get_model_credentials(self, purpose: Purpose) -> ModelCredentials:
        return credentials_for(self._models, purpose)

    # ---- emit_node_event ----

    async def emit_node_event(
        self,
        node: PipelineStage,
        status: Literal["started", "ok", "failed"],
        detail: dict[str, Any] | None = None,
    ) -> None:
        try:
            stage = PipelineStage(node)
        except ValueError:
            raise ValueError("node must be a PipelineStage") from None
        if status not in NODE_STATUSES:
            raise ValueError("status must be started, ok or failed")
        if status == "started":
            self._stages.add(stage)
        shown = None
        if detail is not None:
            text = json.dumps(redact(detail), default=str, ensure_ascii=False, sort_keys=True)
            shown = text.encode("utf-8")[:DETAIL_MAX_BYTES].decode("utf-8", "ignore")
        log.info(
            "seam.node_event",
            job_id=str(self._job_id),
            node=stage.value,
            status=status,
            detail=shown,
        )
        self._span_event(stage.value, status)
        if status != "started":
            return
        async with tenant_uow(self._tenant_id, user_id=self._user_id) as uow:
            moved = await uow.job_runs.set_node(self._job_id, stage.value, attempt=self._attempt)
        if not moved:
            log.warning("seam.node_event_dropped", job_id=str(self._job_id), node=stage.value)

    def _span_event(self, node: str, status: str) -> None:
        if status == "started":
            old = self._spans.pop(node, None)
            if old is not None:
                old.end()
            self._spans[node] = _tracer.start_span(
                f"pipeline.{node}",
                attributes={
                    "job_id": str(self._job_id),
                    "tenant_id": str(self._tenant_id),
                    "node": node,
                },
            )
            return
        span = self._spans.pop(node, None)
        if span is None:
            return
        span.set_status(Status(StatusCode.OK if status == "ok" else StatusCode.ERROR))
        span.end()

    def close_spans(self) -> None:
        """End every span a node left open (a pipeline that raised mid-node)."""
        for span in self._spans.values():
            span.set_status(Status(StatusCode.ERROR))
            span.end()
        self._spans.clear()


async def build_pipeline_deps(
    *,
    settings: Settings,
    tenant_id: UUID,
    job_id: UUID,
    user_id: UUID | None,
    product_id: UUID,
    marketplace: Marketplace,
    rules: LoadedRules,
    critical_keys: frozenset[str],
    rejections: Mapping[str, str],
    product: Mapping[str, object] | None = None,
    facts: ProductFacts | None = None,
    run_tags: RunTags | None = None,
) -> BackendPipelineDeps:
    """One short unit of work preloads the product's stored image reports (D6)."""
    market = Marketplace(marketplace)
    async with tenant_uow(tenant_id, user_id=user_id) as uow:
        reports = await uow.images.reports_for_product(product_id, market.value)
        job = await uow.job_runs.get_by_id(job_id)
    attempt = job.attempt if job is not None and 1 <= job.attempt <= 3 else 1
    try:
        embedder: Embedder | None = get_embedder(settings)
    except EmbedderUnavailable:
        embedder = None
    return BackendPipelineDeps(
        tenant_id=tenant_id,
        job_id=job_id,
        user_id=user_id,
        marketplace=market,
        rules=rules,
        product=product,
        image_reports=reports,
        embedder=embedder,
        models=_ModelConfig.from_settings(settings),
        critical_keys=critical_keys,
        attempt=attempt,
        rejections=rejections,
        facts=facts,
        run_tags=run_tags,
    )
