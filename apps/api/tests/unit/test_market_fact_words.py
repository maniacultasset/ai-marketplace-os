"""V2 week 2 T11: the search terms a product's own facts give (`fact_words.fact_terms`), and where
`build_query` puts them: after the listing's own search terms, before the category's names."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.adapters.amazon.client import KEYWORD_MAX_LENGTH
from app.core.resolved_facts import Classification, Identity, ProductFacts, ResolvedFact
from app.services.market_data.comparables import build_query
from app.services.market_data.fact_words import fact_terms


def _facts(
    *,
    category: str | None = "tshirts",
    gender: str | None = "men",
    product_type: str | None = None,
    provenance: dict[str, ResolvedFact] | None = None,
    **attributes: Any,
) -> ProductFacts:
    rows = {
        key: (
            value
            if isinstance(value, ResolvedFact)
            else ResolvedFact(key=key, value=value, source="seller")
        )
        for key, value in attributes.items()
    }
    return ProductFacts(
        product_id=uuid.uuid4(),
        sku="SKU-1",
        level="standalone",
        identity=Identity(gender=gender, product_type=product_type),
        classification=Classification(category=category),
        attributes=rows,
        provenance=provenance or {},
    )


def _read_by_ai(key: str, value: str, *, confirmed: bool = False) -> ResolvedFact:
    at = "2026-12-01T00:00:00Z" if confirmed else None
    return ResolvedFact(key=key, value=value, source="ai", confirmed_at=at)


FULL: dict[str, Any] = {"fit": "Oversized", "fabric_type": "Cotton", "color": "Black"}


def test_the_clients_example_product() -> None:
    assert fact_terms(_facts(**FULL)) == ("men oversized cotton t-shirts", "men black t-shirts")


@pytest.mark.parametrize(
    ("facts", "terms"),
    [
        # what is missing is left out
        (_facts(gender=None, **FULL), ("oversized cotton t-shirts", "black t-shirts")),
        (_facts(fabric_type="Cotton"), ("men cotton t-shirts",)),
        # nothing said: a placeholder, a dash, another script
        (_facts(fabric_type="N/A", color="None"), ("men t-shirts",)),
        (_facts(fabric_type="-", color="\u0938\u0942\u0924\u0940"), ("men t-shirts",)),
        (_facts(color="Black"), ("men t-shirts", "men black t-shirts")),
        (_facts(), ("men t-shirts",)),
        # the kind alone names no fact: it would be the bare category name
        (_facts(gender=None), ()),
        (None, ()),
        # the seller's own word for the product comes before the category's name
        (_facts(product_type="tank_tops"), ("men tank tops",)),
        (_facts(category="other_clothing", product_type="Dungarees"), ("men dungarees",)),
        (_facts(category="other_clothing", **FULL), ()),
        (_facts(category=None, **FULL), ()),
        # a comma would split one term in two; shares are no search word
        (_facts(fabric_type="Cotton, Lycra"), ("men cotton lycra t-shirts",)),
        (_facts(fabric_type="95% Cotton, 5% Elastane"), ("men cotton elastane t-shirts",)),
        # our word for the fit; a free sentence is no search word
        (_facts(fit="Slim"), ("men slim fit t-shirts",)),
        (_facts(fit="Model is 6 ft and wears M"), ("men t-shirts",)),
        (_facts(fabric_type="x" * 60, color="y" * 60), ("men t-shirts",)),
        (_facts(color=7, fabric_type=["Cotton"]), ("men t-shirts",)),
    ],
)
def test_terms(facts: ProductFacts | None, terms: tuple[str, ...]) -> None:
    assert fact_terms(facts) == terms


def test_a_value_only_the_ai_read_is_left_out_until_it_is_confirmed() -> None:
    assert fact_terms(_facts(fit=_read_by_ai("fit", "oversized"))) == ("men t-shirts",)
    said = _read_by_ai("fit", "oversized", confirmed=True)
    assert fact_terms(_facts(fit=said)) == ("men oversized t-shirts",)
    guessed = {"gender": _read_by_ai("gender", "men")}
    assert fact_terms(_facts(provenance=guessed, fabric_type="Cotton")) == ("cotton t-shirts",)


@pytest.mark.parametrize(
    "value", ["95% " * 60 + "Cotton", "Cotton" + " " * 300], ids=["shares", "spaces"]
)
def test_a_very_long_value_is_left_out(value: str) -> None:
    """Such a value is no search word, whatever little is left of it once it is cleaned."""
    assert fact_terms(_facts(fabric_type=value)) == ("men t-shirts",)
    assert fact_terms(_facts(product_type=value)) == ("men t-shirts",)


def test_every_term_is_one_the_search_takes() -> None:
    long = _facts(product_type="p" * 64, gender="unisex", fit="relaxed", fabric_type="f" * 30)
    for term in fact_terms(long):
        assert len(term) <= KEYWORD_MAX_LENGTH and "," not in term and term == term.lower()
        assert build_query(None, None, None, facts=(term,)) == (term,)  # taken as it is


def test_where_the_facts_stand_in_the_query() -> None:
    primary = [{"kind": "primary", "terms": [{"term": "t-shirt", "relevance": "high"}]}]
    facts = fact_terms(_facts(**FULL))
    own = ["oversized tee men"]
    assert build_query(primary, own, "Everyday tee", facts=facts) == tuple(own)
    assert build_query(primary, [], "Everyday tee", facts=facts) == facts
    assert build_query(None, None, "Everyday tee", facts=facts) == facts
    # no facts: today's order, unchanged
    assert build_query(primary, [], "Everyday tee") == ("t-shirt",)
    assert build_query(None, [], "Everyday tee", facts=()) == ("Everyday", "tee")
