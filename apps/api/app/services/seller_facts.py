"""Seller facts and the seller-value overlay (SI2 T3; PLAN §2.1-2.2, D5, D15; AC7).

Pure: no I/O and no marketplace names (invariant 4). The Golden Rule (spec L763-765): a factual
attribute is never the AI's guess. Two paths carry the seller's facts to an adapter:

- `seller_facts(facts)`: the facts that are not listing attributes (money, country, the
  manufacturer, the fibre composition, since SI5 the barcode or its exemption, and the packed
  box's sides and weight) as one `SellerFacts` per item, reported at `facts.<key>`. Client items
  15 and 8 (12 Nov) add the product's own size and weight (`product_dimensions` written as
  `L x B x H cm`, `product_weight_g`) and the item's row of the style's size chart, which an
  adapter maps only where the marketplace's stored definition has a field for it. So do the
  seller's own HSN code and packer (28 December).
- `seller_overlay(listing, facts, template)`: the canonical listing with every factual attribute
  set from the seller's own value, or dropped when the seller gave none. The keys `SellerFacts`
  carries (`FACT_ONLY_KEYS`) leave `attributes`, so no marketplace field has two sources. The one
  column fact a template reads as an attribute (`product_weight`, the tshirts `item_weight`) is
  copied from `ProductFacts.product_weight_g`. A colour with no seller value keeps the AI's only
  when the dictionary lets `ai` supply it and the listing's `confidence_score` reaches the
  dictionary's `min_confidence` (CP-D8). A style's variation axes are left alone: each child
  sends its own seller value.

Prod feedback 18 Nov: a template with a `style` spec (Amazon apparel, where Amazon requires it)
gets `style` from `style_value` only, never from the AI: the seller's own `style` fact, else one
derived from the seller's own facts (T-shirts: the neckline in the template's spelling, else the
fit; kurta sets: the kurta type; bottomwear: the leg style and the fit), else none, so the Rules
Engine asks the seller. `attribute_sources["style"]` names the fact it came from.

The seller value of an attribute is the stored Fact's `value` (the seller's spelling, SI1 S-f),
else its `normalized` form, as the product API reads it (`services/products.py:207-212`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal
from importlib import resources
from typing import Any, Final

from mkos_schemas.jobs import CategoryTemplate
from mkos_schemas.listing import AttributeValue, CanonicalListing

from app.adapters.base import SellerFacts, money, parse_item_dimensions
from app.core.category_registry import Registry, registry
from app.core.category_registry import row as registry_row
from app.core.resolved_facts import ProductFacts, ResolvedFact
from app.services.rules_engine.template import template_spellings
from app.services.rules_engine.text import canonical_match

__all__ = [
    "COLUMN_ATTRIBUTES",
    "FACTUAL_KEYS",
    "FACT_ONLY_KEYS",
    "STYLE_KEY",
    "is_kurta",
    "seller_facts",
    "seller_overlay",
    "style_value",
]

_DICTIONARY: Final = ("mkos_schemas", "data/attribute_dictionary.json")


def _entries() -> dict[str, dict[str, Any]]:
    package, path = _DICTIONARY
    raw = json.loads(resources.files(package).joinpath(path).read_text(encoding="utf-8"))
    return {entry["key"]: entry for entry in raw["attributes"]}


_ENTRIES: Final = _entries()
FACTUAL_KEYS: Final[frozenset[str]] = frozenset(
    {k for k, e in _ENTRIES.items() if e.get("is_critical")} | {"color", "size"}
)
COLUMN_ATTRIBUTES: Final[Mapping[str, str]] = {"product_weight": "product_weight_g"}
FACT_ONLY_KEYS: Final[frozenset[str]] = frozenset(
    (
        {k for k in FACTUAL_KEYS if _ENTRIES.get(k, {}).get("storage") == "column"}
        | {"fiber_composition"}
    )
    - set(COLUMN_ATTRIBUTES)
)
_AXES: Final[Mapping[str, frozenset[str]]] = {
    "size": frozenset({"size"}),
    "color": frozenset({"color"}),
    "size_color": frozenset({"size", "color"}),
}


def _money(value: str | None) -> Decimal | None:
    try:
        return money(value)
    except ValueError:
        return None  # unreachable from Numeric(12, 2); the adapter reports MISSING_ATTRIBUTE


def _decimal(value: str | None) -> Decimal | None:
    """A stored `Numeric(7, 2)` side as a Decimal; None when absent or not a finite number."""
    if value is None:
        return None
    try:
        found = Decimal(value)
    except (ArithmeticError, ValueError):
        return None
    return found if found.is_finite() else None


def _identifier(facts: ProductFacts) -> tuple[str | None, str | None, bool]:
    """SI5 B1: (type, value, exempt) of a sellable product (never a style). A barcode only with
    `provided` and a non-blank value; the exemption only with `exempt`."""
    found = facts.identifier
    if facts.level == "style":
        return None, None, False
    if found.status == "provided" and found.type and (found.value or "").strip():
        return found.type, found.value, False
    return None, None, found.status == "exempt"


def _fold(text: str) -> str:
    return "".join(text.split()).casefold()


def _size_of(facts: ProductFacts) -> str | None:
    if facts.size_key and facts.size_key.strip():
        return facts.size_key.strip()
    found = facts.attributes.get("size")
    value = None if found is None else found.value
    return value.strip() if isinstance(value, str) and value.strip() else None


def _size_row(
    facts: ProductFacts, size: str | None
) -> tuple[str | None, str | None, dict[str, Decimal]]:
    """(unit, basis, measurement -> value) of the chart row for `size`, matched by label
    ignoring case and spaces; empty when there is no saved chart, no size or no row."""
    chart = facts.attributes.get("size_measurements")
    table = None if chart is None else chart.normalized
    if size is None or not isinstance(table, Mapping):
        return None, None, {}
    unit, basis, rows = table.get("unit"), table.get("basis"), table.get("rows")
    if unit not in ("cm", "in") or not isinstance(rows, list):
        return None, None, {}
    for row in rows:
        if not isinstance(row, Mapping) or _fold(str(row.get("size", ""))) != _fold(size):
            continue
        measures: dict[str, Decimal] = {}
        for key, value in row.items():
            if key == "size":
                continue
            try:
                number = Decimal(str(value))
            except ArithmeticError:
                continue
            if number.is_finite() and number > 0:
                measures[str(key)] = number
        return str(unit), basis if isinstance(basis, str) else None, measures
    return None, None, {}


def _item_dims(facts: ProductFacts) -> tuple[Decimal, Decimal, Decimal] | None:
    found = facts.attributes.get("product_dimensions")
    return None if found is None else parse_item_dimensions(found.value)


def seller_facts(facts: ProductFacts) -> SellerFacts:
    commercial = facts.commercial
    party = facts.compliance.manufacturer
    name = None if party is None or not (party.legal_name or "").strip() else party.legal_name
    packer = facts.compliance.packer
    packed_by = (
        None if packer is None or not (packer.legal_name or "").strip() else packer.legal_name
    )
    composition = facts.attributes.get("fiber_composition")
    text: str | None = None
    parts: object | None = None
    if composition is not None:
        if isinstance(composition.value, str):
            text = composition.value
            parts = composition.normalized
        elif isinstance(composition.value, list) and composition.normalized is None:
            parts = composition.value  # a legacy Fact that stored the list as its value
        else:
            parts = composition.normalized
    id_type, id_value, exempt = _identifier(facts)
    dims = _item_dims(facts)
    size = None if facts.level == "style" else _size_of(facts)
    chart_unit, chart_basis, measures = _size_row(facts, size)
    return SellerFacts(
        mrp=_money(commercial.mrp),
        selling_price=_money(commercial.selling_price),
        currency=commercial.currency,
        country_of_origin=facts.compliance.country_of_origin,
        manufacturer_name=name,
        manufacturer_address=None if name is None or party is None else party.address,
        fiber_composition_text=text,
        fiber_composition_parts=parts,
        brand_name=facts.identity.brand_name,
        gender=facts.identity.gender,
        style_number=facts.identity.style_number,
        identifier_type=id_type,
        identifier_value=id_value,
        identifier_exempt=exempt,
        package_length_cm=_decimal(facts.package.length_cm),
        package_breadth_cm=_decimal(facts.package.breadth_cm),
        package_height_cm=_decimal(facts.package.height_cm),
        package_weight_g=facts.package.weight_g,
        item_length_cm=None if dims is None else dims[0],
        item_breadth_cm=None if dims is None else dims[1],
        item_height_cm=None if dims is None else dims[2],
        product_weight_g=facts.product_weight_g,
        size=size,
        size_chart_unit=chart_unit,
        size_chart_basis=chart_basis,
        size_measures=measures,
        hsn_code=commercial.hsn_code,
        packer_name=packed_by,
        packer_address=None if packed_by is None or packer is None else packer.address,
    )


def _valid(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, bool | int | float):
        return True
    if isinstance(value, list):
        return bool(value) and all(isinstance(v, str) and v.strip() for v in value)
    return False


def _seller_value(fact: ResolvedFact | None) -> AttributeValue | None:
    if fact is None:
        return None
    for candidate in (fact.value, fact.normalized):
        if _valid(candidate):
            return candidate  # type: ignore[no-any-return]
    return None


def _axes(facts: ProductFacts) -> frozenset[str]:
    if facts.level != "style" or facts.family is None or facts.family.theme is None:
        return frozenset()
    return _AXES.get(facts.family.theme, frozenset())


def _ai_colour_kept(listing: CanonicalListing) -> bool:
    entry = _ENTRIES.get("color", {})
    if "ai" not in (entry.get("allowed_sources") or ()):
        return False
    floor = entry.get("min_confidence")
    score = listing.confidence_score
    if score is None or floor is None:
        return False
    return Decimal(str(score)) >= Decimal(str(floor))


def _kept_mapping(
    current: object, seller: object, key: str, template: CategoryTemplate | None
) -> bool:
    """Client pass 2, B17: the listing already holds the marketplace's spelling of the seller's
    value (the value remap fix wrote it, with its audit record), so the overlay keeps it instead
    of writing the seller's raw spelling back on each recheck and at publish. Only for an enum
    of the template and only when `canonical_match` names that exact value: never a value the
    template does not list, and a changed seller value is written again (and remapped again)."""
    if template is None or key not in template.specs or template.specs[key].value_type != "enum":
        return False
    spellings = template_spellings(template, key)
    if not spellings:
        return False
    if isinstance(seller, str) and isinstance(current, str):
        return current != seller and canonical_match(seller, spellings) == current
    if isinstance(seller, list) and isinstance(current, list) and len(seller) == len(current):
        if current == seller or not all(isinstance(v, str) for v in seller):
            return False
        return all(
            isinstance(c, str) and canonical_match(v, spellings) == c
            for v, c in zip(seller, current, strict=True)
        )
    return False


STYLE_KEY: Final = "style"
# the seller's own values: typed, imported or read from the seller's documents, never the AI's
_OWN_SOURCES: Final = frozenset({"seller", "document", "pim"})


def _own_text(facts: ProductFacts, key: str, sources: frozenset[str] = _OWN_SOURCES) -> str | None:
    fact = facts.attributes.get(key)
    if fact is None or fact.source not in sources:
        return None
    value = _seller_value(fact)
    return value.strip() if isinstance(value, str) and value.strip() else None


def is_kurta(category: str | None, reg: Registry | None = None) -> bool:
    """W3C-06: the category's registry row is of the kurta family (an unknown slug is not)."""
    found = registry_row(registry() if reg is None else reg, category)
    return found is not None and found.family == "kurta"


def _fit_text(fit: str) -> str:
    return fit if fit.casefold().endswith("fit") else f"{fit} Fit"


def _spelled(template: CategoryTemplate, key: str, value: str) -> str:
    spellings = template_spellings(template, key)
    return (canonical_match(value, spellings) if spellings else None) or value


def style_value(facts: ProductFacts, template: CategoryTemplate | None) -> tuple[str, str] | None:
    """(the `style` value, the fact key it came from) for a template with a `style` spec, else
    None. Deterministic and from the seller's own facts only (module docstring); None when
    nothing usable is there, so nothing is invented."""
    if template is None or STYLE_KEY not in template.specs:
        return None
    own = _own_text(facts, STYLE_KEY, _OWN_SOURCES | {"derived"})
    if own is not None:
        return own, STYLE_KEY
    fit = _own_text(facts, "fit")
    if is_kurta(template.category):
        kurta_type = _own_text(facts, "kurta_type")
        return None if kurta_type is None else (kurta_type, "kurta_type")
    if "neckline" in template.specs:
        neckline = _own_text(facts, "neckline")
        if neckline is not None:
            return _spelled(template, "neckline", neckline), "neckline"
        return None if fit is None else (_fit_text(fit), "fit")
    leg = _own_text(facts, "leg_style")
    parts = [p for p in (leg, None if fit is None else _fit_text(fit)) if p]
    if not parts:
        return None
    return ", ".join(parts), "leg_style" if leg is not None else "fit"


def seller_overlay(
    listing: CanonicalListing, facts: ProductFacts, template: CategoryTemplate | None
) -> CanonicalListing:
    """`listing` with every factual attribute from the seller (module docstring). Idempotent."""
    attributes: dict[str, AttributeValue] = {
        k: v for k, v in listing.attributes.items() if k not in FACT_ONLY_KEYS
    }
    axes = _axes(facts)
    named = set(template.specs) if template is not None else set()
    wanted = (set(attributes) | named) & (FACTUAL_KEYS - FACT_ONLY_KEYS - axes)
    sources = dict(listing.attribute_sources)
    for key in sorted(wanted):
        if key in COLUMN_ATTRIBUTES:
            value: Any = getattr(facts, COLUMN_ATTRIBUTES[key])
            seller = value if _valid(value) else None
        else:
            seller = _seller_value(facts.attributes.get(key))
        if seller is not None:
            if not _kept_mapping(listing.attributes.get(key), seller, key, template):
                attributes[key] = seller
            sources[key] = COLUMN_ATTRIBUTES.get(key, key)
        elif key == "color" and key in attributes and _ai_colour_kept(listing):
            continue
        else:
            attributes.pop(key, None)
    if template is not None and STYLE_KEY in template.specs:
        style = style_value(facts, template)
        if style is None:
            attributes.pop(STYLE_KEY, None)
            sources.pop(STYLE_KEY, None)
        else:
            attributes[STYLE_KEY], sources[STYLE_KEY] = style
    sources = {k: v for k, v in sources.items() if k in attributes}
    return listing.model_copy(update={"attributes": attributes, "attribute_sources": sources})
