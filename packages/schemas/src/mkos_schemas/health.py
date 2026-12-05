"""V2 listing health contract (3.0.0, v2-0 M1-01; provisional until the AI pair signs off).

The backend sends one listing (a Kuinn draft or a marketplace snapshot) with the check registry
and its own deterministic findings; the pipeline's `evaluate_listing` answers one `HealthReport`.
Every model refuses unknown keys: a field the other side does not know is a contract change, never
a silent drop. Images are out of scope until V3, so no model here carries one.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .base import NonBlankStr, StrictModel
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


class HealthModel(StrictModel):
    """The health contract's base: unknown keys are refused, text is kept as sent."""

    model_config = ConfigDict(str_strip_whitespace=False)


class EvidenceItem(HealthModel):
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


class CheckResult(HealthModel):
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
