"""The search terms and the backend keywords reach the marketplace as one value, so the 250-byte
limit is on both together: the check, its fix without AI, the places that read the item, and a
stored verdict from before the check read both lists. No database: the job, the reads and the
approve are proved in `tests/integration/test_sent_keywords_api.py`."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import InputError
from app.services import adapter_check, listing_edit, listing_validate, review
from app.services.auto_fix.apply import auto_fix
from app.services.auto_fix.fixers import FixContext
from app.services.auto_fix.policy import ask_kind, route
from app.services.field_requirements import summarise
from app.services.listing_health import fix_checks
from app.services.rules_engine import evaluate
from app.services.rules_engine.text import submitted_keywords
from app.services.rules_loader import LoadedRules
from app.workers import generation
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.listing import CanonicalListing
from tests.rules_engine_builders import listing, rule, ruleset, template

SEARCH, HIDDEN = "keywords.search_terms", "keywords.hidden_terms"
LIMIT = rule(
    {
        "type": "max_length",
        "limit": 250,
        "unit": "bytes",
        "error_code": "BYTE_BUDGET_EXCEEDED",
        "message": "backend keywords longer than {limit} bytes",
    },
    id=uuid.UUID("51400000-0000-0000-0000-00000000c001"),
    field=HIDDEN,
)
RULES = ruleset(LIMIT)
FULL = ErrorCode.BYTE_BUDGET_EXCEEDED


def terms(prefix: str, count: int, size: int = 9) -> list[str]:
    """`count` terms of `size` bytes: joined, `count * (size + 1) - 1` bytes."""
    return [f"{prefix}{i:02d}".ljust(size, "x") for i in range(count)]


def draft(search: list[str], hidden: list[str]) -> CanonicalListing:
    return listing(keywords={"search_terms": search, "hidden_terms": hidden})


def sent(item: CanonicalListing) -> int:
    return len(submitted_keywords(item.keywords).encode())


def full_items(item: CanonicalListing) -> list[ErrorItem]:
    return [e for e in evaluate(item, RULES).blocking if e.error_code is FULL]


def fixed(item: CanonicalListing, *locked: str) -> Any:
    held = {"locked": frozenset(locked)} if locked else {}
    ctx = FixContext(ruleset=RULES, template=None, critical_keys=frozenset(), **held)
    return auto_fix(item, lambda one: evaluate(one, RULES), ctx)


# ---- the check ----


def test_the_live_fault_293_of_250_blocks_with_its_numbers() -> None:
    item = draft([*terms("s", 15), "s" * 13], terms("h", 13))
    assert (sent(item), len(" ".join(item.keywords.hidden_terms))) == (293, 129)
    (found,) = full_items(item)
    assert found.field == HIDDEN and found.rule_id == LIMIT.id
    assert "293 bytes" in found.message and "250" in found.message
    assert found.suggestion is not None and "at least 43 fewer" in found.suggestion


@pytest.mark.parametrize(
    ("search", "hidden", "blocks"),
    [
        ([], [], False),
        (["a" * 124], ["b" * 125], False),  # 124 + a space + 125 = 250
        (["a" * 125], ["b" * 125], True),
        (["a" * 250], [], False),
        (["a" * 251], [], True),  # the search terms alone
        ([], ["b" * 251], True),
        (["a" * 200], ["A" * 200], False),  # a repeat is sent once
        (["\u0915" * 41], ["\u0916" * 42], False),  # 123 + 1 + 126 = 250 bytes, 84 letters
        (["\u0915" * 42], ["\u0916" * 42], True),  # 253 bytes, 85 letters
        # sent as typed: 83 letters of 3 bytes, though NFC would make each 6
        ([], ["\u0958" * 83], False),
        # e + a combining accent is 3 bytes as sent, 2 after NFC
        ([], ["e\u0301" * 84], True),
    ],
)
def test_the_limit_is_on_the_bytes_that_are_sent(
    search: list[str], hidden: list[str], blocks: bool
) -> None:
    item = draft(search, hidden)
    assert (sent(item) > 250) is blocks
    assert len(full_items(item)) == int(blocks)


def test_a_limit_in_characters_still_reads_its_own_list() -> None:
    chars = rule({"type": "max_length", "limit": 20}, field=HIDDEN)
    assert evaluate(draft(["a" * 30], ["b" * 20]), ruleset(chars)).passed


def test_the_field_limit_says_both_lists_count() -> None:
    fields, _attributes = summarise(RULES, None)
    (hidden,) = fields
    assert (hidden.path, hidden.max_bytes) == (HIDDEN, 250)
    assert hidden.rules == ["Counted together with the search terms: both are sent as one value."]


# ---- the fix without AI ----


def test_the_fix_drops_backend_keywords_from_the_end_first() -> None:
    item = draft(terms("s", 13), terms("h", 14))  # 129 + 1 + 139 = 269
    out = fixed(item)
    assert out.report.passed
    assert out.listing.keywords.search_terms == item.keywords.search_terms
    assert out.listing.keywords.hidden_terms == item.keywords.hidden_terms[:-2]
    (record,) = out.records
    assert (record.before_size, record.after_size, record.unit) == (269, 249, "bytes")
    assert record.action_taken == (
        "In the hidden search terms, dropped whole terms from the end, from 269 to 249 bytes "
        "for both lists together, to fit the 250-byte limit."
    )


def test_the_search_terms_give_way_once_the_backend_keywords_are_gone() -> None:
    item = draft(terms("s", 26), terms("h", 1))  # 259 + 1 + 9 = 269
    out = fixed(item)
    assert out.report.passed
    assert out.listing.keywords.hidden_terms == []
    assert out.listing.keywords.search_terms == item.keywords.search_terms[:-1]
    assert "hidden search terms and the search terms" in out.records[0].action_taken


def test_search_terms_alone_over_the_limit_are_fitted() -> None:
    item = draft(terms("s", 27), [])
    out = fixed(item)
    assert out.report.passed and out.listing.keywords.search_terms == terms("s", 25)


@pytest.mark.parametrize("held", [SEARCH, HIDDEN])
def test_a_locked_list_is_never_changed(held: str) -> None:
    item = draft(terms("s", 14), terms("h", 13))  # 269
    out = fixed(item, held)
    name, other = held.split(".")[1], ({SEARCH, HIDDEN} - {held}).pop().split(".")[1]
    assert out.report.passed
    assert getattr(out.listing.keywords, name) == getattr(item.keywords, name)
    assert getattr(out.listing.keywords, other) == getattr(item.keywords, other)[:-2]


def test_both_lists_locked_stays_blocked() -> None:
    item = draft(terms("s", 14), terms("h", 13))
    out = fixed(item, SEARCH, HIDDEN)
    assert (out.listing, out.records) == (item, ()) and not out.report.passed


@pytest.mark.parametrize("count", [13, 30, 50])
def test_any_length_is_fitted_with_whole_terms_from_the_front(count: int) -> None:
    item = draft([*terms("s", 15), "s" * 13], terms("h", count))  # 293 bytes and far more
    out = fixed(item)
    assert out.report.passed
    kept = out.listing.keywords
    assert kept.search_terms == item.keywords.search_terms
    assert kept.hidden_terms == item.keywords.hidden_terms[: len(kept.hidden_terms)]
    assert 240 < sent(out.listing) <= 250  # not one term more than needed is dropped


def test_a_locked_list_over_the_limit_alone_is_left_to_the_seller() -> None:
    item = draft(terms("s", 26), terms("h", 3))  # 259 bytes are the seller's own
    out = fixed(item, SEARCH)
    assert (out.listing, out.records) == (item, ()) and not out.report.passed
    (left,) = out.report.blocking  # no Inbox question opens: the draft shows the problem
    assert ask_kind(route(left, source="rules_engine", critical_keys=frozenset())) is None


# ---- the writing path ----


def _loaded() -> LoadedRules:
    return LoadedRules(ruleset=RULES, template=template())


def test_a_section_rewrite_is_fitted_inside_its_own_fields() -> None:
    item = draft(terms("s", 14), terms("h", 13))
    long_title = item.model_copy(
        update={"content": item.content.model_copy(update={"title": "T" * 300})}
    )

    def run(*scope: str, locked: tuple[str, ...] = ()) -> Any:
        held = generation.held_by_scope(scope, locked)
        return generation.fit(long_title, _loaded(), None, {}, frozenset(), held).listing

    both = run(SEARCH, HIDDEN)
    assert sent(both) <= 250 and both.keywords.search_terms == item.keywords.search_terms
    assert both.content == long_title.content
    one = run(SEARCH)
    assert sent(one) <= 250 and one.keywords.hidden_terms == item.keywords.hidden_terms
    assert run(SEARCH, HIDDEN, locked=(HIDDEN,)).keywords == one.keywords
    assert run("content.title") == long_title


# ---- one fault, one item ----


def _report(*fields: str, source: ErrorSource, code: ErrorCode = FULL) -> ErrorReport:
    items = [
        ErrorItem(
            field=f,
            error_code=code,
            severity=Severity.ERROR,
            message="too long",
            source=source,
            retryable=False,
        )
        for f in fields
    ]
    return ErrorReport(status="failed" if items else "passed", errors=items)


def test_the_stored_definition_does_not_name_the_same_fault_again() -> None:
    engine = _report(HIDDEN, source=ErrorSource.RULES_ENGINE)
    clean = _report(source=ErrorSource.RULES_ENGINE)
    market = _report(SEARCH, HIDDEN, source=ErrorSource.SCHEMA)
    missing = _report("attributes.fit", source=ErrorSource.SCHEMA, code=ErrorCode.MISSING_ATTRIBUTE)
    both = market.model_copy(update={"errors": [*market.errors, *missing.errors]})
    assert adapter_check.without_repeats(both, engine).errors == missing.errors
    # a definition with a lower limit than the rule still refuses on its own
    assert adapter_check.without_repeats(both, clean) == both
    assert adapter_check.without_repeats(None, engine) is None


# ---- a change of the other list ----


def test_a_keyword_apply_that_overfills_the_value_is_refused_on_its_own_field() -> None:
    engine = evaluate(draft(terms("s", 14), terms("h", 13)), RULES)
    with pytest.raises(InputError) as refused:
        listing_edit.refuse_blocking((engine, None), (SEARCH,))
    assert refused.value.field == SEARCH and refused.value.report is not None
    assert [(i.field, i.error_code) for i in refused.value.report.errors] == [(SEARCH, FULL)]
    listing_edit.refuse_blocking((engine, None), ("content.title",))


@pytest.mark.parametrize(("path", "outcome"), [(SEARCH, "failed"), ("content.title", "passed")])
def test_a_health_fix_that_overfills_the_value_is_refused(path: str, outcome: str) -> None:
    engine = evaluate(draft(terms("s", 14), terms("h", 13)), RULES)
    got = fix_checks.deterministic_check(
        engine, [path], critical=(), claim_before=lambda _p: None, claim_after=lambda _p: None
    )
    assert got.outcome == outcome


# ---- a verdict stored before the check read both lists ----


def test_a_stored_pass_is_not_replayed_for_an_overfull_draft() -> None:
    now = evaluate(draft(terms("s", 14), terms("h", 13)), RULES)
    passed = SimpleNamespace(error_report_json={"status": "passed", "errors": []})
    same = SimpleNamespace(error_report_json=now.model_dump(mode="json"))
    assert listing_validate.same_flags(passed, now) is False
    assert listing_validate.same_flags(same, now) is True
    assert listing_validate.same_flags(passed, evaluate(draft(["a"], ["b"]), RULES)) is True


async def test_the_approve_asks_the_limit_again(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(*_: Any, **__: Any) -> LoadedRules:
        return _loaded()

    monkeypatch.setattr(review, "load_rules", load, raising=False)

    async def refusal(item: CanonicalListing, changed: frozenset[str] | None = None) -> Any:
        monkeypatch.setattr(review, "previous_listing", lambda *_: item)
        row = SimpleNamespace(tenant_id=None, marketplace="amazon", category=item.category)
        ctx: Any = SimpleNamespace(uow=None)
        try:
            await review._keywords_gate(ctx, row, None, changed)
        except review.Refused as exc:
            return exc.code, [e.field for e in exc.report.errors]
        return None

    over, fits = draft(terms("s", 14), terms("h", 13)), draft(terms("s", 12), terms("h", 13))
    assert await refusal(over) == (ErrorCode.VALIDATION_FAILED, [HIDDEN])
    assert await refusal(fits) is None
    # a listing brought in: only when the keywords are what its update would send
    assert await refusal(over, frozenset({SEARCH})) is not None
    assert await refusal(over, frozenset({"content.title"})) is None
