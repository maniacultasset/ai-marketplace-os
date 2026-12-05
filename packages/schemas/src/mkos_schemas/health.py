"""V2 listing health contract (3.0.0, v2-0 M1-01; provisional until the AI pair signs off).

The backend sends one listing (a Kuinn draft or a marketplace snapshot) with the check registry
and its own deterministic findings; the pipeline's `evaluate_listing` answers one `HealthReport`.
Every model refuses unknown keys: a field the other side does not know is a contract change, never
a silent drop. Images are out of scope until V3, so no model here carries one.
"""

from __future__ import annotations

from collections import Counter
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
from .paths import is_valid_field_path

# ---- vocabularies (TL:117-169, V2:97, V2:158-162, V2:280) ----

HealthSource = Literal["kuinn_draft", "live_snapshot", "imported"]
SourceType = Literal[
    "marketplace_observed", "kuinn_draft", "seller_entered", "kuinn_inferred", "unavailable"
]
CheckResultKind = Literal["score", "not_applicable", "no_data"]
CheckStatus = Literal["pass", "warn", "fail"]
HealthBand = Literal["healthy", "needs_work", "at_risk", "critical"]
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
    score: DecimalScore | None = None
    band: HealthBand
    coverage: Fraction
    confidence: HealthConfidence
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

    @model_validator(mode="after")
    def _rules(self) -> HealthReport:
        if (self.band == "critical") != bool(self.hard_gates):
            raise ValueError("band is critical exactly when a hard gate fails")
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
        status_by_id = {check.id: check.status for check in checks}
        for gate in self.hard_gates:
            if status_by_id.get(gate) != "fail":
                raise ValueError(f"hard gate {gate} names no failing check in the report")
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
        if self.score is None and any(check.result == "score" for check in checks):
            raise ValueError("score is missing but a check was scored")
        return self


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
