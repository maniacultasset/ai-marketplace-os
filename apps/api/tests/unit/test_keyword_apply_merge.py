"""v2-6 (Week 2; AC11; D15): `merge_terms`, pure. Each skip reason; the cap at 50; case-folded
dedupe and the set's stored spelling; Devanagari; a wrong-intent term is never applied; a
property: the output keeps every current term, adds only unique applied terms of the set and
never passes 50. (The competitor-brand guard returns with the competitor step, v2-6 PR-2.)"""

from __future__ import annotations

from typing import Any, get_args

import pytest
from app.api.v1.schemas.market import KeywordSkipReason
from app.services.market_data import keywords
from app.services.market_data.keywords import MAX_SEARCH_TERMS, merge_terms, set_terms
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import keyword_key
from mkos_schemas.listing import ListingKeywords

CLUSTERS: list[dict[str, Any]] = [
    {
        "kind": "primary",
        "terms": [
            {"term": "linen shirt", "relevance": "high"},
            {"term": "summer shirt", "relevance": "medium"},
            {"term": "cheap shirt", "relevance": "low"},
        ],
    },
    {"kind": "material", "terms": [{"term": "शुद्ध लिनन", "relevance": "high"}]},
    {"kind": "wrong_intent", "terms": [{"term": "linen fabric roll", "relevance": "wrong"}]},
]


def _reasons(merge: keywords.Merge) -> dict[str, str]:
    return {s.term: s.reason for s in merge.skipped}


def test_skip_reasons_match_the_api_vocabulary() -> None:
    assert set(get_args(keywords.SkipReason)) == set(get_args(KeywordSkipReason))
    assert ListingKeywords.model_fields["search_terms"].metadata[0].max_length == MAX_SEARCH_TERMS


def test_each_skip_reason() -> None:
    merge = merge_terms(
        ["Linen Shirt"],
        ["linen shirt", "kurta", "cheap shirt", "linen fabric roll", "summer shirt"],
        CLUSTERS,
    )
    assert merge.added == ["summer shirt"]
    assert _reasons(merge) == {
        "linen shirt": "already_present",
        "kurta": "not_in_set",
        "cheap shirt": "low_relevance",
        "linen fabric roll": "low_relevance",
    }
    assert merge.terms == ["Linen Shirt", "summer shirt"]


def test_48_present_and_5_requested_adds_2_and_caps_3() -> None:
    current = [f"term {n}" for n in range(48)]
    clusters = [
        {"kind": "primary", "terms": [{"term": f"new {n}", "relevance": "high"} for n in range(5)]}
    ]
    merge = merge_terms(current, [f"new {n}" for n in range(5)], clusters)
    assert merge.added == ["new 0", "new 1"]
    assert [s.reason for s in merge.skipped] == ["cap", "cap", "cap"]
    assert len(merge.terms) == MAX_SEARCH_TERMS


def test_the_sets_spelling_is_added_never_the_requests() -> None:
    merge = merge_terms([], ["LINEN SHIRT", "  Summer Shirt "], CLUSTERS)
    assert merge.added == ["linen shirt", "summer shirt"]


def test_a_repeated_request_term_is_added_once() -> None:
    merge = merge_terms([], ["linen shirt", "Linen shirt"], CLUSTERS)
    assert merge.added == ["linen shirt"]
    assert _reasons(merge) == {"Linen shirt": "already_present"}


def test_devanagari_terms_merge() -> None:
    merge = merge_terms([], ["शुद्ध लिनन"], CLUSTERS)
    assert merge.added == ["शुद्ध लिनन"]


def test_a_wrong_copy_of_a_term_blocks_it() -> None:
    clusters = [
        {"kind": "primary", "terms": [{"term": "linen", "relevance": "high"}]},
        {"kind": "wrong_intent", "terms": [{"term": "Linen", "relevance": "wrong"}]},
    ]
    assert set_terms(clusters)[keyword_key("linen")] == ("linen", "wrong")
    assert _reasons(merge_terms([], ["linen"], clusters)) == {"linen": "low_relevance"}


def test_a_wrong_intent_term_is_never_applied_whatever_its_relevance() -> None:
    """Guard-must-fail: without the cluster-kind rule a `high` term of a `wrong_intent` cluster
    is added, and its copy in a later cluster is added too."""
    clusters = [
        {"kind": "wrong_intent", "terms": [{"term": "linen fabric roll", "relevance": "high"}]},
        {"kind": "primary", "terms": [{"term": "Linen Fabric Roll", "relevance": "high"}]},
        {"kind": "wrong_intent", "terms": [{"term": "linen curtain", "relevance": "medium"}]},
    ]
    found = set_terms(clusters)
    assert found[keyword_key("linen fabric roll")] == ("linen fabric roll", "wrong")
    assert found[keyword_key("linen curtain")] == ("linen curtain", "wrong")
    merge = merge_terms([], ["linen fabric roll", "linen curtain"], clusters)
    assert merge.added == []
    assert _reasons(merge) == {
        "linen fabric roll": "low_relevance",
        "linen curtain": "low_relevance",
    }


def test_malformed_stored_clusters_are_ignored() -> None:
    assert set_terms([None, {"terms": None}, {"terms": [None, {"term": 3}]}]) == {}


TERM = st.text(alphabet="abcdeकखग ", min_size=1, max_size=8).filter(lambda t: t.strip() != "")


@settings(max_examples=200, deadline=None)
@given(
    current=st.lists(TERM, max_size=55),
    in_set=st.lists(st.tuples(TERM, st.sampled_from(["high", "medium", "low", "wrong"]))),
    requested=st.lists(TERM, max_size=20),
)
def test_property_merge_keeps_current_and_respects_the_cap(
    current: list[str], in_set: list[tuple[str, str]], requested: list[str]
) -> None:
    clusters = [{"kind": "primary", "terms": [{"term": t, "relevance": r} for t, r in in_set]}]
    merge = merge_terms(current, requested + [t for t, _ in in_set][:3], clusters)
    assert merge.terms[: len(current)] == current  # every current term kept, in order
    assert merge.terms[len(current) :] == merge.added
    added_keys = [keyword_key(t) for t in merge.added]
    assert len(added_keys) == len(set(added_keys))
    assert set(added_keys).isdisjoint({keyword_key(t) for t in current})
    applied = {k for k, (_, r) in set_terms(clusters).items() if r in ("high", "medium")}
    assert set(added_keys) <= applied
    assert len(merge.terms) <= max(MAX_SEARCH_TERMS, len(current))
    assert len(merge.added) + len(merge.skipped) == len(requested) + len(in_set[:3])


@pytest.mark.parametrize("term", ["", "   "])
def test_a_blank_request_term_is_never_added(term: str) -> None:
    assert merge_terms([], [term], CLUSTERS).added == []
