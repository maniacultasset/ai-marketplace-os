"""The Amazon.in text rules read on 28 December 2026, as the seed file holds them: the 75-character
title target beside the 200 limit, the title symbols, the bullet claims, refund promises and emojis,
and Amazon product numbers in the search terms. Every Amazon RuleSet carries the same seven rows.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.resolved_facts import Identity, ProductFacts, for_rules
from app.services.rules_engine import RuleRow, evaluate, resolve_ruleset
from mkos_schemas.enums import Severity
from mkos_schemas.rules import MaxLength, Rule, RuleSet
from pydantic import TypeAdapter
from tests.rules_engine_builders import FIXTURES, LOADED_AT, listing

SETS = TypeAdapter(list[RuleSet]).validate_json((FIXTURES / "rules.seed.json").read_bytes())
AMAZON = tuple(s.category for s in SETS if s.marketplace.value == "amazon")
PACKS = {
    "title_target": 1,
    "title_symbols": 1,
    "bullet_claims": 1,
    "bullet_refund": 1,
    "bullet_emoji": 1,
    "search_asin": 2,
}
KURTA = "ethnic_wear_kurta_sets"


def resolved(category: str = KURTA) -> RuleSet:
    (seed,) = [s for s in SETS if (s.marketplace.value, s.category) == ("amazon", category)]
    rows = [RuleRow(one, revision=i + 1) for i, one in enumerate(seed.rules)]
    return resolve_ruleset(
        rows, marketplace=seed.marketplace, category=category, tenant_id=None, loaded_at=LOADED_AT
    )


def packs(rule_set: RuleSet) -> list[Rule]:
    return [r for r in rule_set.rules if r.rule_def.pack in PACKS]


def hits(
    *, category: str = KURTA, brand: str | None = "Test Brand", **over: Any
) -> set[tuple[str, str, str]]:
    """(field, pack, severity) of what the new rows find."""
    rule_set = resolved(category)
    by_id = {r.id: r.rule_def.pack for r in packs(rule_set)}
    product = None if brand is None else {"identity": {"brand_name": brand}, "attributes": {}}
    report = evaluate(listing(category=category, **over), rule_set, product=product)
    return {
        (e.field, by_id[e.rule_id], e.severity.value)
        for e in report.errors
        if e.rule_id is not None and e.rule_id in by_id
    }


def title(text: str, **over: Any) -> set[tuple[str, str, str]]:
    return hits(content={"title": text}, **over)


def bullet(text: str, **over: Any) -> set[tuple[str, str, str]]:
    return hits(content={"bullets": [text]}, **over)


@pytest.mark.parametrize("category", AMAZON)
def test_every_amazon_ruleset_carries_the_seven_rows_with_their_source(category: str) -> None:
    rows = packs(resolved(category))
    found: dict[str, int] = {}
    for row in rows:
        found[row.rule_def.pack] = found.get(row.rule_def.pack, 0) + 1
        source = row.rule_def.policy_ref
        assert source is not None and source.url and source.retrieved_on and source.section
        assert source.url.startswith("https://sellercentral.amazon.")
        assert "store" in source.section  # the store the page was read for
        assert row.rule_def.suggestion
    assert found == PACKS


def test_no_other_marketplace_carries_them() -> None:
    assert not [r for s in SETS if s.marketplace.value != "amazon" for r in packs(s)]


@pytest.mark.parametrize("category", AMAZON)
def test_the_title_target_warns_above_75_and_the_error_stays_above_200(category: str) -> None:
    assert title("a" * 75, category=category) == set()
    assert title("a" * 76, category=category) == {("content.title", "title_target", "warning")}
    for size, failed in ((76, False), (200, False), (201, True)):
        report = evaluate(
            listing(category=category, content={"title": "a" * size}), resolved(category)
        )
        long = [e for e in report.errors if e.field == "content.title"]
        assert any(e.severity is Severity.ERROR for e in long) is failed, size


@pytest.mark.parametrize("category", AMAZON)
def test_the_writer_reads_75_last_and_smallest(category: str) -> None:
    """The writer's prompt keeps the last `max_length` row of a field and its checks the smallest,
    whatever the severity, so the resolved order must end with the target."""
    limits = [
        r.rule_def.limit
        for r in resolved(category).rules
        if r.field == "content.title" and isinstance(r.rule_def, MaxLength)
    ]
    assert limits == [200, 75]


@pytest.mark.parametrize("symbol", list("!$?_{}^¬¦"))
def test_a_title_symbol_is_an_error_unless_the_brand_holds_it(symbol: str) -> None:
    found = {("content.title", "title_symbols", "error")}
    brand = f"Wow{symbol}Wear"
    assert title(f"Cotton kurta {symbol} for women") == found
    assert title(f"{brand} cotton kurta for women", brand=brand) == set()
    assert title(f"{brand.upper()} cotton kurta for women", brand=brand) == set()
    assert title(f"{brand} cotton kurta {symbol} for women", brand=brand) == found


def test_the_brand_is_read_where_a_draft_check_gives_it() -> None:
    """`for_rules` is the product every check that can block a listing passes."""
    facts = ProductFacts(
        product_id=uuid.uuid4(), sku="S", level="standalone", identity=Identity(brand_name="Wow!")
    )
    rule_set = resolved(KURTA)
    (symbols,) = [r for r in rule_set.rules if r.rule_def.pack == "title_symbols"]

    def refused(text: str) -> bool:
        report = evaluate(listing(content={"title": text}), rule_set, product=for_rules(facts))
        return symbols.id in {e.rule_id for e in report.errors}

    assert not refused("Wow! cotton kurta for women")
    assert refused("Wow! cotton kurta for women!")


@pytest.mark.parametrize("brand", [None, "", "Test Brand"])
def test_a_symbol_with_no_brand_to_hold_it_is_an_error(brand: str | None) -> None:
    assert title("Cotton kurta! for women", brand=brand) == {
        ("content.title", "title_symbols", "error")
    }


def test_ordinary_title_signs_and_symbols_elsewhere_pass() -> None:
    assert (
        title("Women's Cotton Kurta & Pant Set - Blue, 3/4 Sleeve (Pack of 2) 100% 50.5") == set()
    )
    assert bullet("Machine wash cold; dries fast! Soft $ ? _") == set()


@pytest.mark.parametrize(
    "words",
    [
        "eco-friendly",
        "Eco friendly",
        "ecofriendly",
        "environmentally friendly",
        "environment-friendly",
        "ecologically friendly",
        "100% all-natural",
        "all natural",
        "anti-bacterial",
        "antibacterial",
        "anti bacterial",
        "Anti-Microbial",
        "antimicrobial",
    ],
)
def test_eco_and_germ_words_fail_in_a_bullet_even_with_a_certificate(words: str) -> None:
    backed = {
        "color": "black",
        "fabric_type": "cotton",
        "certifications": ["GOTS"],
        "performance_claims": ["anti-bacterial"],
    }
    text = f"Soft cotton with {words} finish"
    found = {("content.bullets[0]", "bullet_claims", "error")}
    assert bullet(text, attributes=backed) == found
    assert hits(content={"description": text}, attributes=backed) == set()


@pytest.mark.parametrize("text", ["Naturally soft cotton", "Overall natural look", "Friendly fit"])
def test_ordinary_words_near_the_claims_pass(text: str) -> None:
    assert bullet(text) == set()


@pytest.mark.parametrize(
    "words", ["money back", "Money-back", "moneyback", "full refund", "refund guarantee"]
)
def test_a_refund_promise_fails_in_a_bullet(words: str) -> None:
    assert bullet(f"Not happy? {words} in 30 days") == {
        ("content.bullets[0]", "bullet_refund", "error")
    }


@pytest.mark.parametrize("sign", [*"☺☹✅❌✔❤⭐🔥👕🇮🥻", "1\ufe0f\u20e3"])
def test_an_emoji_fails_in_a_bullet(sign: str) -> None:
    assert bullet(f"{sign} Soft cotton") == {("content.bullets[0]", "bullet_emoji", "error")}
    assert hits(content={"description": f"{sign} Soft cotton"}) == set()


@pytest.mark.parametrize(
    "text",
    [
        "Wash at 50°C, #1 size 10*12",
        "Lycra™ Dri® © 2026",
        "Front → back",
        "• Soft ✓ light ★ airy ▪ cool",
        "मुलायम सूती कुर्ता ₹ “soft” 3½",
    ],
)
def test_ordinary_signs_in_a_bullet_pass(text: str) -> None:
    assert bullet(text) == set()


@pytest.mark.parametrize("field", ["search_terms", "hidden_terms"])
def test_an_amazon_product_number_fails_in_either_keyword_list(field: str) -> None:
    found = {(f"keywords.{field}[1]", "search_asin", "error")}
    assert hits(keywords={field: ["cotton kurta", "B0ABCD1234"]}) == found
    assert hits(keywords={field: ["cotton kurta", "like b0abcd1234 kurta"]}) == found
    ordinary = ["boxy tee", "b0abcd12345", "xb0abcd1234", "8901234567890", "b01 kurta"]
    assert hits(keywords={field: ordinary}) == set()
    assert hits(content={"description": "Style B0ABCD1234"}) == set()
