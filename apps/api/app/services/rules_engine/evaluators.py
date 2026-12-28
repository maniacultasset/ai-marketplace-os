"""Rule evaluators and the engine entry point ``evaluate`` (S14a CODE-PLAN T5-T9).

Evaluated types: max_length, min_length, banned_terms, required_attribute, max_items, min_items,
allowed_values, conditional_required, cross_field, claim_requires_attribute and pattern, plus the
derived template checks (template.py).

Not evaluated: ``image_requirement`` (S17a/S17b, ImageReport) and ``fact_source``/
``fact_backed_attribute``, and every rule field or ``cross_field`` side on ``facts.*``,
``brand.*``, ``variants…``, ``request``, ``file.header``, ``file.row`` (``NOT_LISTING_ROOTS``) or
``listing``: not evaluated: post-v1 (``facts.py`` contract MINOR; no v1 owner) (D2).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, cast

from mkos_schemas.codes import ErrorCode
from mkos_schemas.errors import ErrorReport
from mkos_schemas.jobs import CategoryTemplate
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.rules import (
    AllowedValues,
    BannedTerms,
    ClaimRequiresAttribute,
    ConditionalRequired,
    CrossField,
    MaxItems,
    MaxLength,
    MinItems,
    MinLength,
    Pattern,
    RequiredAttribute,
    Rule,
    RuleSet,
)

from .report import (
    KEYWORDS_MESSAGE,
    KEYWORDS_SUGGESTION,
    Draft,
    RuleSetMismatchError,
    build_report,
    submitted_text,
)
from .template import held_by_variants, template_allowed, template_checks, template_shown
from .text import (
    SlotValue,
    TextMemo,
    compiled_rule_regex,
    condition_holds,
    distinct_spellings,
    find_terms,
    fold,
    is_present,
    iter_slots,
    limits_sent_keywords,
    lookup,
    measure,
    merge_digit_groups,
    scalar_equal,
    sent_keyword_bytes,
    submitted_keywords,
    submitted_keywords_slot,
)


@dataclass(frozen=True)
class Ctx:
    listing: CanonicalListing
    template: CategoryTemplate | None
    product: Mapping[str, object] | None
    account: Mapping[str, object] | None
    memo: TextMemo = field(default_factory=TextMemo)

    def lookup(self, path: str) -> tuple[bool, object]:
        return lookup(self.listing, path, product=self.product, account=self.account)


Evaluator = Callable[[Rule, Ctx], list[Draft]]


def _text(value: object) -> str:
    return submitted_text(value) or ""


def _draft(
    rule: Rule, field: str, raw: object, code: ErrorCode | None = None, /, **ph: str
) -> Draft:
    return Draft(
        field=field,
        code=rule.rule_def.error_code if code is None else code,
        value=raw,
        placeholders=ph,
        rule=rule,
        severity=rule.severity,
    )


# ---- length (T5) ------------------------------------------------------------------------------


def _sent_keywords(rule: Rule, ctx: Ctx) -> list[Draft]:
    """The byte limit of the backend keywords on the value that is sent, both lists together.
    The item stays on the rule's field, whichever list is the long one."""
    keywords, limit = ctx.listing.keywords, cast("MaxLength", rule.rule_def).limit
    size = sent_keyword_bytes(keywords)
    if size <= limit:
        return []
    found = _draft(rule, rule.field, submitted_keywords(keywords))
    message = KEYWORDS_MESSAGE.format(size=size, limit=limit)
    suggestion = KEYWORDS_SUGGESTION.format(limit=limit, over=size - limit)
    return [replace(found, texts=(message, suggestion))]


def _length(rule: Rule, ctx: Ctx) -> list[Draft]:
    if limits_sent_keywords(rule):
        return _sent_keywords(rule, ctx)
    rule_def = cast("MaxLength | MinLength", rule.rule_def)
    out: list[Draft] = []
    for path, value in iter_slots(ctx.listing, rule.field, kind="length"):
        size = measure(value, rule_def.unit)
        too_long = isinstance(rule_def, MaxLength) and size > rule_def.limit
        too_short = isinstance(rule_def, MinLength) and size < rule_def.limit
        if too_long or too_short:
            out.append(_draft(rule, path, value, value=str(size), limit=str(rule_def.limit)))
    return out


# ---- banned terms (T6) and claims (T9) --------------------------------------------------------


def _grouped_hits(
    slots: Sequence[tuple[str, SlotValue]],
    hit: Callable[[str], tuple[str, ...]],
    rule_terms: Sequence[str],
) -> list[tuple[str, str, tuple[str, ...]]]:
    """(path, text, matched terms in rule order) per concrete path; the items of a list
    attribute share one path, so they give one item (D10a)."""
    texts: dict[str, list[str]] = {}
    found: dict[str, set[str]] = {}
    for path, value in slots:
        text = cast("str", value)  # text slots always hold one string
        hits = hit(text)
        if hits:
            texts.setdefault(path, []).append(text)
            found.setdefault(path, set()).update(hits)
    return [
        (path, " ".join(texts[path]), tuple(t for t in rule_terms if t in found[path]))
        for path in texts
    ]


def _banned_terms(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("BannedTerms", rule.rule_def)

    def hit(text: str) -> tuple[str, ...]:
        return find_terms(
            text,
            rule_def.terms,
            match=rule_def.match,
            case_sensitive=rule_def.case_sensitive,
            memo=ctx.memo,
        )

    def joined_hit(text: str) -> tuple[str, ...]:
        # The joining spaces are the seller's break points, so a regex row also reads the
        # value with digit groups merged: a number split at any point is one run of digits.
        if rule_def.match != "regex":
            return hit(text)
        found = set(hit(text)) | set(hit(merge_digit_groups(text)))
        return tuple(t for t in rule_def.terms if t in found)

    slots = iter_slots(ctx.listing, rule.field, kind="text")
    out = [
        _draft(rule, path, text, value=text, term=", ".join(found))
        for path, text, found in _grouped_hits(slots, hit, rule_def.terms)
    ]
    out += _joined_keywords(rule, ctx, out, joined_hit)
    return out


def _joined_keywords(
    rule: Rule,
    ctx: Ctx,
    out: Sequence[Draft],
    hit: Callable[[str], tuple[str, ...]],
    /,
    **ph: str,
) -> list[Draft]:
    """A `*` row also reads the keywords as the adapters send them, one space-joined value, so
    a phrase or number split across terms is caught; reported only when no single term already
    tripped the rule, so a hit is never counted twice. ``ph`` are the placeholders besides
    ``term``."""
    joined = submitted_keywords_slot(ctx.listing) if rule.field == "*" else None
    if joined is None or any(d.field.startswith("keywords.") for d in out):
        return []
    path, text = joined
    found = hit(text)
    if not found:
        return []
    return [_draft(rule, path, text, value=text, term=", ".join(found), **ph)]


def _value_in(value: object, allowed: Sequence[str]) -> bool:
    folded = {fold(a) for a in allowed}
    if isinstance(value, list):
        return all(fold(str(item)) in folded for item in value)
    return fold(str(value)) in folded


def _backs(value: object, any_of: Sequence[str] | None) -> bool:
    if not is_present(value):
        return False
    if any_of is None:
        return True
    wanted = {fold(v) for v in any_of}
    values = value if isinstance(value, list) else [value]
    return any(fold(str(v)) in wanted for v in values)


def _claim(rule: Rule, ctx: Ctx) -> list[Draft]:
    """A claim term needs its attribute on the listing and, when the product's facts are given
    (generation, validate), among those facts too: a listing attribute the model wrote is not
    a fact, so it cannot back a certification or performance claim on its own."""
    rule_def = cast("ClaimRequiresAttribute", rule.rule_def)
    requires = rule_def.requires
    found, value = ctx.lookup(f"attributes.{requires.attribute}")
    supported = found and _backs(value, requires.any_of)
    if supported and ctx.product is not None:
        facts = ctx.product.get("attributes")
        fact = facts.get(requires.attribute) if isinstance(facts, Mapping) else None
        supported = _backs(fact, requires.any_of)
    if supported:
        return []

    def hit(text: str) -> tuple[str, ...]:
        return find_terms(
            text, rule_def.terms, match=rule_def.match, case_sensitive=False, memo=ctx.memo
        )

    slots = iter_slots(ctx.listing, rule.field, kind="text")
    out = [
        _draft(rule, path, text, value=text, term=", ".join(terms), attribute=requires.attribute)
        for path, text, terms in _grouped_hits(slots, hit, rule_def.terms)
    ]
    out += _joined_keywords(rule, ctx, out, hit, attribute=requires.attribute)
    return out


# ---- attributes (T7) --------------------------------------------------------------------------


def _attribute_value(ctx: Ctx, attribute: str) -> tuple[bool, object]:
    found, value = ctx.lookup(f"attributes.{attribute}")
    return found and is_present(value), value


def _not_allowed(rule: Rule, attribute: str, value: object, allowed: Sequence[str]) -> Draft:
    return _draft(
        rule,
        f"attributes.{attribute}",
        value,
        ErrorCode.VALUE_NOT_ALLOWED,
        value=_text(value),
        attribute=attribute,
        allowed_values=", ".join(distinct_spellings(allowed)),
    )


def _required(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("RequiredAttribute", rule.rule_def)
    present, value = _attribute_value(ctx, rule_def.attribute)
    path = f"attributes.{rule_def.attribute}"
    if not present:
        if held_by_variants(ctx.product, rule_def.attribute):
            return []  # a family's main listing: each variant carries its own
        return [_draft(rule, path, None, attribute=rule_def.attribute)]
    allowed = rule_def.allowed_values
    if allowed is not None and not _value_in(value, allowed):
        return [_not_allowed(rule, rule_def.attribute, value, allowed)]
    return []


def _allowed_values(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("AllowedValues", rule.rule_def)
    present, value = _attribute_value(ctx, rule_def.attribute)
    if not present:
        return []
    if rule_def.source == "inline":
        allowed = rule_def.values
        shown = distinct_spellings(allowed or [])
    else:
        allowed = template_allowed(ctx.template, rule_def.attribute)
        shown = template_shown(ctx.template, rule_def.attribute) or []
    if allowed is None or _value_in(value, allowed):
        return []
    return [
        _draft(
            rule,
            f"attributes.{rule_def.attribute}",
            value,
            value=_text(value),
            attribute=rule_def.attribute,
            allowed_values=", ".join(shown),
        )
    ]


def _conditional(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("ConditionalRequired", rule.rule_def)
    holds = all(
        condition_holds(c, ctx.listing, product=ctx.product, account=ctx.account)
        for c in rule_def.when
    )
    present, _value = _attribute_value(ctx, rule_def.attribute)
    if not holds or present:
        return []
    return [_draft(rule, f"attributes.{rule_def.attribute}", None, attribute=rule_def.attribute)]


# ---- items, cross_field and pattern (T8) ------------------------------------------------------


def _count_target(ctx: Ctx, field: str) -> tuple[str, list[object]] | None:
    path = "content.bullets" if field == "content.bullets[*]" else field
    found, value = ctx.lookup(path)
    if not found or not isinstance(value, list):
        return None
    return path, list(value)


def _items(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("MaxItems | MinItems", rule.rule_def)
    target = _count_target(ctx, rule.field)
    if target is None:
        return []
    path, items = target
    count = len(items)
    if isinstance(rule_def, MaxItems):
        folded = [fold(str(i)) for i in items]
        bad = count > rule_def.limit or (rule_def.unique and len(set(folded)) != len(folded))
    else:
        bad = count < rule_def.limit
    if not bad:
        return []
    return [
        _draft(rule, path, [str(i) for i in items], value=str(count), limit=str(rule_def.limit))
    ]


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


_ORDER: Final[Mapping[str, Callable[[float, float], bool]]] = {
    "lte": lambda a, b: a <= b,
    "lt": lambda a, b: a < b,
    "gte": lambda a, b: a >= b,
    "gt": lambda a, b: a > b,
}


def _cross_holds(op: str, left: object, right: object) -> bool:
    """Whether the relation holds; incomparable sides make it fail (fail closed)."""
    if op in _ORDER:
        if not (_is_number(left) and _is_number(right)):
            return False
        return _ORDER[op](left, right)  # type: ignore[arg-type]
    if op in ("eq", "ne"):
        comparable = (
            (_is_number(left) and _is_number(right))
            or (isinstance(left, str) and isinstance(right, str))
            or (isinstance(left, bool) and isinstance(right, bool))
        )
        if not comparable:
            return False
        equal = scalar_equal(left, right)
        return equal if op == "eq" else not equal
    # contains_value_of / not_contains_value_of: a text left, a scalar (non-bool) right.
    if not isinstance(left, str) or not (isinstance(right, str) or _is_number(right)):
        return False
    contains = bool(find_terms(left, [str(right)], match="word", case_sensitive=False))
    return contains if op == "contains_value_of" else not contains


def _cross_field(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("CrossField", rule.rule_def)
    left_found, left = ctx.lookup(rule_def.left)
    right_found, right = ctx.lookup(rule_def.right)
    if not (left_found and is_present(left) and right_found and is_present(right)):
        return []  # a missing side gives no item (D3f)
    if _cross_holds(rule_def.op, left, right):
        return []
    return [_draft(rule, rule_def.left, left, value=_text(left))]


def _pattern_slots(rule: Rule, ctx: Ctx) -> list[tuple[str, str]]:
    slots = [
        (p, v) for p, v in iter_slots(ctx.listing, rule.field, kind="text") if isinstance(v, str)
    ]
    if not slots and rule.field.startswith("attributes."):
        value = ctx.listing.attributes.get(rule.field[len("attributes.") :])
        if _is_number(value):
            slots = [(rule.field, str(value))]
    return slots


BRAND_EXEMPT_PACK: Final = "title_symbols"
"""The pack whose symbols may stay where the product's own brand name holds them."""


def _without_brand(text: str, ctx: Ctx) -> str:
    """``text`` with every whole brand name of the product cut out (any case and spacing). With no
    product or no brand nothing is cut, so a symbol then counts: every check that can block a
    listing passes the product; only the dry runs do not."""
    identity = None if ctx.product is None else ctx.product.get("identity")
    brand = identity.get("brand_name") if isinstance(identity, Mapping) else None
    words = brand.split() if isinstance(brand, str) else []
    if not words:
        return text
    name = r"\s+".join(map(re.escape, words))
    return re.sub(rf"(?<!\w){name}(?!\w)", " ", text, flags=re.IGNORECASE)


def _pattern(rule: Rule, ctx: Ctx) -> list[Draft]:
    rule_def = cast("Pattern", rule.rule_def)
    regex = compiled_rule_regex(rule_def.regex, ignore_case="i" in rule_def.flags)
    out: list[Draft] = []
    for path, text in _pattern_slots(rule, ctx):
        read = _without_brand(text, ctx) if rule_def.pack == BRAND_EXEMPT_PACK else text
        matched = regex.search(read) is not None
        if matched != (rule_def.must == "match"):
            out.append(_draft(rule, path, text, value=text))
    return out


DISPATCH: Final[Mapping[str, Evaluator]] = {
    "max_length": _length,
    "min_length": _length,
    "banned_terms": _banned_terms,
    "required_attribute": _required,
    "max_items": _items,
    "min_items": _items,
    "allowed_values": _allowed_values,
    "conditional_required": _conditional,
    "cross_field": _cross_field,
    "claim_requires_attribute": _claim,
    "pattern": _pattern,
}
NOT_EVALUATED: Final[frozenset[str]] = frozenset(
    {"image_requirement", "fact_source", "fact_backed_attribute"}
)


def _check_scope(
    listing: CanonicalListing, ruleset: RuleSet, template: CategoryTemplate | None
) -> None:
    if listing.marketplace is not ruleset.marketplace or listing.category != ruleset.category:
        raise RuleSetMismatchError("listing marketplace or category differs from the RuleSet")
    for rule in ruleset.rules:
        if rule.marketplace is not ruleset.marketplace:
            raise RuleSetMismatchError(f"rule {rule.id} belongs to another marketplace")
        if rule.category is not None and rule.category != ruleset.category:
            raise RuleSetMismatchError(f"rule {rule.id} belongs to another category")
    if template is not None and (
        template.marketplace is not ruleset.marketplace or template.category != ruleset.category
    ):
        raise RuleSetMismatchError("template marketplace or category differs from the RuleSet")


def collect_drafts(ruleset: RuleSet, ctx: Ctx) -> list[Draft]:
    drafts: list[Draft] = []
    for rule in sorted(ruleset.rules, key=lambda r: str(r.id)):
        if not rule.enabled or rule.rule_def.type in NOT_EVALUATED:
            continue
        drafts.extend(DISPATCH[rule.rule_def.type](rule, ctx))
    return drafts


def evaluate(
    listing: CanonicalListing,
    ruleset: RuleSet,
    *,
    template: CategoryTemplate | None = None,
    product: Mapping[str, object] | None = None,
    account: Mapping[str, object] | None = None,
) -> ErrorReport:
    """Validate ``listing`` against a resolved ``ruleset`` (and the category template).

    Pure and deterministic: the same input always gives the same report. It raises
    ``RuleSetMismatchError`` for a listing, rule or template of another scope, and
    ``UnsafeRuleRegexError`` for a regex it refuses to run (fail closed, never "passed").
    """
    _check_scope(listing, ruleset, template)
    ctx = Ctx(listing=listing, template=template, product=product, account=account)
    drafts = collect_drafts(ruleset, ctx) + template_checks(ctx)
    return build_report(drafts, listing_id=listing.listing_id, marketplace=ruleset.marketplace)
