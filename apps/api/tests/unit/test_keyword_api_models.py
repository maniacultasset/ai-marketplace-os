"""v2-6 (Week 2; AC11; D19): the keyword API models. The apply body refuses unknown keys, 0 or 21
terms, a blank or over-long term and a case-folded repeat; the outputs round-trip their examples;
`KeywordSetOut` reuses the contract's cluster models; the JSON Schemas carry no float."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from app.api.v1.examples import SUCCESS_EXAMPLES
from app.api.v1.schemas.market import (
    MAX_APPLY_TERMS,
    KeywordApplyIn,
    KeywordApplyOut,
    KeywordSetOut,
    KeywordSkipReason,
    KeywordsOut,
)
from mkos_schemas.health import KeywordCluster
from pydantic import ValidationError


def _body(**extra: Any) -> dict[str, Any]:
    return {
        "keyword_set_id": str(uuid4()),
        "based_on_version_id": str(uuid4()),
        "terms": ["linen shirt"],
        **extra,
    }


def test_a_good_body_parses() -> None:
    body = KeywordApplyIn.model_validate(_body(terms=["linen shirt", "शुद्ध लिनन"]))
    assert body.terms == ["linen shirt", "शुद्ध लिनन"]


@pytest.mark.parametrize(
    "bad",
    [
        {"terms": []},
        {"terms": [f"t{n}" for n in range(MAX_APPLY_TERMS + 1)]},
        {"terms": [" "]},
        {"terms": ["x" * 101]},
        {"terms": ["Linen", "linen"]},
        {"terms": "linen"},
        {"extra": 1},
        {"keyword_set_id": "nope"},
        {"based_on_version_id": None},
    ],
)
def test_bad_bodies_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        KeywordApplyIn.model_validate(_body(**bad))


@pytest.mark.parametrize(
    ("model", "op_id"),
    [
        (KeywordsOut, "keywords_listing_get"),
        (KeywordApplyOut, "keywords_listing_apply"),
    ],
)
def test_examples_round_trip(model: type[Any], op_id: str) -> None:
    parsed = model.model_validate(SUCCESS_EXAMPLES[op_id])
    assert model.model_validate_json(parsed.model_dump_json()) == parsed


def test_set_out_uses_the_contract_clusters() -> None:
    assert KeywordSetOut.model_fields["clusters"].annotation == list[KeywordCluster]
    out = KeywordsOut.model_validate({"listing_id": str(uuid4()), "keyword_set": None})
    assert out.keyword_set is None


def test_the_new_read_fields_are_optional() -> None:
    """Additive: a body without them (an older server) still reads, as no limit and no answer."""
    out = KeywordsOut.model_validate({"listing_id": str(uuid4())})
    assert (out.scanned_without_keywords, out.search_terms_space) == (False, None)
    assert KeywordsOut.model_json_schema()["required"] == ["listing_id"]


def test_a_bad_skip_reason_is_refused() -> None:
    with pytest.raises(ValidationError):
        KeywordApplyOut.model_validate(
            {
                "listing_id": str(uuid4()),
                "version_id": str(uuid4()),
                "skipped": [{"term": "x", "reason": "nope"}],
            }
        )


@pytest.mark.parametrize("model", [KeywordsOut, KeywordSetOut, KeywordApplyIn, KeywordApplyOut])
def test_schemas_carry_no_float(model: type[Any]) -> None:
    # as served: a demand `trend` is a decimal string, never a float
    assert '"number"' not in json.dumps(model.model_json_schema(mode="serialization"))


def test_a_stored_term_keeps_its_source_and_empty_demand() -> None:
    example = SUCCESS_EXAMPLES["keywords_listing_get"]["keyword_set"]
    term = KeywordSetOut.model_validate(example).clusters[0].terms[0]
    assert term.source == "facts"
    assert (term.volume, term.trend, term.provider, term.fetched_at) == (None, None, None, None)


def test_competitor_brand_is_in_the_vocabulary_but_never_emitted() -> None:
    from typing import get_args

    from app.services.market_data.keywords import merge_terms

    assert "competitor_brand" in get_args(KeywordSkipReason)
    clusters = [{"kind": "primary", "terms": [{"term": "Allen Solly linen", "relevance": "high"}]}]
    merge = merge_terms([], ["allen solly linen"], clusters)
    assert merge.added == ["Allen Solly linen"]  # no guard before competitor sets are stored
