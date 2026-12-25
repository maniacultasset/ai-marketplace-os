"""v2-5 T8 (AC1, AC16; D11, D22, B10): `plan_fix` picks issues, targets, asks and skips."""

from __future__ import annotations

from typing import Any

from app.services.listing_health.fix_checks import regression_check, rescore_check
from app.services.listing_health.fix_routes import FixPlan, PlannedAsk, PlannedSkip, plan_fix
from app.services.resolution.merge import mergeable
from app.services.sections import covered
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import HealthReport


def _issue(
    key: str,
    *checks: str,
    severity: str = "medium",
    priority: str = "0.5",
    fix: str | None = None,
    effort: int = 1,
    cause: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "issue_key": key,
        "check_ids": list(checks),
        "severity": severity,
        "impact": "0.5",
        "confidence": "0.8",
        "effort": effort,
        "priority": priority,
        "label": "content_quality",
        "recommendation": f"Fix {key}",
    }
    if cause is not None:
        body["root_cause"] = cause
    if fix is not None:
        body["fix"] = {"target": fix}
    return body


def _report(*issues: dict[str, Any]) -> HealthReport:
    return HealthReport.model_validate(
        {
            "listing_ref": {
                "source": "kuinn_draft",
                "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
                "marketplace": "amazon",
                "category": "kurta_sets",
            },
            "engine_version": "e",
            "checks_version": 1,
            "content_quality": {"band": "at_risk", "coverage": "0.5", "confidence": "medium"},
            "compliance_status": {"state": "issues", "coverage": "0.5"},
            "overall": "at_risk",
            "issues": list(issues),
        }
    )


def _plan(
    report: HealthReport,
    keys: list[str] | None = None,
    *,
    locked: tuple[str, ...] = (),
    factual: dict[str, bool] | None = None,
    unbacked: dict[str, str] | None = None,
) -> FixPlan:
    claims = unbacked or {}
    return plan_fix(
        report, keys, locked=locked, factual=factual or {}, unbacked_critical=claims.get
    )


def test_default_selection_is_critical_high_medium() -> None:
    plan = _plan(
        _report(_issue("t:1", "T01", severity="high"), _issue("s:1", "S01", severity="low"))
    )
    assert plan.targets == ("content.title",)
    assert plan.issue_keys == ("t:1",)
    assert plan.skipped == (PlannedSkip("s:1", "below_threshold"),)


def test_low_kept_when_named() -> None:
    plan = _plan(_report(_issue("s:1", "S01", severity="low")), ["s:1"])
    assert plan.targets == ("content.description", "content.bullets")


def _wrong_word(*paths: str, key: str = "wrong_intent_keyword:hoodie") -> HealthReport:
    """K04 found a wrong product's word at `paths`; its issue names the first."""
    evidence = [
        {
            "text": '"hoodie" is a search for a different product.',
            "source_type": "kuinn_draft",
            "field_path": path,
            "finding_key": key,
            "penalised": n == 0,
        }
        for n, path in enumerate(paths)
    ]
    check = {
        "id": "K04",
        "result": "score",
        "score": 50,
        "status": "warn",
        "evidence": evidence,
        "source": "code_judge",
    }
    body = _report(_issue("k04:warn", "K04", fix=paths[0])).model_dump(mode="json")
    body["dimensions"] = [
        {"dimension": "K", "score": "50", "weight": "0.2", "coverage": "1", "checks": [check]}
    ]
    body["content_quality"]["score"] = "50"
    return HealthReport.model_validate(body)


def test_a_wrong_word_is_rewritten_everywhere_it_stands() -> None:
    """With the title alone the word stays in the search terms, and the fix can never pass."""
    plan = _plan(_wrong_word("content.title", "content.bullets[2]", "keywords.search_terms"))
    assert plan.targets == (
        "content.title",
        "content.bullets[2]",
        "keywords.search_terms",
        "keywords.hidden_terms",  # the check reads both lists as one
    )
    assert _plan(_wrong_word("content.title")).targets == ("content.title",)


def test_the_other_places_of_a_wrong_word_keep_their_locks() -> None:
    plan = _plan(
        _wrong_word("content.title", "keywords.search_terms"),
        locked=("keywords.search_terms", "keywords.hidden_terms"),
    )
    assert plan.targets == ("content.title",) and plan.issue_keys == ("k04:warn",)


def test_only_the_wrong_word_finding_adds_fields() -> None:
    report = _wrong_word("content.title", "keywords.search_terms", key="k04:off_product")
    assert _plan(report).targets == ("content.title",)


def test_locked_target_is_skipped() -> None:
    plan = _plan(_report(_issue("t:1", "T01")), locked=("content.title",))
    assert plan.targets == () and plan.skipped == (PlannedSkip("t:1", "locked"),)


def test_factual_attribute_is_asked() -> None:
    plan = _plan(_report(_issue("t:1", "T01", fix="attributes.color")), factual={"color": True})
    assert plan.targets == () and plan.asks == (PlannedAsk("t:1", ("T01",), "color"),)


def test_a_non_factual_attribute_is_a_target() -> None:
    plan = _plan(_report(_issue("t:1", "T01", fix="attributes.color")))
    assert plan.targets == ("attributes.color",)


def test_cap_keeps_ten_by_priority() -> None:
    issues = [
        _issue(f"t:{n:02d}", "T01", fix=f"attributes.k{n:02d}", priority=f"0.{n:02d}")
        for n in range(1, 13)
    ]
    plan = _plan(_report(*issues))
    assert len(plan.targets) == 10
    # priority desc: 12, 11, ... 03 kept; 02 and 01 over the cap
    assert plan.targets[0] == "attributes.k12"
    assert {s.issue_key for s in plan.skipped if s.reason == "over_cap"} == {"t:01", "t:02"}


def test_severity_beats_priority() -> None:
    issues = [
        _issue(f"m:{n:02d}", "T01", fix=f"attributes.m{n:02d}", priority="0.99") for n in range(10)
    ]
    issues.append(_issue("c:1", "T01", fix="attributes.crit", severity="critical", priority="0.01"))
    plan = _plan(_report(*issues))
    assert plan.targets[0] == "attributes.crit"
    assert [s.reason for s in plan.skipped] == ["over_cap"]


def test_ask_with_and_without_a_fact() -> None:
    plan = _plan(_report(_issue("a:1", "A01", fix="attributes.fabric_type"), _issue("a:5", "A05")))
    assert plan.asks == (
        PlannedAsk("a:1", ("A01",), "fabric_type"),
        PlannedAsk("a:5", ("A05",), None),
    )
    assert plan.targets == ()


def test_a_seller_only_identifier_issue_never_starts_a_rewrite() -> None:
    """A missing barcode (A08, and C05 from the marketplace check) is the seller's to fix: no
    rewrite target, so the request opens no job (asked, or not fixable here)."""
    plan = _plan(
        _report(
            _issue("a:8", "A08", fix="facts.identifier"),
            _issue("c:5", "C05"),
            _issue("a:8.c:5", "A08", "C05"),
        )
    )
    assert plan.targets == () and plan.issue_keys == ()
    assert [a.issue_key for a in plan.asks] == ["a:8"]
    assert {s.issue_key: s.reason for s in plan.skipped} == {
        "c:5": "not_fixable",
        "a:8.c:5": "not_fixable",
    }


def _wrong_fact(**over: Any) -> dict[str, Any]:
    """T06 with S07 as engine 0.13.0 reports it: one issue, "Confirm the fact with the seller"."""
    kw = {"severity": "high", "effort": 2, "cause": "wrong_fact", **over}
    return _issue("wrong_fact", "S07", "T06", **kw)


def test_an_issue_the_report_leaves_to_the_seller_is_asked_and_the_rest_is_fixed() -> None:
    """Prod, 24 Dec: "Confirm the fact with the seller, then fix every field that states it" was
    targeted, and its three paid rounds could not pass."""
    wrong = _wrong_fact(severity="critical")
    short = _issue("s01:fail", "S01", severity="high")
    for keys in (None, ["wrong_fact", "s01:fail"]):
        plan = _plan(_report(wrong, short), keys)
        assert plan.issue_keys == ("s01:fail",)
        assert plan.targets == ("content.description", "content.bullets")
        assert plan.asks == (PlannedAsk("wrong_fact", ("S07", "T06"), None),)
        assert plan.skipped == ()


def test_only_seller_issues_leave_nothing_to_write() -> None:
    plan = _plan(_report(_wrong_fact()))
    assert plan.targets == () and plan.issue_keys == ()
    assert [a.issue_key for a in plan.asks] == ["wrong_fact"]


def test_facts_the_copy_leaves_out_are_still_written_in() -> None:
    """S02 with T03: the product holds the facts and the copy does not use them. Engine 0.13.0
    gives every such group effort 2, but there is nothing to ask the seller."""
    plan = _plan(
        _report(_issue("facts_incomplete", "S02", "T03", effort=2, cause="facts_incomplete"))
    )
    assert plan.issue_keys == ("facts_incomplete",)
    assert plan.targets == ("content.description", "content.bullets", "content.title")
    assert plan.asks == ()


def _scored(*issues: dict[str, Any], **scores: int) -> HealthReport:
    body = _report(*issues).model_dump(mode="json")
    body["content_quality"]["score"] = "50"
    body["dimensions"] = [
        {
            "dimension": dim,
            "weight": "25",
            "coverage": "1",
            "checks": [
                {
                    "id": check,
                    "result": "score",
                    "score": score,
                    "status": "pass" if score >= 80 else "warn" if score >= 50 else "fail",
                    "source": "code",
                }
                for check, score in scores.items()
                if check[0] == dim
            ],
        }
        for dim in ("T", "S")
    ]
    return HealthReport.model_validate(body)


def test_the_fixed_issues_pass_the_checks_while_the_asked_one_stays_open() -> None:
    """The checks judge only what the plan targets: the open question neither fails the re-score
    nor counts as a regression. Targeted, as before, it fails the same fix."""
    short = _issue("s01:fail", "S01", severity="high")
    before = _scored(_wrong_fact(), short, T06=0, S01=20, S07=0)
    after = _scored(_wrong_fact(), T06=0, S01=90, S07=0)
    plan = _plan(before)
    paths = ["content.description"]
    assert rescore_check(before, after, plan.issue_keys).outcome == "passed"
    assert regression_check(before, after, plan.issue_keys, paths, plan.targets).outcome == "passed"
    assert rescore_check(before, after, ["wrong_fact", "s01:fail"]).outcome == "failed"


def test_a_rewrite_that_clears_half_of_the_asked_issue_is_kept() -> None:
    """The new description fixes S01 and also drops the claim S07 faulted. The engine then lists
    the title's claim (T06, untouched) on its own key: an old problem, not a new one."""
    short = _issue("s01:fail", "S01", severity="high")
    before = _scored(_wrong_fact(), short, T06=0, S01=20, S07=0)
    after = _scored(_issue("t06:fail", "T06", severity="high"), T06=0, S01=90, S07=100)
    plan = _plan(before)
    paths = ["content.description"]
    assert plan.issue_keys == ("s01:fail",)
    assert rescore_check(before, after, plan.issue_keys).outcome == "passed"
    check = regression_check(before, after, plan.issue_keys, paths, plan.targets)
    assert (check.outcome, check.reasons) == ("passed", [])


def test_a03_only_is_not_fixable() -> None:
    plan = _plan(_report(_issue("a:3", "A03")))
    assert plan.skipped == (PlannedSkip("a:3", "not_fixable"),)


def test_a_fix_field_that_is_not_mergeable_is_not_fixable() -> None:
    plan = _plan(_report(_issue("t:1", "T01", fix="images[0]")))
    assert plan.skipped == (PlannedSkip("t:1", "not_fixable"),)


def test_empty_report_is_an_empty_plan() -> None:
    assert _plan(_report()) == FixPlan((), (), (), ())


def test_unbacked_critical_claim_asks_first_and_keeps_the_bullet() -> None:
    # B10 `[fix-drop-claim]`: a bullet says "cotton", the seller never gave fabric_type
    plan = _plan(
        _report(_issue("s:1", "S02", fix="content.bullets[0]")),
        unbacked={"content.bullets[0]": "fabric_type"},
    )
    assert plan.targets == ()
    assert plan.asks == (PlannedAsk("s:1", ("S02",), "fabric_type"),)


def test_duplicate_targets_counted_once() -> None:
    plan = _plan(_report(_issue("t:1", "T01"), _issue("t:2", "T02")))
    assert plan.targets == ("content.title",)
    assert plan.issue_keys == ("t:1", "t:2")


def test_unicode_issue_keys_are_sorted_stably() -> None:
    plan = _plan(_report(_issue("t:b", "T01"), _issue("t:a", "T02")))
    assert plan.issue_keys == ("t:a", "t:b")


_CHECKS = st.sampled_from(["T01", "S03", "K02", "K06", "A01", "A05", "A03", "C01"])
_FIX = st.one_of(
    st.none(),
    st.sampled_from(
        ["content.title", "content.bullets[1]", "attributes.color", "keywords.search_terms"]
    )
    | st.builds(lambda n: f"attributes.k{n}", st.integers(0, 30)),
)


@settings(max_examples=150, deadline=None)
@given(
    st.lists(
        st.tuples(_CHECKS, st.sampled_from(["critical", "high", "medium", "low"]), _FIX),
        max_size=25,
    ),
    st.lists(st.sampled_from(["content.title", "content.bullets", "attributes.color"]), max_size=3),
)
def test_property_cap_locks_mergeable(
    rows: list[tuple[str, str, str | None]], locked: list[str]
) -> None:
    issues = [
        _issue(f"i:{n}", check, severity=sev, fix=fix) for n, (check, sev, fix) in enumerate(rows)
    ]
    plan = _plan(_report(*issues), locked=tuple(locked))
    assert len(plan.targets) <= 10
    assert len(set(plan.targets)) == len(plan.targets)
    for target in plan.targets:
        assert mergeable(target) and not covered(target, locked)


# ---- fix round 1, F4: the claim vocabulary behind `unbacked_critical` (B10) ----

VOCAB = {"fabric_type": ("Cotton", "Cotton Blend", "Silk")}
TEXTS = {
    "content.bullets": ["Soft cotton fabric, breathable", "Straight fit"],
    "content.bullets[0]": "Soft cotton fabric, breathable",
    "content.title": "Indigo Kurta Set",
    "content.description": "A cottony feel",  # not the word "cotton"
}


def test_a_target_stating_an_unbacked_critical_value_names_its_key() -> None:
    from app.services.listing_health.fix_routes import unbacked_claims

    check = unbacked_claims(TEXTS.get, VOCAB, backed=frozenset())
    assert check("content.bullets") == "fabric_type"
    assert check("content.bullets[0]") == "fabric_type"
    assert check("content.title") is None
    assert check("content.description") is None  # whole words only
    assert check("attributes.color") is None  # no text


def test_a_backed_fact_is_not_a_claim_to_ask_about() -> None:
    from app.services.listing_health.fix_routes import unbacked_claims

    assert (
        unbacked_claims(TEXTS.get, VOCAB, backed=frozenset({"fabric_type"}))("content.bullets")
        is None
    )


def test_a_multi_word_value_matches_as_a_phrase() -> None:
    from app.services.listing_health.fix_routes import unbacked_claims

    texts = {"content.title": "Blend of COTTON-blend yarns"}
    assert unbacked_claims(texts.get, {"k": ("Cotton Blend",)}, frozenset())("content.title") == "k"
    texts = {"content.title": "blend then cotton"}
    assert (
        unbacked_claims(texts.get, {"k": ("Cotton Blend",)}, frozenset())("content.title") is None
    )


def test_the_cotton_bullet_is_asked_first_through_the_vocabulary() -> None:
    """B10 `[fix-drop-claim]` with the real wiring: the bullet is asked as fabric_type, not
    targeted."""
    from app.services.listing_health.fix_routes import unbacked_claims

    report = _report(_issue("s:1", "S02"))
    plan = plan_fix(
        report,
        None,
        locked=(),
        factual={},
        unbacked_critical=unbacked_claims(TEXTS.get, VOCAB, frozenset()),
    )
    assert plan.asks == (PlannedAsk("s:1", ("S02",), "fabric_type"),)
    assert "content.bullets" not in plan.targets


def test_backed_keys_read_columns_and_attributes_from_the_rules_projection() -> None:
    """A critical fact kept in a column (country_of_origin under compliance) is backed as much as
    one in `attributes`; a blank value or an empty list is not."""
    from app.services.listing_health.fix_routes import backed_keys

    product = {
        "compliance": {"country_of_origin": "India", "generic_name": None},
        "commercial": {"hsn_code": ""},
        "attributes": {"fabric_type": "cotton", "lining": [], "gsm": 180},
    }
    assert backed_keys(product) == frozenset({"country_of_origin", "fabric_type", "gsm"})


def test_a_column_fact_stated_in_the_title_is_not_asked() -> None:
    from app.services.listing_health.fix_routes import backed_keys, unbacked_claims

    texts = {"content.title": "Kurta Set, Made in India"}
    vocab = {"country_of_origin": ("India", "China")}
    backed = backed_keys({"compliance": {"country_of_origin": "India"}})
    assert unbacked_claims(texts.get, vocab, backed)("content.title") is None
    assert unbacked_claims(texts.get, vocab, frozenset())("content.title") == "country_of_origin"


# ---- fix round 2: B10 claims on a real apparel product (sizes, country codes) ----

_SEED = (
    __import__("pathlib").Path(__file__).resolve().parents[2]
    / "app"
    / "db"
    / "seed_data"
    / "platform_templates.json"
)
_CRITICAL = ("country_of_origin", "fabric_type", "size")


def _seed_vocabulary() -> dict[str, tuple[str, ...]]:
    """Every allowed value the seed templates give a critical key (the vocabulary `_claims`
    builds per category, merged over all seed categories)."""
    import json

    out: dict[str, set[str]] = {key: set() for key in _CRITICAL}
    for row in json.loads(_SEED.read_text(encoding="utf-8")):
        for key, spec in row["template"]["specs"].items():
            if key in out:
                out[key] |= {str(v) for v in spec.get("allowed_values") or ()}
    assert all(out.values()), out  # the seed still carries the short values this guards
    return {key: tuple(sorted(values)) for key, values in out.items()}


def _projection(**cells: Any) -> dict[str, Any]:
    """The real Rules Engine projection of a product (`for_rules`), not a hand-built dict."""
    import uuid

    from app.core.resolved_facts import ProductFacts, for_rules

    return for_rules(
        ProductFacts.model_validate(
            {"product_id": uuid.uuid4(), "sku": "KU-1", "level": "variant", **cells}
        )
    )


def test_a_variant_cell_backs_its_dictionary_keys_size_and_color() -> None:
    """The variant's size and colour are projected as `size_key`/`colour_key`; they back the
    dictionary keys `size`/`color`, so a stated size on a fully specified variant is not asked."""
    from app.services.listing_health.fix_routes import backed_keys, unbacked_claims

    backed = backed_keys(_projection(size_key="M", colour_key="navy"))
    assert {"size", "color"} <= backed
    texts = {"content.title": "Kuinn Slim Fit Shirt, Size M"}
    assert unbacked_claims(texts.get, _seed_vocabulary(), backed)("content.title") is None
    bare = backed_keys(_projection())
    assert "size" not in bare and "color" not in bare
    assert unbacked_claims(texts.get, _seed_vocabulary(), bare)("content.title") == "size"


def test_short_sizes_and_country_codes_need_a_claim_cue() -> None:
    """A vocabulary value of two characters or fewer, or a bare number, is a claim only right
    after a cue (the key's own words, or "made in"): "Men's" is not size S, "in"/"it"/"us" are not
    country codes, "Pack of 30" is not waist 30."""
    from app.services.listing_health.fix_routes import unbacked_claims

    texts = {
        "content.title": "Kuinn Men's Slim Fit Shirt",
        "content.title[caps]": "KUINN MEN'S SLIM FIT SHIRT",
        "content.bullets": ["Fits us well, step in it", "Pack of 30 buttons"],
        "content.size": "Size: M",
        "content.origin": "Made in IN",
        "content.origin2": "Country of origin: IT",
        "content.long": "Kuinn shirt in XXL",
    }
    check = unbacked_claims(texts.get, _seed_vocabulary(), frozenset())
    assert check("content.title") is None
    assert check("content.title[caps]") is None
    assert check("content.bullets") is None
    assert check("content.size") == "size"
    assert check("content.origin") == "country_of_origin"
    assert check("content.origin2") == "country_of_origin"
    assert check("content.long") == "size"  # a longer value still matches bare


def test_a_field_label_is_not_a_value() -> None:
    """'Net' is a fabric, but "Net Quantity" names the critical field net_quantity: no claim."""
    from app.services.listing_health.fix_routes import unbacked_claims

    texts = {"content.bullets": ["Net Quantity: 1 N"], "content.title": "Kuinn Net Saree"}
    check = unbacked_claims(
        texts.get, _seed_vocabulary(), frozenset(), fields=(*_CRITICAL, "net_quantity")
    )
    assert check("content.bullets") is None
    assert check("content.title") == "fabric_type"


def test_a_mens_title_on_a_full_variant_is_rewritten_not_asked() -> None:
    """The verifier's case end to end: a "Men's" title on a variant with every fact backed is a
    fix target, not a size question."""
    from app.services.listing_health.fix_routes import backed_keys, unbacked_claims

    texts = {"content.title": "Kuinn Men's Slim Fit Shirt"}
    backed = backed_keys(
        _projection(
            size_key="M",
            compliance={"country_of_origin": "IN"},
            attributes={},
        )
    )
    plan = plan_fix(
        _report(_issue("t:1", "T01")),
        None,
        locked=(),
        factual={},
        unbacked_critical=unbacked_claims(texts.get, _seed_vocabulary(), backed),
    )
    assert "content.title" in plan.targets
    assert plan.asks == ()
    # a style with no size or origin yet: "Men's" and "in it" still state neither
    texts = {"content.title": "Kuinn Men's Slim Fit Shirt, room to move in it"}
    plan = plan_fix(
        _report(_issue("t:1", "T01")),
        None,
        locked=(),
        factual={},
        unbacked_critical=unbacked_claims(
            texts.get, _seed_vocabulary(), backed_keys(_projection(level="style"))
        ),
    )
    assert "content.title" in plan.targets
    assert plan.asks == ()
