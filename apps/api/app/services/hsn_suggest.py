"""SI12 B5: a suggested HSN heading from the product's category (pure, nothing stored).

A reviewed map from each seeded category to its 4-digit heading in the GST HSN schedule (PLAN D6;
for the client to review; the seller always confirms by saving it). Only the 4-digit heading: the
GST rate split by price is not ours to guess. Any other category, or a product that already has
an HSN code, gets no suggestion. Generation, rules and adapters never read this.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from app.core.category_registry import Registry, registry, rows

__all__ = ["HSN_BY_CATEGORY", "HsnSuggestion", "hsn_map", "suggest_hsn"]

# W3C-05: the headings are the registry rows' `hsn` (app/core/data/category_registry.json):
# 6109 T-shirts, singlets and other vests, knitted or crocheted; 6204 women's or girls' suits,
# ensembles, dresses, skirts and the like, not knitted (kurta sets, skirts); 9405 luminaires and
# lighting fittings, including lamps; 6203 men's or boys' trousers, breeches and shorts, not
# knitted (jeans, trousers, shorts); 6103 men's or boys' trousers and shorts, knitted or
# crocheted (track pants, joggers).


def hsn_map(reg: Registry) -> dict[str, str]:
    """The 4-digit heading per registry row that has one (`other_clothing` has none)."""
    return {row.slug: row.hsn for row in rows(reg) if row.hsn is not None}


HSN_BY_CATEGORY: Final = MappingProxyType(hsn_map(registry()))


@dataclass(frozen=True, slots=True)
class HsnSuggestion:
    value: str
    basis: Literal["category"] = "category"


def suggest_hsn(category: str | None, current: str | None) -> HsnSuggestion | None:
    """The heading for `category`, only while the effective HSN code is empty."""
    if current is not None or not category:
        return None
    value = HSN_BY_CATEGORY.get(category)
    return None if value is None else HsnSuggestion(value=value)
