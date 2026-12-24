"""V2 listing health contract (3.0.0, v2-0 M1-01; provisional until the AI pair signs off).

The backend sends one listing (a Kuinn draft or a marketplace snapshot) with the check registry
and its own deterministic findings; the pipeline's `evaluate_listing` answers one `HealthReport`.
Every model refuses unknown keys: a field the other side does not know is a contract change, never
a silent drop. Images are out of scope until V3, so no model here carries one.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from .agent import AgentRunRecord
from .base import (
    SCHEMA_VERSION,
    AttrKey,
    NonBlankStr,
    RequestId,
    Slug,
    WireModel,
    walk_seam_dicts_and_text,
)
from .codes import ErrorCode
from .enums import Marketplace
from .listing import CanonicalListing
from .marketplace_config import ClusterKind, KeywordTerm
from .paths import is_valid_field_path

# ---- vocabularies (TL:117-169, V2:97, V2:158-162, V2:280) ----

HealthSource = Literal["kuinn_draft", "live_snapshot", "imported"]
SourceType = Literal[
    "marketplace_observed", "kuinn_draft", "seller_entered", "kuinn_inferred", "unavailable"
]
CheckResultKind = Literal["score", "not_applicable", "no_data"]
CheckStatus = Literal["pass", "warn", "fail"]
HealthBand = Literal["healthy", "needs_work", "at_risk", "critical"]
# `overall` only (owner, 10 Dec): a band or `insufficient_data` ("not enough data"), so an empty or
# thin scan stops reading Healthy. Content Quality's own band stays a `HealthBand`.
OverallBand = Literal["healthy", "needs_work", "at_risk", "critical", "insufficient_data"]
INSUFFICIENT_DATA: Final = "insufficient_data"
HealthConfidence = Literal["high", "medium", "low"]
HealthSeverity = Literal["critical", "high", "medium", "low"]
IssueLabel = Literal[
    "confirmed_violation", "suspected_policy", "content_quality", "technical", "unknown"
]
RootCause = Literal[
    "keyword_mapping_incomplete",
    "facts_incomplete",
    "wrong_fact",
    "required_attribute_missing",
    "wrong_product_type",
]
EvidenceSource = Literal["code", "judge", "code_judge"]
# No `I`: image checks are V3 (TL:47-48).
Dimension = Literal["T", "S", "A", "K", "C"]
CheckId = Annotated[str, StringConstraints(pattern=r"^[TSAKC][0-9]{2}$")]
# v1.1 (founder review 5 Dec, DOC:146-154): Content Quality is T S A K only; C is its own section.
CONTENT_DIMENSIONS: Final[frozenset[str]] = frozenset({"T", "S", "A", "K"})
COMPLIANCE_DIMENSION: Final = "C"
# `unknown` (owner, 10 Dec): no C check could be scored (TL "missing data is unknown, never zero"),
# so a scan with no compliance data stops reading Clear.
ComplianceState = Literal["clear", "issues", "blocked", "unknown"]
# Why a check did not count (DOC:160): no data, data older than 24 h, the marketplace cannot give
# it (a capability is missing, 2.11), or not applicable to this category.
CoverageReason = Literal["no_data", "stale", "not_supported", "not_applicable"]
HEALTHY_MIN: Final = 80
NEEDS_WORK_MIN: Final = 60
# Worst last. `overall` is the worse of the content band and the compliance state read as a band.
BAND_ORDER: Final[tuple[HealthBand, ...]] = ("healthy", "needs_work", "at_risk", "critical")
STATE_BAND: Final[dict[str, HealthBand]] = {
    "clear": "healthy",
    "issues": "needs_work",
    "blocked": "critical",
}

MAX_EVIDENCE_TEXT: Final = 500
MAX_EVIDENCE_ITEMS: Final = 20
MAX_KEY_LENGTH: Final = 120
PASS_MIN: Final = 80
WARN_MIN: Final = 50
# A model never labels its own text as observed (TL:119 "kuinn_inferred (judge)").
JUDGE_SOURCE_TYPES: Final[frozenset[str]] = frozenset({"kuinn_inferred", "unavailable"})

_KEY_PATTERN: Final = r"^[a-z0-9_.:-]+$"
FindingKey = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_KEY_LENGTH, pattern=_KEY_PATTERN)
]
IssueKey = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_KEY_LENGTH, pattern=_KEY_PATTERN)
]


def _field_path(value: str) -> str:
    if not is_valid_field_path(value):
        raise ValueError(f"{value!r} is not a listing field path")
    return value


FieldPath = Annotated[str, AfterValidator(_field_path)]
Score = Annotated[int, Field(ge=0, le=100, strict=True)]


def status_for_score(score: int) -> CheckStatus:
    """The status a 0..100 score implies: pass >= 80, warn 50-79, fail < 50 (TL:145)."""
    if score >= PASS_MIN:
        return "pass"
    if score >= WARN_MIN:
        return "warn"
    return "fail"


def band_for_score(score: Decimal | None) -> HealthBand:
    """The Content Quality band a score implies (DOC:154); no score at all reads as at risk."""
    if score is None or score < NEEDS_WORK_MIN:
        return "at_risk"
    return "healthy" if score >= HEALTHY_MIN else "needs_work"


def overall_band(content_band: HealthBand, state: ComplianceState) -> HealthBand:
    """The worse of the content band and the compliance state (DOC:154). An `unknown` state
    leaves the content band as it is: the engine decides when the report reads
    `insufficient_data` instead (`HealthReport._band_rules`)."""
    if state == "unknown":
        return content_band
    return max(content_band, STATE_BAND[state], key=BAND_ORDER.index)


def check_score_rule(result: str, score: int | None, status: str | None) -> None:
    """`score` needs a score and its status; `not_applicable` and `no_data` carry neither."""
    if result == "score":
        if score is None or status is None:
            raise ValueError("a score result needs a score and a status")
        if status != status_for_score(score):
            raise ValueError(f"status {status!r} does not match score {score}")
    elif score is not None or status is not None:
        raise ValueError(f"a {result} result carries no score or status")


class _HealthModel(WireModel):
    """The health contract's base: a cross-team seam payload (so it may carry `tenant_id`, unlike
    an inbound HTTP body) that refuses unknown keys instead of dropping them."""

    model_config = ConfigDict(extra="forbid")


class EvidenceItem(_HealthModel):
    text: Annotated[NonBlankStr, Field(max_length=MAX_EVIDENCE_TEXT)]
    source_type: SourceType
    fetched_at: AwareDatetime | None = None
    field_path: FieldPath | None = None
    # The dedupe key with `field_path` (TL:163): a check that sees a finding another check owns
    # shows it with `penalised` false.
    finding_key: FindingKey | None = None
    penalised: bool = True

    @model_validator(mode="after")
    def _observed_needs_fetched_at(self) -> EvidenceItem:
        if self.source_type == "marketplace_observed" and self.fetched_at is None:
            raise ValueError("marketplace_observed evidence needs fetched_at")
        return self


class CheckResult(_HealthModel):
    id: CheckId
    result: CheckResultKind
    score: Score | None = None
    status: CheckStatus | None = None
    evidence: Annotated[list[EvidenceItem], Field(max_length=MAX_EVIDENCE_ITEMS)] = Field(
        default_factory=list
    )
    source: EvidenceSource

    @model_validator(mode="after")
    def _rules(self) -> CheckResult:
        check_score_rule(self.result, self.score, self.status)
        if self.source == "judge":
            for item in self.evidence:
                if item.source_type not in JUDGE_SOURCE_TYPES:
                    raise ValueError("judge evidence must be kuinn_inferred or unavailable")
        return self


def _refuse_duplicates(what: str, values: list[str]) -> None:
    """Refuse a repeated key: each one maps to a UNIQUE row or a single registry entry."""
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate {what} {value!r}")
        seen.add(value)


# ---- T2: the engine's input, the registry rows, the report and the fix request ----

MAX_HEALTH_LISTING_BYTES: Final = 1024 * 1024
MAX_HEALTH_ATTRIBUTES: Final = 128
MAX_DIMENSIONS: Final = 6
MAX_CHECKS: Final = 60
MAX_ISSUES: Final = 100
MAX_MODEL_VERSIONS: Final = 40
MAX_AGENT_RUNS: Final = 12
# Checks whose result the backend computes and sends as a deterministic finding; the engine echoes
# them (v2-3 T9 trust rules), except C01/C02 `no_data` under the stale-data rule (TL:164-165).
BACKEND_OWNED_CHECKS: Final[frozenset[str]] = frozenset(
    {"A01", "A03", "A08", "C01", "C02", "C03", "C04", "C05"}
)

ShortText = Annotated[NonBlankStr, Field(max_length=120)]
Weight = Annotated[Decimal, Field(ge=0, le=100)]
Fraction = Annotated[Decimal, Field(ge=0, le=1)]
DecimalScore = Annotated[Decimal, Field(ge=0, le=100)]


class HealthListingRef(_HealthModel):
    """Which listing a scan read (TL:122): a Kuinn draft version or a marketplace snapshot."""

    source: HealthSource
    snapshot_id: UUID | None = None
    listing_id: UUID | None = None
    listing_version_id: UUID | None = None
    marketplace: Marketplace
    category: Slug | None = None
    fetched_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _source_needs(self) -> HealthListingRef:
        if self.source == "kuinn_draft":
            if self.listing_version_id is None:
                raise ValueError("kuinn_draft needs listing_version_id")
        elif self.snapshot_id is None or self.fetched_at is None:
            raise ValueError(f"{self.source} needs snapshot_id and fetched_at")
        return self


class HealthListing(_HealthModel):
    """The engine's input (TL:118): every content field optional, no product id, no images (V3).

    Size caps mirror `CanonicalListing`; a missing field is itself a finding, never an error."""

    source: HealthSource
    # v1.1 (DOC:118): the marketplace and the category pack version it is scored against; no
    # pack is released yet, so the version is optional until M3-03.
    marketplace: Marketplace
    category_pack_version: Annotated[int, Field(ge=1)] | None = None
    title: Annotated[NonBlankStr, Field(max_length=500)] | None = None
    bullets: (
        Annotated[list[Annotated[NonBlankStr, Field(max_length=1000)]], Field(max_length=10)] | None
    ) = None
    description: Annotated[NonBlankStr, Field(max_length=5000)] | None = None
    backend_terms: (
        Annotated[list[Annotated[NonBlankStr, Field(max_length=256)]], Field(max_length=50)] | None
    ) = None
    attributes: Annotated[dict[AttrKey, JsonValue], Field(max_length=MAX_HEALTH_ATTRIBUTES)] = (
        Field(default_factory=dict)
    )
    product_type: Annotated[NonBlankStr, Field(max_length=64)] | None = None
    brand: Annotated[NonBlankStr, Field(max_length=200)] | None = None
    price: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)] | None = None
    # the product facts the seller gave or confirmed: the truth the copy is checked against,
    # never what the listing itself claims (that is `attributes`)
    facts: Annotated[dict[AttrKey, JsonValue], Field(max_length=MAX_HEALTH_ATTRIBUTES)] | None = (
        None
    )
    # `GenerationContext.brand_profile`'s shape; only `brand_voice` is sent
    brand_profile: dict[str, JsonValue] | None = None
    # the name the seller gave the product in Kuinn, never a title Kuinn brought in from the
    # marketplace: the seller's own words, so copy that repeats one of them states nothing new. It
    # backs no claim, and a fact that says something else wins
    product_name: Annotated[NonBlankStr, Field(max_length=500)] | None = None
    # what the variants of a style differ in: each variant's own title names it, the main title does
    # not. Null for one product or a single variant
    varies_by: (
        Annotated[list[Literal["color", "size"]], Field(min_length=1, max_length=2)] | None
    ) = None

    @model_validator(mode="after")
    def _json_cap(self) -> HealthListing:
        if len(self.model_dump_json().encode()) > MAX_HEALTH_LISTING_BYTES:
            raise ValueError(f"listing JSON exceeds {MAX_HEALTH_LISTING_BYTES} bytes")
        return self


class DimensionDef(_HealthModel):
    dimension: Dimension
    name: ShortText
    weight: Weight
    effective_from: AwareDatetime


class CheckDef(_HealthModel):
    """One `evaluation_checks` row (TL:453). `severity_rule`, `remediation_route` and
    `applicability` stay loosely typed until the M1-04 seed fills them. `owner_check` names the
    check that takes the penalty for a finding this check also sees (TL:163: T07 -> C03)."""

    check_id: CheckId
    dimension: Dimension
    name: Annotated[NonBlankStr, Field(max_length=200)]
    weight: Weight
    check_type: EvidenceSource
    required_inputs: Annotated[list[ShortText], Field(max_length=20)] = Field(default_factory=list)
    severity_rule: dict[str, JsonValue] | None = None
    hard_gate: bool = False
    owner_check: CheckId | None = None
    evidence_required: bool = True
    remediation_route: ShortText | None = None
    applicability: dict[str, JsonValue] | None = None
    effective_from: AwareDatetime

    @model_validator(mode="after")
    def _judge_never_gates(self) -> CheckDef:
        # DOC:153 (1): only code results or marketplace-observed data trigger a gate.
        if self.hard_gate and self.check_type == "judge":
            raise ValueError(f"check {self.check_id}: a judge-only check is never a hard gate")
        return self


class DeterministicFinding(_HealthModel):
    """A backend-owned check result (V2:105), sent with the request and echoed by the engine."""

    check_id: CheckId
    result: CheckResultKind
    score: Score | None = None
    status: CheckStatus | None = None
    evidence: Annotated[list[EvidenceItem], Field(max_length=MAX_EVIDENCE_ITEMS)] = Field(
        default_factory=list
    )
    error_code: ErrorCode | None = None
    fetched_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _rules(self) -> DeterministicFinding:
        check_score_rule(self.result, self.score, self.status)
        return self


class EvaluateRequest(_HealthModel):
    """One `evaluate_listing` call. `as_of` is the evaluation clock: the stale-data rule runs
    against it, never a wall clock, so the same input gives the same report (TL:173)."""

    schema_version: str = SCHEMA_VERSION
    request_id: RequestId
    tenant_id: UUID
    as_of: AwareDatetime
    listing: HealthListing
    ref: HealthListingRef
    checks_version: Annotated[int, Field(ge=1)]
    dimensions: Annotated[list[DimensionDef], Field(min_length=1, max_length=MAX_DIMENSIONS)]
    checks: Annotated[list[CheckDef], Field(min_length=1, max_length=MAX_CHECKS)]
    deterministic_findings: Annotated[list[DeterministicFinding], Field(max_length=MAX_CHECKS)] = (
        Field(default_factory=list)
    )

    @model_validator(mode="after")
    def _references(self) -> EvaluateRequest:
        if self.listing.source != self.ref.source:
            raise ValueError(
                f"listing source {self.listing.source} does not match ref source {self.ref.source}"
            )
        if self.listing.marketplace != self.ref.marketplace:
            raise ValueError("listing marketplace does not match ref marketplace")
        _refuse_duplicates("dimension", [d.dimension for d in self.dimensions])
        _refuse_duplicates("check", [c.check_id for c in self.checks])
        _refuse_duplicates("finding for check", [f.check_id for f in self.deterministic_findings])
        dims = {d.dimension for d in self.dimensions}
        check_ids = {c.check_id for c in self.checks}
        for check in self.checks:
            if check.check_id[0] != check.dimension:
                raise ValueError(
                    f"check {check.check_id} is filed under dimension {check.dimension}"
                )
            if check.dimension not in dims:
                raise ValueError(
                    f"check {check.check_id}: dimension {check.dimension} is not in dimensions"
                )
            if check.owner_check is not None and check.owner_check not in check_ids:
                raise ValueError(
                    f"check {check.check_id}: owner check {check.owner_check} is not in checks"
                )
        for finding in self.deterministic_findings:
            if finding.check_id not in check_ids:
                raise ValueError(f"finding {finding.check_id} names no check in checks")
        # The listing (seller CSV, marketplace JSON) and the registry's free dicts reach the judge
        # prompt: refuse secret-named keys at any depth, as GenerationContext does (invariant 6).
        walk_seam_dicts_and_text(self)
        return self


class DimensionResult(_HealthModel):
    dimension: Dimension
    score: DecimalScore | None = None
    weight: Weight
    coverage: Fraction
    checks: Annotated[list[CheckResult], Field(max_length=MAX_CHECKS)] = Field(default_factory=list)


class ProposedFix(_HealthModel):
    """A suggested change to one field (TL:132); a human approves it and the rules re-validate it."""

    target: FieldPath
    suggested_value: Annotated[str, Field(max_length=2000)] | None = None
    validation_required: bool = True


class HealthIssue(_HealthModel):
    issue_key: IssueKey
    check_ids: Annotated[list[CheckId], Field(min_length=1, max_length=20)]
    severity: HealthSeverity
    impact: Fraction
    confidence: Fraction
    effort: Annotated[int, Field(ge=1, le=3)]
    priority: Fraction
    root_cause: RootCause | None = None
    label: IssueLabel
    recommendation: Annotated[NonBlankStr, Field(max_length=1000)]
    # "A human approves every change" (TL:475, TL:922): a report cannot say a change skips review.
    approval_required: Literal[True] = True
    fix: ProposedFix | None = None

    @model_validator(mode="after")
    def _suspected_is_not_critical(self) -> HealthIssue:
        # DOC:153 (4): an unconfirmed policy issue is High at most, never a gate.
        if self.label == "suspected_policy" and self.severity == "critical":
            raise ValueError("a suspected_policy issue is never critical")
        return self


MAX_NOTE_TEXT: Final = 200  # a coverage note's text; evidence text may be longer (cut it)


class CoverageNote(_HealthModel):
    """One check that did not count, and why, in plain words (DOC:126, 160)."""

    check: CheckId
    reason: CoverageReason
    text: Annotated[NonBlankStr, Field(max_length=MAX_NOTE_TEXT)]


Reasons = Annotated[list[Annotated[NonBlankStr, Field(max_length=200)]], Field(max_length=10)]


class ContentQuality(_HealthModel):
    """The Content Quality score over T S A K (DOC:146); compliance never moves it (DOC:483).
    `band` is `critical` exactly when a T S A K hard gate fails, else it follows the score."""

    score: DecimalScore | None = None
    band: HealthBand
    coverage: Fraction
    confidence: HealthConfidence
    coverage_notes: Annotated[list[CoverageNote], Field(max_length=MAX_CHECKS)] = Field(
        default_factory=list
    )
    confidence_reasons: Reasons = Field(default_factory=list)


class ComplianceStatus(_HealthModel):
    """Compliance & Status, its own section (DOC:147): a score over C01-C05 and a state, `blocked`
    exactly when a C hard gate fails. Named apart from the V1 listing's `compliance_status`
    string only by where it sits (`HealthReport.compliance_status`)."""

    score: DecimalScore | None = None
    state: ComplianceState
    coverage: Fraction
    checks: Annotated[list[CheckId], Field(max_length=MAX_CHECKS)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _c_only(self) -> ComplianceStatus:
        _refuse_duplicates("compliance check", self.checks)
        for check_id in self.checks:
            if check_id[0] != COMPLIANCE_DIMENSION:
                raise ValueError(f"compliance lists {check_id}, which is not a C check")
        return self


# ---- v2-6 (2.14, DOC:399): keyword intelligence, an optional part of the report ----
# Provisional until the AI and FE leads sign off (V2-W2-0047-DESIGN 9 Q8). One term is main's
# `KeywordTerm` (its `source`, and the demand fields that stay empty until a provider is approved)
# plus what the apply needs: `relevance`, `placements` and `covered`. The backend strips the part
# from `health_scans.report` and keeps a trusted copy in `listing_keyword_sets`.

KeywordRelevance = Literal["high", "medium", "low", "wrong"]
KeywordPlacement = Literal["title", "bullets", "description", "backend"]

MAX_KEYWORD_TERM: Final = 100
MAX_CLUSTER_TERMS: Final = 30
MAX_KEYWORD_CLUSTERS: Final = 5
# the demand fields of `KeywordTerm` (DOC:399): empty until a demand provider is approved
KEYWORD_DEMAND_FIELDS: Final = ("volume", "trend", "provider", "fetched_at")
# Refused in a term: C0 and C1 controls, DEL, and the bidirectional overrides, embeddings, isolates
# and marks (a reversed term would read one way and publish another). ZWJ and ZWNJ stay allowed:
# Indic scripts need them.
_BIDI_CONTROLS: Final = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def _keyword_term(value: str) -> str:
    term = unicodedata.normalize("NFC", value).strip()
    if not term:
        raise ValueError("a keyword term must not be blank")
    if len(term) > MAX_KEYWORD_TERM:
        raise ValueError(f"a keyword term is at most {MAX_KEYWORD_TERM} characters")
    for ch in term:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in _BIDI_CONTROLS:
            raise ValueError("a keyword term must not hold control or bidirectional characters")
    return term


KeywordText = Annotated[str, AfterValidator(_keyword_term)]


def keyword_key(term: str) -> str:
    """The case-folded form two terms are compared by (`Linen` and ` linen ` are one term)."""
    return unicodedata.normalize("NFKC", term).strip().casefold()


class KeywordIntelTerm(KeywordTerm):
    """Main's `KeywordTerm` (`term`, `source`, the demand fields) with the engine's reading of it:
    how relevant it is, where the copy should place it and whether the copy already covers it."""

    term: KeywordText
    relevance: KeywordRelevance
    placements: Annotated[list[KeywordPlacement], Field(max_length=4)] = Field(default_factory=list)
    covered: bool = False

    @model_validator(mode="after")
    def _unique_placements(self) -> KeywordIntelTerm:
        _refuse_duplicates("placement", list(self.placements))
        return self


class KeywordCluster(_HealthModel):
    kind: ClusterKind
    terms: Annotated[list[KeywordIntelTerm], Field(max_length=MAX_CLUSTER_TERMS)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _unique_terms(self) -> KeywordCluster:
        _refuse_duplicates("term", [keyword_key(t.term) for t in self.terms])
        return self


class ClusterCoverage(_HealthModel):
    kind: ClusterKind
    covered_in: Annotated[list[KeywordPlacement], Field(max_length=4)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_placements(self) -> ClusterCoverage:
        _refuse_duplicates("placement", list(self.covered_in))
        return self


class KeywordIntel(_HealthModel):
    """The engine's keyword clusters for one listing and where the copy covers each kind."""

    clusters: Annotated[list[KeywordCluster], Field(max_length=MAX_KEYWORD_CLUSTERS)] = Field(
        default_factory=list
    )
    coverage: Annotated[list[ClusterCoverage], Field(max_length=MAX_KEYWORD_CLUSTERS)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _kinds(self) -> KeywordIntel:
        kinds = [c.kind for c in self.clusters]
        _refuse_duplicates("cluster kind", list(kinds))
        _refuse_duplicates("coverage kind", [c.kind for c in self.coverage])
        stray = next((c.kind for c in self.coverage if c.kind not in kinds), None)
        if stray is not None:
            raise ValueError(f"coverage names kind {stray!r} that has no cluster")
        return self


class HealthReport(_HealthModel):
    """One shape for the creation gate, the health API, monitoring and the frontend (TL:121-134)."""

    schema_version: str = SCHEMA_VERSION
    listing_ref: HealthListingRef
    engine_version: ShortText
    checks_version: Annotated[int, Field(ge=1)]
    model_versions: Annotated[
        dict[ShortText, Annotated[str, Field(max_length=120)]],
        Field(max_length=MAX_MODEL_VERSIONS),
    ] = Field(default_factory=dict)
    content_quality: ContentQuality
    compliance_status: ComplianceStatus
    overall: OverallBand
    hard_gates: Annotated[list[CheckId], Field(max_length=MAX_CHECKS)] = Field(default_factory=list)
    dimensions: Annotated[list[DimensionResult], Field(max_length=MAX_DIMENSIONS)] = Field(
        default_factory=list
    )
    issues: Annotated[list[HealthIssue], Field(max_length=MAX_ISSUES)] = Field(default_factory=list)
    not_measured: Annotated[
        list[Annotated[NonBlankStr, Field(max_length=200)]], Field(max_length=MAX_CHECKS)
    ] = Field(default_factory=list)
    data_as_of: AwareDatetime | None = None
    agent_runs: Annotated[list[AgentRunRecord], Field(max_length=MAX_AGENT_RUNS)] = Field(
        default_factory=list
    )
    # v2-6: optional; never stored in `health_scans.report` and never shown by the scan read
    keywords: KeywordIntel | None = None

    @model_validator(mode="after")
    def _rules(self) -> HealthReport:
        self._band_rules()
        _refuse_duplicates("dimension", [d.dimension for d in self.dimensions])
        for dim in self.dimensions:
            for check in dim.checks:
                if check.id[0] != dim.dimension:
                    raise ValueError(f"check {check.id} is filed under dimension {dim.dimension}")
        checks = [check for dim in self.dimensions for check in dim.checks]
        _refuse_duplicates("check", [check.id for check in checks])
        _refuse_duplicates("issue_key", [issue.issue_key for issue in self.issues])
        _refuse_duplicates("hard gate", self.hard_gates)
        # Every hard gate is a check `fail` (TL:166-167); a stale C01/C02 is `no_data`, never a gate.
        by_id = {check.id: check for check in checks}
        for gate in self.hard_gates:
            if gate not in by_id or by_id[gate].status != "fail":
                raise ValueError(f"hard gate {gate} names no failing check in the report")
            if by_id[gate].source == "judge":
                raise ValueError(f"hard gate {gate} is a judge-only check (DOC:153)")
        penalised: Counter[tuple[str, str | None]] = Counter(
            (item.finding_key, item.field_path)
            for check in checks
            for item in check.evidence
            if item.finding_key is not None and item.penalised
        )
        # `next`, not `sorted`: field_path may be None, and None < str raises a raw TypeError.
        twice = next((key for key, n in penalised.items() if n > 1), None)
        if twice is not None:
            raise ValueError(f"finding {twice[0]!r} is penalised more than once")
        scored = {check.id[0] for check in checks if check.result == "score"}
        if self.content_quality.score is None and scored & CONTENT_DIMENSIONS:
            raise ValueError("content_quality.score is missing but a content check was scored")
        if self.compliance_status.score is None and COMPLIANCE_DIMENSION in scored:
            raise ValueError("compliance_status.score is missing but a C check was scored")
        if self.compliance_status.state in {"clear", "unknown"} and any(
            cid[0] == COMPLIANCE_DIMENSION for issue in self.issues for cid in issue.check_ids
        ):
            raise ValueError(
                f"compliance is {self.compliance_status.state} but an issue names a C check"
            )
        return self

    def _band_rules(self) -> None:
        """The Critical rule (DOC:153-154): a content gate makes the content band `critical`, a C
        gate makes the compliance state `blocked`, and `overall` is the worse of the two, or
        `insufficient_data` when no gate fails and the engine finds too little data to rate
        (owner, 10 Dec). `unknown` compliance has no score and leaves the content band as is."""
        content_gate = any(gate[0] in CONTENT_DIMENSIONS for gate in self.hard_gates)
        c_gate = any(gate[0] == COMPLIANCE_DIMENSION for gate in self.hard_gates)
        quality = self.content_quality
        if content_gate != (quality.band == "critical"):
            raise ValueError("content_quality.band is critical exactly when a T S A K gate fails")
        if not content_gate and quality.band != band_for_score(quality.score):
            raise ValueError(f"content_quality.band {quality.band} does not match its score")
        if c_gate != (self.compliance_status.state == "blocked"):
            raise ValueError("compliance_status.state is blocked exactly when a C gate fails")
        if self.compliance_status.state == "unknown" and self.compliance_status.score is not None:
            raise ValueError("compliance_status.state is unknown only when no C check is scored")
        worse = overall_band(quality.band, self.compliance_status.state)
        if self.overall == INSUFFICIENT_DATA:
            # "Not enough data" never hides a verified blocker or a measured problem: it replaces
            # only a result with no content score behind it, or one that would read Healthy. The
            # coverage threshold is the engine's (TL 2.4), so the contract does not copy it, and
            # it never requires the value (an engine that does not emit it stays valid).
            if self.hard_gates:
                raise ValueError("overall is insufficient_data only when no hard gate fails")
            if quality.score is not None and worse != "healthy":
                raise ValueError(f"overall is insufficient_data but the measured result is {worse}")
        elif self.overall != worse:
            raise ValueError("overall is the worse of the content band and the compliance state")


class FixConstraints(_HealthModel):
    marketplace_compliance: bool
    no_unsupported_claims: bool


class FixRequest(_HealthModel):
    """Regenerate one target field (TL:135-139; v2-5 CR1). The envelope (request id, tenant,
    listing, report) belongs to v2-5's `ProposeFixRequest`."""

    target: FieldPath
    current_score: Score
    required_changes: Annotated[
        list[Annotated[NonBlankStr, Field(max_length=300)]], Field(min_length=1, max_length=10)
    ]
    preserve: Annotated[
        list[Annotated[NonBlankStr, Field(max_length=300)]], Field(max_length=20)
    ] = Field(default_factory=list)
    constraints: FixConstraints
    issue_keys: Annotated[list[IssueKey], Field(max_length=50)] = Field(default_factory=list)


# ---- v1.1 (DOC:377-387): the four checks every proposed fix passes before a person sees it ----

FixCheckName = Literal["deterministic", "marketplace", "rescore", "regression"]
# `not_validated`: the marketplace has no dry run (the fix may go on, labelled so). `unavailable`:
# the re-score could not run; the fix fails closed (V2-DECISIONS 39). `not_run`: an earlier check
# stopped the fix.
FixCheckOutcome = Literal["passed", "failed", "not_validated", "unavailable", "not_run"]
FIX_CHECK_ORDER: Final[tuple[FixCheckName, ...]] = (
    "deterministic",
    "marketplace",
    "rescore",
    "regression",
)
_FIX_GOES_ON: Final = frozenset({"passed", "not_validated"})


class FixCheck(_HealthModel):
    check: FixCheckName
    outcome: FixCheckOutcome
    reasons: Annotated[
        list[Annotated[NonBlankStr, Field(max_length=300)]], Field(max_length=20)
    ] = Field(default_factory=list)


class FixValidation(_HealthModel):
    """The four checks of one fix, in order (DOC:379-387). `passed` is true only when each check
    passed (the marketplace one may be `not_validated`); after a stop the rest are `not_run`."""

    checks: Annotated[list[FixCheck], Field(min_length=4, max_length=4)]
    passed: bool

    @model_validator(mode="after")
    def _rules(self) -> FixValidation:
        if tuple(c.check for c in self.checks) != FIX_CHECK_ORDER:
            raise ValueError(f"checks run in the order {', '.join(FIX_CHECK_ORDER)}")
        stopped = False
        for check in self.checks:
            if check.outcome == "not_validated" and check.check != "marketplace":
                raise ValueError("only the marketplace check can be not_validated")
            if check.outcome == "unavailable" and check.check != "rescore":
                raise ValueError("only the rescore check can be unavailable")
            if stopped != (check.outcome == "not_run"):
                raise ValueError("a check is not_run exactly when an earlier one stopped the fix")
            stopped = stopped or check.outcome not in _FIX_GOES_ON
        if self.passed == stopped:
            raise ValueError("passed is true exactly when no check stopped the fix")
        return self


# ---- v2-5 T1: the fix seam (`propose_fix`; provisional until the tech lead and the AI pair
# sign off) ----

MAX_FIX_ISSUES: Final = 50
MAX_FIX_TARGETS: Final = 10  # `jobs.MAX_TARGET_FIELDS`: one rewrite touches at most ten fields
MAX_FIX_LOCKED: Final = 200
MAX_FIX_PRODUCT_BYTES: Final = 256 * 1024
MAX_FIX_RUNS: Final = 20
MAX_FIX_VALUE: Final = 5_000  # the longest listing field (`content.description`)
MAX_FIX_LIST: Final = 50  # the longest listing list (`keywords.*`)
MAX_FIX_FAILED_ROUNDS: Final = 2  # the first try and at most 2 retries: at most 2 failed before
_JSON: Final = TypeAdapter(dict[str, JsonValue])

FixText = Annotated[str, Field(max_length=MAX_FIX_VALUE)]
FixValue = FixText | Annotated[list[FixText], Field(max_length=MAX_FIX_LIST)] | int | float | bool


def path_covers(outer: str, inner: str) -> bool:
    """`outer` is `inner` or a whole list `inner` indexes (`content.bullets` covers
    `content.bullets[2]`)."""
    return inner == outer or inner.startswith(outer + "[")


def _unique(name: str, values: list[str]) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"{name} must be unique")


class FixChange(_HealthModel):
    """One rewritten field: its value as the engine read it (`before`, null when absent) and the
    new value. The backend merges only target paths and re-checks every change."""

    field_path: FieldPath
    before: FixValue | None = None
    after: FixValue


class ProposeFixRequest(_HealthModel):
    """The input of `propose_fix`: one listing, the report that found its issues, the issues to
    fix and the fields the engine may rewrite. `product` is the prompt-safe product projection
    (as `GenerationContext.product`); a secret-named key anywhere is refused (invariant 6)."""

    schema_version: str = SCHEMA_VERSION
    request_id: RequestId
    tenant_id: UUID
    listing: CanonicalListing
    product: dict[str, JsonValue] = Field(default_factory=dict)
    report: HealthReport
    issue_keys: Annotated[list[IssueKey], Field(min_length=1, max_length=MAX_FIX_ISSUES)]
    target_fields: Annotated[list[FieldPath], Field(min_length=1, max_length=MAX_FIX_TARGETS)]
    locked_paths: Annotated[list[FieldPath], Field(max_length=MAX_FIX_LOCKED)] = Field(
        default_factory=list
    )
    checks_version: Annotated[int, Field(ge=1)]
    # the verdicts of this fix's earlier rounds, oldest first (empty on the first try), so a retry
    # can answer what stopped the last one; the reasons are data, never instructions
    failed_rounds: Annotated[list[FixValidation], Field(max_length=MAX_FIX_FAILED_ROUNDS)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _rules(self) -> ProposeFixRequest:
        _unique("issue_keys", self.issue_keys)
        _unique("target_fields", self.target_fields)
        known = {issue.issue_key for issue in self.report.issues}
        for key in self.issue_keys:
            if key not in known:
                raise ValueError(f"issue {key!r} is not in the report")
        for target in self.target_fields:
            for locked in self.locked_paths:
                if path_covers(locked, target) or path_covers(target, locked):
                    raise ValueError(f"target {target!r} is locked")
        if any(verdict.passed for verdict in self.failed_rounds):
            raise ValueError("failed_rounds holds a round that passed")
        if len(_JSON.dump_json(self.product)) > MAX_FIX_PRODUCT_BYTES:
            raise ValueError("product is over 256 KiB")
        walk_seam_dicts_and_text(self)
        return self


class ProposeFixResult(_HealthModel):
    """The answer of `propose_fix`: one `FixRequest` per target it worked on, the rewritten fields
    and the run records (every AI call persists an `AgentRun`, invariant 7)."""

    fix_requests: Annotated[list[FixRequest], Field(max_length=MAX_FIX_TARGETS)] = Field(
        default_factory=list
    )
    changes: Annotated[list[FixChange], Field(max_length=MAX_FIX_TARGETS)] = Field(
        default_factory=list
    )
    agent_runs: Annotated[list[AgentRunRecord], Field(max_length=MAX_FIX_RUNS)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _rules(self) -> ProposeFixResult:
        _unique("change field_path", [c.field_path for c in self.changes])
        return self


# ---- v2-3 T2: a Kuinn draft as the engine's input ----

_DRAFT_TITLE: Final = 500
_DRAFT_BULLET: Final = 1_000
_DRAFT_BULLETS: Final = 10
_DRAFT_DESCRIPTION: Final = 5_000
_DRAFT_TERM: Final = 256
_DRAFT_TERMS: Final = 50
# the price keys: a snapshot's price has its own field, so neither builder sends them as attributes
_PRICE_KEYS: Final = frozenset({"mrp", "selling_price"})
_ATTR_KEY: Final = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
_ATTRS_JSON: Final = TypeAdapter(dict[str, JsonValue])


def health_listing_from_canonical(listing: CanonicalListing) -> HealthListing:
    """A Kuinn draft version as the engine's input (`source` `kuinn_draft`). Pure; never raises
    on length, so it maps a constructed listing past the canonical caps too.

    - Title (500), bullets (10 x 1,000, blanks dropped), description (5,000), each stripped and
      cut; blank -> None.
    - `backend_terms`: the one keyword value the adapters send (the search then the hidden terms,
      a repeat dropped, joined by one space) read back word by word, a repeat dropped, 50 x 256:
      what a snapshot of the published listing reads.
    - `attributes`: the listing's own keys (the snapshot builder's key vocabulary), at most 128,
      the price keys and non-JSON or non-finite values left out, the whole listing under 1 MiB.
    - `brand`, `product_type`, `price`: None (a canonical listing carries none of them).
    """
    content = listing.content
    bare = HealthListing(
        source="kuinn_draft",
        marketplace=listing.marketplace,
        title=_draft_text(getattr(content, "title", None), _DRAFT_TITLE),
        bullets=_draft_bullets(getattr(content, "bullets", None)),
        description=_draft_text(getattr(content, "description", None), _DRAFT_DESCRIPTION),
        backend_terms=_draft_terms(listing.keywords),
    )
    # the attributes get what the rest leaves under the cap, measured as the cap measures it:
    # the bare dump already holds `"attributes":{}`, so the filled object adds its size less 2
    budget = MAX_HEALTH_LISTING_BYTES - len(bare.model_dump_json().encode()) + 2
    attributes = _draft_attributes(listing.attributes, budget)
    if not attributes:
        return bare
    return HealthListing(**{**dict(bare), "attributes": attributes})


def _draft_text(value: object, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()[:cap].strip()
    return text or None


def _draft_bullets(value: object) -> list[str] | None:
    if not isinstance(value, list | tuple):
        return None
    kept = (_draft_text(v, _DRAFT_BULLET) for v in value)
    out = [t for t in kept if t is not None][:_DRAFT_BULLETS]
    return out or None


def _draft_terms(keywords: object) -> list[str] | None:
    phrases: list[str] = []
    seen: set[str] = set()
    for name in ("search_terms", "hidden_terms"):
        terms = getattr(keywords, name, None)
        for term in terms if isinstance(terms, list | tuple) else ():
            if not isinstance(term, str):
                continue
            key = unicodedata.normalize("NFKC", term).strip().casefold()
            if key and key not in seen:
                seen.add(key)
                phrases.append(term.strip())
    words: list[str] = []
    seen_words: set[str] = set()
    for word in " ".join(phrases).split():
        term = word[:_DRAFT_TERM]
        key = term.casefold()
        if key not in seen_words:
            seen_words.add(key)
            words.append(term)
        if len(words) == _DRAFT_TERMS:
            break
    return words or None


def _draft_value(value: object) -> JsonValue | None:
    if isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list | tuple):
        items: list[JsonValue] = [v for v in value if isinstance(v, str)]
        return items if len(items) == len(value) else None
    return None


def _json_size(value: dict[str, JsonValue]) -> int:
    """Bytes of `value` as `model_dump_json` writes it (pydantic's serializer, not `json`:
    floats such as `1e-05` and escapes are written its way)."""
    return len(_ATTRS_JSON.dump_json(value))


def _draft_attributes(raw: object, budget: int) -> dict[str, JsonValue]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, JsonValue] = {}
    for key in sorted(k for k in raw if isinstance(k, str)):
        if key in _PRICE_KEYS or not _ATTR_KEY.fullmatch(key):
            continue
        value = _draft_value(raw[key])
        if value is None:
            continue
        out[key] = value
        if len(out) == MAX_HEALTH_ATTRIBUTES:
            break
    total = _json_size(out)
    if total > budget:
        sizes = {k: _json_size({k: v}) for k, v in out.items()}
        for key in sorted(sizes, key=lambda k: (-sizes[k], k)):
            del out[key]
            total -= sizes[key] - 1  # its `"k":v` text and one comma (the braces stay)
            if total <= budget:
                break
    return out
