"""The v2-6 keyword API models (Week 2; V2-W2-0047-DESIGN 6.3). Competitor and profit models come
with their own steps.

- `KeywordSetOut {id, scan_id, engine_version, created_at, clusters, coverage, stale}`: one stored
  set; `stale` once the listing version it was read from is no longer the listing's current one.
  `clusters` and `coverage` are the contract's own models (`mkos_schemas.health`), so every term
  carries its `source` and its (empty) demand fields; a stored set was trusted against them before
  it was written.
- `KeywordsOut {listing_id, keyword_set: KeywordSetOut | null}`: the listing's latest set, with
  its coverage map.
- `KeywordApplyIn {keyword_set_id, based_on_version_id, terms (1-20, unique case-folded)}`
  refuses unknown keys. `KeywordApplyOut {listing_id, version_id, added, skipped[{term, reason}]}`:
  `version_id` is the new version, or the current one when nothing was added.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal
from uuid import UUID

from mkos_schemas.base import NonBlankStr, StrictModel, WireModel
from mkos_schemas.health import (
    MAX_KEYWORD_CLUSTERS,
    MAX_KEYWORD_TERM,
    ClusterCoverage,
    KeywordCluster,
    keyword_key,
)
from pydantic import AwareDatetime, Field, model_validator

__all__ = [
    "MAX_APPLY_TERMS",
    "KeywordApplyIn",
    "KeywordApplyOut",
    "KeywordSetOut",
    "KeywordSkipOut",
    "KeywordSkipReason",
    "KeywordsOut",
]

MAX_APPLY_TERMS: Final = 20
# `competitor_brand` is in the vocabulary now (a Literal member added later is MAJOR, RULES §11)
# but not emitted until competitor sets are stored (v2-6 PR-2 brings the guard back)
KeywordSkipReason = Literal[
    "not_in_set", "low_relevance", "competitor_brand", "already_present", "cap"
]
ApplyTerm = Annotated[NonBlankStr, Field(max_length=MAX_KEYWORD_TERM)]


class KeywordSetOut(WireModel):
    id: UUID
    scan_id: UUID
    engine_version: Annotated[str, Field(max_length=120)]
    created_at: AwareDatetime
    clusters: Annotated[list[KeywordCluster], Field(max_length=MAX_KEYWORD_CLUSTERS)]
    coverage: Annotated[list[ClusterCoverage], Field(max_length=MAX_KEYWORD_CLUSTERS)]
    stale: bool


class KeywordsOut(WireModel):
    listing_id: UUID
    keyword_set: KeywordSetOut | None = None


class KeywordApplyIn(StrictModel):
    """Terms from the listing's latest keyword set to append to its backend search terms."""

    keyword_set_id: UUID
    based_on_version_id: UUID
    terms: Annotated[list[ApplyTerm], Field(min_length=1, max_length=MAX_APPLY_TERMS)]

    @model_validator(mode="after")
    def _unique(self) -> KeywordApplyIn:
        keys = [keyword_key(t) for t in self.terms]
        if len(keys) != len(set(keys)):
            raise ValueError("terms must be unique (case is ignored)")
        return self


class KeywordSkipOut(WireModel):
    term: Annotated[str, Field(max_length=MAX_KEYWORD_TERM)]
    reason: KeywordSkipReason


class KeywordApplyOut(WireModel):
    listing_id: UUID
    version_id: UUID
    added: Annotated[list[str], Field(max_length=MAX_APPLY_TERMS)] = Field(default_factory=list)
    skipped: Annotated[list[KeywordSkipOut], Field(max_length=MAX_APPLY_TERMS)] = Field(
        default_factory=list
    )
