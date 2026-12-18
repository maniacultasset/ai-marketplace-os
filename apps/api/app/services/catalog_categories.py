"""Client feedback 11 Nov (item 5): the categories a seller can pick, built from the current
templates, with what each marketplace will be sent for them.

`build_categories(mappings, settings)` (pure) groups the current templates by category: its plain
label, whether it is switched on (lamps only while `CATEGORY_LAMPS_ENABLED` is on), and per
marketplace the product type the listing uses with its plain name and the external category id
(null until the browse nodes are mapped). The plain names of the product types live in the
adapters (`PRODUCT_TYPE_NAMES`, CP-D1: marketplace knowledge stays there). Only Amazon and
Flipkart rows are shown; a category with no row on either is left out. Platform rows only.

W3C-22: `support_of(items, as_of=)` gives each shown (category, marketplace) its availability,
support level and publishable flag, beside the choices (the router reads it).

W3C-04: the labels and picker groups are the category registry's (`app/core/category_registry`);
`labels(reg)` and `groups(reg)` read any registry, and the exported maps are the shipped one's.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal
from uuid import UUID

from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace

from app.adapters.amazon import constants as amazon
from app.adapters.flipkart import constants as flipkart
from app.core.category_registry import Registry, registry, rows
from app.core.category_support import NOTHING, Support
from app.core.config import Settings, get_settings
from app.core.rbac import Principal
from app.repositories.templates import CurrentMapping
from app.repositories.uow import tenant_uow
from app.services.category_availability import support_for
from app.services.category_gate import UNCATEGORIZED, category_enabled

__all__ = [
    "CATEGORY_GROUPS",
    "CATEGORY_LABELS",
    "CategoryCatalog",
    "CategoryChoice",
    "MarketplaceMapping",
    "build_categories",
    "category_group",
    "category_label",
    "groups",
    "labels",
    "list_categories",
    "support_of",
    "type_name",
]

# Feedback 17 Nov: the picker's heading for each category; a slug missing here is "other".
CategoryGroup = Literal["topwear", "bottomwear", "ethnic", "home", "other"]


def labels(reg: Registry) -> dict[str, str]:
    """The plain name the seller reads, per registry row (a slug missing here reads as words)."""
    return {row.slug: row.label for row in rows(reg)}


def groups(reg: Registry) -> dict[str, CategoryGroup]:
    """The picker group per registry row (a slug missing here is "other")."""
    return {row.slug: row.group for row in rows(reg)}


CATEGORY_LABELS: Final[Mapping[str, str]] = labels(registry())
CATEGORY_GROUPS: Final[Mapping[str, CategoryGroup]] = groups(registry())
TYPE_NAMES: Final[Mapping[Marketplace, Mapping[str, str]]] = {
    Marketplace.AMAZON: amazon.PRODUCT_TYPE_NAMES,
    Marketplace.FLIPKART: flipkart.PRODUCT_TYPE_NAMES,
}
_SHOWN: Final = frozenset(m.value for m in ADAPTER_MARKETPLACES)


@dataclass(frozen=True, slots=True)
class MarketplaceMapping:
    marketplace: str
    product_type: str
    product_type_name: str
    external_category_id: str | None
    template_version: int


@dataclass(frozen=True, slots=True)
class CategoryChoice:
    category: str
    label: str
    enabled: bool
    marketplaces: tuple[MarketplaceMapping, ...]
    group: CategoryGroup = "other"


@dataclass(frozen=True, slots=True)
class CategoryCatalog:
    items: tuple[CategoryChoice, ...]
    suggest_enabled: bool
    # W3C-22: (category, marketplace) -> its support (`support_of`); kept beside the choices, so
    # `build_categories` and its byte-pinned output are unchanged
    support: Mapping[tuple[str, str], Support] = field(default_factory=dict)


def support_of(
    items: Sequence[CategoryChoice], *, as_of: datetime
) -> dict[tuple[str, str], Support]:
    """W3C-22: each shown (category, marketplace)'s availability, support level and whether it
    may publish (`category_availability.support_for`). A category the launch matrix does not
    name (lamps) reads as `NOTHING`: `not_available`, `unsupported`, not publishable; its
    `enabled` alone still decides whether it can be picked. `can_publish` is false for a
    category that is switched off, as it is never offered. While the W3C-21 guard is off (prod)
    publishable only informs: it stops no publish (Amazon T-shirts and kurta are
    `api_validated`, so false, and still publish)."""
    out: dict[tuple[str, str], Support] = {}
    for choice in items:
        for m in choice.marketplaces:
            found = support_for(choice.category, m.marketplace, as_of=as_of) or NOTHING
            if not choice.enabled and found.can_publish:
                found = dataclasses.replace(found, can_publish=False)
            out[choice.category, m.marketplace] = found
    return out


def _words(code: str) -> str:
    text = " ".join(code.replace("-", " ").replace("_", " ").split())
    return text[:1].upper() + text[1:].lower() if text else code


def category_label(slug: str) -> str:
    """`ethnic_wear_kurta_sets` -> "Kurta sets"; an unknown slug reads as words."""
    return CATEGORY_LABELS.get(slug) or _words(slug)


def category_group(slug: str) -> CategoryGroup:
    """The picker group of a category; an unknown slug is "other"."""
    return CATEGORY_GROUPS.get(slug, "other")


def type_name(marketplace: str, product_type: str) -> str:
    """The plain name of a marketplace product type: the adapter's, else the code as words."""
    names = TYPE_NAMES.get(Marketplace(marketplace), {})
    return names.get(product_type) or _words(product_type)


def build_categories(
    mappings: Sequence[CurrentMapping], settings: Settings, *, tenant_id: UUID | None = None
) -> tuple[CategoryChoice, ...]:
    """The current templates grouped by category, sorted by label (pure). W3C-23: `enabled` is
    for `tenant_id`: a row gated by NEW_CATEGORIES_ENABLED is listed with `enabled: false` where
    the switch is not on for the tenant (and with no tenant)."""
    grouped: dict[str, list[MarketplaceMapping]] = {}
    for row in mappings:
        if row.marketplace not in _SHOWN or row.category == UNCATEGORIZED or not row.product_type:
            continue
        grouped.setdefault(row.category, []).append(
            MarketplaceMapping(
                marketplace=row.marketplace,
                product_type=row.product_type,
                product_type_name=type_name(row.marketplace, row.product_type),
                external_category_id=row.external_category_id,
                template_version=row.version,
            )
        )
    out = [
        CategoryChoice(
            category=slug,
            label=category_label(slug),
            enabled=category_enabled(slug, settings, tenant_id=tenant_id),
            marketplaces=tuple(sorted(rows, key=lambda m: m.marketplace)),
            group=category_group(slug),
        )
        for slug, rows in grouped.items()
    ]
    return tuple(sorted(out, key=lambda c: (c.label.lower(), c.category)))


async def list_categories(principal: Principal) -> CategoryCatalog:
    settings = get_settings()
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        mappings = await uow.templates.current_mappings()
    items = build_categories(mappings, settings, tenant_id=principal.tenant_id)
    return CategoryCatalog(
        items=items,
        suggest_enabled=settings.category_suggest_enabled,
        support=support_of(items, as_of=datetime.now(UTC)),
    )
