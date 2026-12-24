"""Template checks derived from the category template (DATABASE.md:526; CODE-PLAN T10).

Required keys (``required_attributes`` plus specs with ``requirement="required"``) missing give
``MISSING_ATTRIBUTE``; conditional keys missing while every ``when`` condition holds give
``MISSING_ATTRIBUTE`` (a conditional spec with no ``when`` is never required); an ``enum`` spec
value outside ``allowed_values`` and the ``value_map`` keys (either alone is the vocabulary:
DATABASE.md:526 "enum not mappable") gives ``VALUE_NOT_ALLOWED``. Items
carry ``rule_id`` None, error severity, and come in sorted key order.

Client feedback item 10: a ``recommended_attributes`` key that is neither required nor
conditional and is missing gives ``MISSING_ATTRIBUTE`` at **warning** severity, the one template
warning (``is_recommendation``). It never blocks: the status, issue and question paths skip it,
and the pipeline never sees it (``without_recommendations``), so nothing is filled without a fact.

A variant family's main listing holds no value of its own for the keys the family varies on
(``color``, ``size``): each variant carries its own and the marketplace gets it there. Such a key is
missing only when a variant lacks it (``_held_by_variants``). A caller that gives no product gets no
such help: the scan of a live listing (``listing_health.inputs.rules_view``) is one, so the main
listing of a live family still reads as missing its colour there.

``requirement_levels`` names the level of every template key: ``required``, ``conditional``,
``recommended`` (an optional key the template recommends), ``optional`` or ``unsupported``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.jobs import CategoryTemplate

from .report import Draft
from .text import condition_holds, distinct_spellings, fold, is_present, spelling_key

if TYPE_CHECKING:
    from .evaluators import Ctx


def _present(ctx: Ctx, key: str) -> tuple[bool, object]:
    found, value = ctx.lookup(f"attributes.{key}")
    return found and is_present(value), value


# the attribute key of each variation axis -> its name in the product's family cells (`for_rules`)
_AXIS_CELLS: Final[Mapping[str, str]] = {"color": "colour_key", "size": "size_key"}


def _held_by_variants(ctx: Ctx, key: str) -> bool:
    """Whether the product is a family that varies on ``key`` and every variant it sells holds a
    value for it. The cells are the family's available ones, and the database keeps every live
    variant in exactly one of them (0004 ``variant_matrix_guard``). No product, no cells, a cell
    without its variant or its value: False, so the key is still reported missing."""
    product = ctx.product or {}
    family = product.get("family")
    if product.get("level") != "style" or not isinstance(family, Mapping):
        return False
    if key not in _AXIS_CELLS or key not in str(family.get("theme")).split("_"):
        return False  # the themes are size, color and size_color
    cells = family.get("cells")
    if not isinstance(cells, list) or not cells:
        return False
    return all(
        isinstance(cell, Mapping)
        and is_present(cell.get(_AXIS_CELLS[key]))
        and cell.get("variant_product_id") is not None
        for cell in cells
    )


def _given(ctx: Ctx, key: str) -> bool:
    return _present(ctx, key)[0] or _held_by_variants(ctx, key)


RequirementLevel = Literal["required", "conditional", "recommended", "optional", "unsupported"]


def _missing(key: str, severity: Severity = Severity.ERROR) -> Draft:
    return Draft(
        f"attributes.{key}", ErrorCode.MISSING_ATTRIBUTE, None, {"attribute": key}, None, severity
    )


def _required_keys(template: CategoryTemplate) -> set[str]:
    keys = set(template.required_attributes)
    return keys | {k for k, s in template.specs.items() if s.requirement == "required"}


def _conditional_keys(template: CategoryTemplate) -> set[str]:
    keys = set(template.conditional_attributes)
    return keys | {k for k, s in template.specs.items() if s.requirement == "conditional"}


def _unsupported_keys(template: CategoryTemplate) -> set[str]:
    keys = set(template.unsupported_attributes)
    return keys | {k for k, s in template.specs.items() if s.requirement == "unsupported"}


def requirement_levels(template: CategoryTemplate) -> dict[str, RequirementLevel]:
    """The level of every key the template names, in sorted key order (module docstring)."""
    required = _required_keys(template)
    conditional = _conditional_keys(template) - required
    unsupported = _unsupported_keys(template)
    recommended = set(template.recommended_attributes)
    keys = {*template.optional_attributes, *template.specs, *required, *conditional}
    keys |= unsupported | recommended
    levels: dict[str, RequirementLevel] = {}
    for key in sorted(keys):
        if key in required:
            levels[key] = "required"
        elif key in conditional:
            levels[key] = "conditional"
        elif key in unsupported:
            levels[key] = "unsupported"
        elif key in recommended:
            levels[key] = "recommended"
        else:
            levels[key] = "optional"
    return levels


def is_recommendation(item: ErrorItem) -> bool:
    """A missing recommended attribute: the template's own (no rule) warning MISSING_ATTRIBUTE."""
    return (
        item.error_code is ErrorCode.MISSING_ATTRIBUTE
        and item.severity is Severity.WARNING
        and item.rule_id is None
        and item.source is ErrorSource.RULES_ENGINE
    )


def warning_count(report: ErrorReport) -> int:
    """The warnings that need a look: the non-blocking items minus the recommendations, so a
    validation run never counts a missing recommended attribute as a warning (item 10)."""
    return sum(
        1
        for item in report.errors
        if item.severity is not Severity.ERROR and not is_recommendation(item)
    )


def without_recommendations(report: ErrorReport) -> ErrorReport:
    """The report minus its recommendations; the status is unchanged (they never block)."""
    kept = [item for item in report.errors if not is_recommendation(item)]
    if len(kept) == len(report.errors):
        return report
    return report.model_copy(update={"errors": kept})


def template_allowed(template: CategoryTemplate | None, attribute: str) -> list[str] | None:
    """``allowed_values`` plus the ``value_map`` keys of the template spec, or None (no check)."""
    if template is None or attribute not in template.specs:
        return None
    spec = template.specs[attribute]
    if spec.allowed_values is None and not spec.value_map:
        return None
    return [*(spec.allowed_values or []), *sorted(spec.value_map)]


def template_shown(template: CategoryTemplate | None, attribute: str) -> list[str] | None:
    """B17: the accepted values a seller reads, each once in the marketplace's own spelling: the
    ``allowed_values`` without case or spacing repeats (a ``value_map`` key is an alias of one of
    them, never a value of its own); with no ``allowed_values``, the ``value_map`` keys. None when
    `template_allowed` is None."""
    accepted = template_allowed(template, attribute)
    if accepted is None or template is None:
        return None
    spec = template.specs[attribute]
    return distinct_spellings(spec.allowed_values or sorted(spec.value_map))


def template_spellings(
    template: CategoryTemplate | None, attribute: str
) -> list[tuple[str, str]] | None:
    """B17: each spelling the check accepts paired with the value it stands for, in the
    marketplace's spelling: an allowed value with its first spelling (case repeats are one value),
    a ``value_map`` key with its target (in the allowed value's casing when it is one). With no
    ``allowed_values`` each key stands for itself (the check accepts only the keys)."""
    if template_allowed(template, attribute) is None or template is None:
        return None
    spec = template.specs[attribute]
    allowed = spec.allowed_values or []
    if not allowed:  # the keys alone are the vocabulary: each is its own value
        return [(k, k) for k in sorted(spec.value_map)]
    own = {spelling_key(v): v for v in reversed(allowed)}  # the first spelling wins
    pairs = [(v, own[spelling_key(v)]) for v in allowed]
    pairs += [(k, own.get(spelling_key(t), t)) for k, t in sorted(spec.value_map.items())]
    return pairs


def template_checks(ctx: Ctx) -> list[Draft]:
    template = ctx.template
    if template is None:
        return []
    specs = template.specs
    drafts: list[Draft] = []
    required = _required_keys(template)
    for key in sorted(required):
        if not _given(ctx, key):
            drafts.append(_missing(key))
    conditional = _conditional_keys(template)
    for key in sorted(conditional - required):
        when = specs[key].when if key in specs else []
        holds = bool(when) and all(
            condition_holds(c, ctx.listing, product=ctx.product, account=ctx.account) for c in when
        )
        if holds and not _given(ctx, key):
            drafts.append(_missing(key))
    recommended = set(template.recommended_attributes) - required - conditional
    recommended -= _unsupported_keys(template)
    for key in sorted(recommended):
        if not _given(ctx, key):
            drafts.append(_missing(key, Severity.WARNING))
    for key in sorted(specs):
        allowed = template_allowed(template, key)
        if specs[key].value_type != "enum" or allowed is None:
            continue
        present, value = _present(ctx, key)
        if not present:
            continue
        folded = {fold(a) for a in allowed}
        values = value if isinstance(value, list) else [value]
        if all(fold(str(v)) in folded for v in values):
            continue
        shown = " ".join(str(v) for v in values)
        drafts.append(
            Draft(
                f"attributes.{key}",
                ErrorCode.VALUE_NOT_ALLOWED,
                shown,
                {
                    "value": shown,
                    "attribute": key,
                    "allowed_values": ", ".join(template_shown(template, key) or allowed),
                },
                None,
            )
        )
    return drafts
