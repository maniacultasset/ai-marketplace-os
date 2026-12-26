"""Category availability (SI14): the stand-in for a product without a category, and (T8) which
categories the classifier may offer (by plain name, with the keys that tell them apart, and a last
`not_listed` option so the model can say none fits).

A product may have no category yet (0027, D3). Its rules are then the category-wide ones only, and
a seam request that needs a category slug carries `UNCATEGORIZED`. That is a wire value only, never
stored: no template, rule or dictionary row uses it, so the rule query `category = $1 OR category IS
NULL` returns the category-wide rows alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Protocol, cast
from uuid import UUID

from mkos_schemas.classify import CategoryOption
from mkos_schemas.codes import ErrorCode

from app.core.category_registry import Registry, is_general, registry
from app.core.category_registry import row as registry_row
from app.core.config import Settings
from app.core.errors import InputError
from app.core.flags import V2_SWITCHES, V2Switch, v2_feature_on
from app.repositories.templates import CurrentCategory

UNCATEGORIZED: Final = "uncategorized"
LAMPS: Final = "home_decor_lamps"
# the seam caps (mkos_schemas.classify: 40 options, 30 key attributes of the dictionary-key shape)
MAX_OFFERED: Final = 40
MAX_KEY_ATTRIBUTES: Final = 30
_KEY: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Client feedback 17 Nov: the last option of every classify request, so the model can say that
# none of the offered categories fits. An offer only: never stored, never pickable (no template).
NOT_LISTED: Final = "not_listed"
NOT_LISTED_NAME: Final = "None of these: the product is not in this list"
# keys every apparel category holds: they tell the categories apart no better than nothing
SHARED_KEYS: Final = frozenset(
    {
        "color",
        "fabric_type",
        "country_of_origin",
        "manufacturer",
        "fiber_composition",
        "number_of_pieces",
    }
)


class _Templates(Protocol):
    async def current_categories(self) -> list[CurrentCategory]: ...


class _HasTemplates(Protocol):
    @property
    def templates(self) -> _Templates: ...


@dataclass(frozen=True, slots=True)
class CategoryOffer:
    """One category the classifier may suggest: a current template exists and it is enabled."""

    category: str
    template_version: int
    key_attributes: tuple[str, ...]
    name: str | None = None


def _v2_switch(name: str) -> V2Switch | None:
    """The V2 switch a registry row's `switch` names (`new_categories_enabled`), else None (the
    V1 settings-wide booleans, `category_lamps_enabled`)."""
    upper = name.upper()
    return cast(V2Switch, upper) if upper in V2_SWITCHES else None


def category_hidden(
    slug: str, settings: Settings, reg: Registry | None = None, *, tenant_id: UUID | None
) -> bool:
    """W3C-23: a registry row gated by a V2 switch (`NEW_CATEGORIES_ENABLED`) that is not on for
    `tenant_id` (`v2_feature_on`: `off`, or `pilot` and the tenant is not a pilot). With no tenant
    it is hidden (fail closed). A row with no switch or a V1 switch (lamps) is never hidden."""
    found = registry_row(registry() if reg is None else reg, slug)
    switch = None if found is None or found.switch is None else _v2_switch(found.switch)
    if switch is None:
        return False
    return tenant_id is None or not v2_feature_on(switch, tenant_id, settings)


def category_enabled(
    slug: str, settings: Settings, reg: Registry | None = None, *, tenant_id: UUID | None = None
) -> bool:
    """False for a registry row whose `switch` is off: today lamps, while
    `CATEGORY_LAMPS_ENABLED` is off (PLAN E, settings-wide); W3C-23: a row gated by a V2 switch
    is on only where `v2_feature_on` says so for `tenant_id` (`category_hidden`), never by the
    setting's truthiness (the string `off` is truthy). No new listing and no suggestion of a
    category switched off. A slug with no row, or a row with no switch, is on."""
    reg = registry() if reg is None else reg
    found = registry_row(reg, slug)
    if found is None or found.switch is None:
        return True
    if _v2_switch(found.switch) is not None:
        return not category_hidden(slug, settings, reg, tenant_id=tenant_id)
    return bool(getattr(settings, found.switch))


def _key_attributes(row: CurrentCategory) -> tuple[str, ...]:
    """The keys that tell this category apart: every template key minus the shared ones, in
    template order, dictionary-key shape only, at most `MAX_KEY_ATTRIBUTES`."""
    keys = row.attribute_keys or row.required_attributes
    return tuple(k for k in keys if _KEY.fullmatch(k) and k not in SHARED_KEYS)[:MAX_KEY_ATTRIBUTES]


async def category_offers(
    uow: _HasTemplates, settings: Settings, *, tenant_id: UUID | None = None
) -> list[CategoryOffer]:
    """The enabled categories (for `tenant_id`, W3C-23) with a current template, sorted, with
    their plain names, at most `MAX_OFFERED - 1` (the last request slot is `NOT_LISTED`). Never
    the general family (`other_clothing`): it is the seller's own choice, and to the classifier
    any garment would fit it; `NOT_LISTED` already says that none fits."""
    from app.services.catalog_categories import category_label  # it imports this module

    offers = [
        CategoryOffer(
            category=row.category,
            template_version=row.version,
            key_attributes=_key_attributes(row),
            name=category_label(row.category),
        )
        for row in await uow.templates.current_categories()
        if category_enabled(row.category, settings, tenant_id=tenant_id)
        and row.category != UNCATEGORIZED
        and not is_general(row.category)
    ]
    return offers[: MAX_OFFERED - 1]


def classify_options(offers: list[CategoryOffer]) -> list[CategoryOption]:
    """The request's options: the offers by name, then `NOT_LISTED` with no key attributes."""
    options = [
        CategoryOption(
            category=offer.category,
            name=offer.name,
            key_attributes=list(offer.key_attributes),
            template_version=offer.template_version,
        )
        for offer in offers
    ]
    options.append(CategoryOption(category=NOT_LISTED, name=NOT_LISTED_NAME))
    return options


def offer_digest_slugs(offers: list[CategoryOffer]) -> list[str]:
    """The offered slugs as the input digests cover them (with the `NOT_LISTED` option)."""
    return [*(offer.category for offer in offers), NOT_LISTED]


async def pickable(
    uow: _HasTemplates, category: str, settings: Settings, *, tenant_id: UUID | None = None
) -> bool:
    """`category` has a current template and is switched on for `tenant_id` (not capped at
    `MAX_OFFERED`)."""
    if category == UNCATEGORIZED or not category_enabled(category, settings, tenant_id=tenant_id):
        return False
    return any(row.category == category for row in await uow.templates.current_categories())


async def allowed_categories(
    uow: _HasTemplates, settings: Settings, *, tenant_id: UUID | None = None
) -> list[str]:
    """The slugs of `category_offers`."""
    return [offer.category for offer in await category_offers(uow, settings, tenant_id=tenant_id)]


def refuse_hidden(slug: str | None, settings: Settings, *, tenant_id: UUID) -> None:
    """W3C-24: no path lands a slug hidden from the tenant (`category_hidden`): 422
    VALIDATION_FAILED at `category`. Lamps and every V1 category are untouched."""
    if slug is not None and category_hidden(slug, settings, tenant_id=tenant_id):
        raise InputError(ErrorCode.VALIDATION_FAILED, "category")


def rules_category(category: str | None) -> str:
    """The category to load rules for: the product's own, or `UNCATEGORIZED` (category-wide only)."""
    return category if category is not None else UNCATEGORIZED
