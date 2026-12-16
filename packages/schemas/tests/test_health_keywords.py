"""v2-6 (2.14, DOC:399; V2-W2-0047-DESIGN 6.3): the keyword part of the health report,
`HealthReport.keywords`.

Optional and additive under the open 3.0.0: a report without it still validates; a full intel
round-trips byte-stable; each cap and uniqueness rule refuses (guard-must-fail per validator).
Every term is main's `KeywordTerm` (a required `source`, the demand fields) plus `relevance`,
`placements` and `covered`; the stored key names are pinned to those field names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mkos_schemas.health import (
    KEYWORD_DEMAND_FIELDS,
    MAX_CLUSTER_TERMS,
    MAX_KEYWORD_TERM,
    HealthReport,
    KeywordCluster,
    KeywordIntel,
    KeywordIntelTerm,
    keyword_key,
)
from mkos_schemas.marketplace_config import KeywordTerm
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
KINDS = ("primary", "material", "fit", "style", "wrong_intent")


def _report() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
    return raw


def _term(term: str, relevance: str = "high", **extra: Any) -> dict[str, Any]:
    return {"term": term, "source": "facts", "relevance": relevance, **extra}


def _intel() -> dict[str, Any]:
    return {
        "clusters": [
            {
                "kind": "primary",
                "terms": [
                    _term("linen shirt", placements=["title", "backend"], covered=True),
                    _term("men linen shirt", "medium"),
                ],
            },
            {"kind": "material", "terms": [_term("pure linen"), _term("cotton", "low")]},
            {"kind": "fit", "terms": [_term("regular fit")]},
            {"kind": "style", "terms": [_term("कुर्ता शर्ट", "medium")]},
            {"kind": "wrong_intent", "terms": [_term("linen fabric roll", "wrong")]},
        ],
        "coverage": [
            {"kind": "primary", "covered_in": ["title", "backend"]},
            {"kind": "material", "covered_in": []},
        ],
    }


def test_a_report_without_keywords_validates_with_none() -> None:
    raw = _report()
    raw.pop("keywords", None)
    report = HealthReport.model_validate(raw)
    assert report.keywords is None
    assert report.model_dump(mode="json")["keywords"] is None


def test_a_full_intel_round_trips_byte_stable() -> None:
    raw = {**_report(), "keywords": _intel()}
    first = HealthReport.model_validate(raw).model_dump_json()
    again = HealthReport.model_validate_json(first).model_dump_json()
    assert first == again
    intel = HealthReport.model_validate_json(first).keywords
    assert intel is not None
    assert [c.kind for c in intel.clusters] == list(KINDS)
    assert intel.clusters[0].terms[0].placements == ["title", "backend"]


def test_the_shipped_fixture_carries_keywords_null() -> None:
    assert _report()["keywords"] is None


@pytest.mark.parametrize(
    "intel",
    [
        # six clusters (one kind repeated, so the cap fires before uniqueness would)
        {"clusters": [{"kind": k} for k in (*KINDS, "primary")]},
        # a duplicate kind
        {"clusters": [{"kind": "primary"}, {"kind": "primary"}]},
        # coverage of a kind with no cluster
        {"clusters": [{"kind": "primary"}], "coverage": [{"kind": "fit"}]},
        # coverage names a kind twice
        {
            "clusters": [{"kind": "primary"}],
            "coverage": [{"kind": "primary"}, {"kind": "primary"}],
        },
    ],
)
def test_intel_shape_rules_refuse(intel: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        KeywordIntel.model_validate(intel)
    with pytest.raises(ValidationError):
        HealthReport.model_validate({**_report(), "keywords": intel})


def test_a_cluster_holds_at_most_30_terms() -> None:
    terms = [_term(f"term {i}") for i in range(MAX_CLUSTER_TERMS)]
    KeywordCluster.model_validate({"kind": "primary", "terms": terms})
    with pytest.raises(ValidationError):
        KeywordCluster.model_validate({"kind": "primary", "terms": [*terms, _term("one too many")]})


@pytest.mark.parametrize(("a", "b"), [("Linen", "linen"), ("LINEN SHIRT", "linen shirt")])
def test_a_case_folded_duplicate_term_is_refused(a: str, b: str) -> None:
    assert keyword_key(a) == keyword_key(b)
    with pytest.raises(ValidationError, match="duplicate term"):
        KeywordCluster.model_validate({"kind": "primary", "terms": [_term(a), _term(b)]})


@pytest.mark.parametrize(
    "term",
    ["", "   ", "x" * (MAX_KEYWORD_TERM + 1), "lin\x00en", "linen\u202eshirt", "tab\tterm", "\x85"],
)
def test_a_bad_term_is_refused(term: str) -> None:
    with pytest.raises(ValidationError):
        KeywordIntelTerm.model_validate(_term(term))


@pytest.mark.parametrize(
    "term", ["कुर्ता", "\u0915\u094d\u200d\u0937", "linen shirt", "x" * MAX_KEYWORD_TERM]
)
def test_good_terms_pass_and_zwj_stays(term: str) -> None:
    assert KeywordIntelTerm.model_validate(_term(term)).term == term


def test_a_term_is_stripped_and_nfc() -> None:
    decomposed = "  café shirt "
    assert KeywordIntelTerm.model_validate(_term(decomposed)).term == "café shirt"


@pytest.mark.parametrize(
    "term",
    [
        _term("linen", "very_high"),
        _term("linen", placements=["bullet"]),
        _term("linen", placements=["title", "title"]),
        {**_term("linen"), "score": 3},
    ],
)
def test_unknown_vocabulary_or_keys_are_refused(term: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        KeywordIntelTerm.model_validate(term)


def test_the_json_schema_has_the_keyword_part_optional() -> None:
    schema = HealthReport.model_json_schema()
    assert "keywords" in schema["properties"]
    assert "keywords" not in schema.get("required", [])
    defs = schema["$defs"]
    assert set(defs["KeywordIntelTerm"]["properties"]["relevance"]["enum"]) == {
        "high",
        "medium",
        "low",
        "wrong",
    }


def test_a_term_without_a_source_is_refused() -> None:
    raw = _term("linen shirt")
    raw.pop("source")
    with pytest.raises(ValidationError):
        KeywordIntelTerm.model_validate(raw)


def test_an_unknown_source_is_refused() -> None:
    with pytest.raises(ValidationError):
        KeywordIntelTerm.model_validate(_term("linen shirt", source="search_volume_db"))


def test_demand_values_need_their_provider_as_main_keyword_term_says() -> None:
    with pytest.raises(ValidationError, match="provider"):
        KeywordIntelTerm.model_validate(_term("linen shirt", volume=10))


def test_the_intel_term_is_main_keyword_term_plus_the_apply_fields() -> None:
    assert issubclass(KeywordIntelTerm, KeywordTerm)
    base = set(KeywordTerm.model_fields)
    assert base == {"term", "source", *KEYWORD_DEMAND_FIELDS}
    assert set(KeywordIntelTerm.model_fields) == base | {"relevance", "placements", "covered"}


def test_the_stored_key_names_are_the_contract_field_names() -> None:
    """The store hook writes `model_dump(mode="json")` of `KeywordIntel` into
    `listing_keyword_sets`; the read and the apply look the keys up by these names."""
    dumped = KeywordIntel.model_validate(_intel()).model_dump(mode="json")
    assert set(dumped) == {"clusters", "coverage"}
    assert set(dumped["clusters"][0]) == {"kind", "terms"}
    assert set(dumped["clusters"][0]["terms"][0]) == set(KeywordIntelTerm.model_fields)
    assert set(dumped["coverage"][0]) == {"kind", "covered_in"}
    assert all(dumped["clusters"][0]["terms"][0][f] is None for f in KEYWORD_DEMAND_FIELDS)
