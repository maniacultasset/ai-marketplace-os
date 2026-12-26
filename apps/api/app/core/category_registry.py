"""W3C-03: the category registry, the V1-template half of a category as reviewed data.

`core/data/category_registry.json` holds one row per category the templates handle today: its
plain label, picker group, builder family, the V1 switch that hides it (lamps), whether Listing
Health scores it, the 4-digit HSN heading, the SKU short code, the package range id, the size
profile key, the extra seller needs per marketplace, the product type and template version per
marketplace, and the RuleSet index. It also holds the honesty words per picker group, in the
order the honesty check reads them, and the plain names of the marketplace product types.

Category content that belongs to the category packs (pack HSN, size, photo views, synonyms and
mappings), the product types the PTD run stores, and the support levels are not here: the packs
are keyed by the same slug and plumbed in later. Nothing writes this file at runtime.

`registry()` reads and validates the file once; `parse(data)` validates any registry (a fixture
in tests). The consumers each take a `Registry` in a pure function and build their exported
constant from `registry()`, so their names, types and values stay as they were.

Stdlib and pydantic only: the adapter constants modules (no I/O contract) may import it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

__all__ = [
    "DEFAULT_SEND",
    "FAMILIES",
    "GROUPS",
    "MARKETPLACES",
    "NEEDS",
    "NO_CATEGORY_CODE",
    "PACKAGE_RANGES",
    "REGISTRY_PATH",
    "SEND_STATES",
    "BottomwearArgs",
    "CategoryRow",
    "GroupWords",
    "Registry",
    "group_words",
    "is_general",
    "load_file",
    "parse",
    "registry",
    "row",
    "rows",
    "send_state",
]

REGISTRY_PATH: Final = Path(__file__).resolve().parent / "data" / "category_registry.json"
GROUPS: Final = ("topwear", "bottomwear", "ethnic", "home", "other")
FAMILIES: Final = ("kurta", "tshirt", "lamp", "bottomwear", "general")
PACKAGE_RANGES: Final = ("apparel", "lamps")
MARKETPLACES: Final = ("amazon", "flipkart")
SLUG: Final = re.compile(r"^[a-z0-9_]{2,64}$")
HSN: Final = re.compile(r"^[0-9]{4,8}$")
SKU_CODE: Final = re.compile(r"^[A-Z]{3}$")
WORD: Final = re.compile(r"^[a-z0-9]+(?:[ -][a-z0-9]+)*$")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
AMAZON_TYPE: Final = re.compile(r"^[A-Z_]{2,64}$")
FLIPKART_TYPE: Final = re.compile(r"^[a-z_]{2,64}$")
AUDIENCE_NEED: Final = "gender"
# the seller needs a row may add per marketplace (the every-category ones stay in the adapters);
# a new need is added here first, so a typo in the file is refused
NEEDS: Final = (AUDIENCE_NEED,)
# the SKU short code of a product with no category (`sku_help.NO_CATEGORY`); no row may take it
NO_CATEGORY_CODE: Final = "GEN"

# W3C-07 (PLAN D5): how an Amazon product type may be sent. `unguarded`: with or without a stored
# definition (SHIRT, KURTA, LAMP today). `cleared`: only with a stored definition of its own (the
# bottomwear types today). `guarded`: what a registered type with no `send` reads as, and what
# `send_state` reports for a type the registry does not name; W3C-20's three-state guard
# (`category_support.awaits_definition`) refuses it even with a stored definition, except as a
# dry run, which needs the stored definition. One shipped type is `guarded`: the placeholder
# `NOT_CONFIRMED` of the general family, which names no real Amazon type.
SEND_STATES: Final = ("unguarded", "guarded", "cleared")
DEFAULT_SEND: Final = "guarded"

Group = Literal["topwear", "bottomwear", "ethnic", "home", "other"]
Family = Literal["kurta", "tshirt", "lamp", "bottomwear", "general"]
PackageRangeId = Literal["apparel", "lamps"]
Send = Literal["unguarded", "guarded", "cleared"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class GroupWords(_Frozen):
    group: Group
    words: tuple[str, ...]

    @field_validator("words")
    @classmethod
    def _words(cls, words: tuple[str, ...]) -> tuple[str, ...]:
        bad = [w for w in words if not WORD.fullmatch(w)]
        if bad:
            raise ValueError(f"words must be lower-case words: {bad}")
        if len(set(words)) != len(words):
            raise ValueError("words repeat")
        return words


class AmazonType(_Frozen):
    name: str = Field(min_length=1, max_length=40)
    audience: bool
    send: Send = DEFAULT_SEND


class FlipkartType(_Frozen):
    name: str = Field(min_length=1, max_length=40)


def _types(types: Mapping[str, Any], pattern: re.Pattern[str], market: str) -> Mapping[str, Any]:
    bad = [t for t in types if not pattern.fullmatch(t)]
    if bad:
        raise ValueError(f"{market} product type key must match {pattern.pattern}: {bad}")
    return MappingProxyType(dict(types))


class ProductTypes(_Frozen):
    """Read-only maps: the cached registry is shared by every consumer."""

    amazon: Mapping[str, AmazonType]
    flipkart: Mapping[str, FlipkartType]

    @field_validator("amazon")
    @classmethod
    def _amazon(cls, types: Mapping[str, AmazonType]) -> Mapping[str, AmazonType]:
        return _types(types, AMAZON_TYPE, "amazon")

    @field_validator("flipkart")
    @classmethod
    def _flipkart(cls, types: Mapping[str, FlipkartType]) -> Mapping[str, FlipkartType]:
        return _types(types, FLIPKART_TYPE, "flipkart")

    @field_serializer("amazon", "flipkart")
    def _dump(self, types: Mapping[str, Any]) -> dict[str, Any]:
        return dict(types)


class TypeMapping(_Frozen):
    product_type: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)


class Marketplaces(_Frozen):
    amazon: TypeMapping
    flipkart: TypeMapping


class ExtraNeeds(_Frozen):
    amazon: tuple[str, ...]
    flipkart: tuple[str, ...]

    @field_validator("amazon", "flipkart")
    @classmethod
    def _needs(cls, needs: tuple[str, ...]) -> tuple[str, ...]:
        unknown = [n for n in needs if n not in NEEDS]
        if unknown:
            raise ValueError(f"extra_needs must be from {NEEDS}: {unknown}")
        if len(set(needs)) != len(needs):
            raise ValueError("extra_needs repeat")
        return needs


class BottomwearArgs(_Frozen):
    """W3C-08: what the bottomwear builder takes per row (`app/db/seed_templates.py`): the size
    values in the order the template lists them, the bottomwear keys beyond the shared five, and
    the recommended keys in the order the template lists them."""

    sizes: tuple[str, ...] = Field(min_length=1)
    extra_keys: tuple[str, ...]
    recommended: tuple[str, ...]

    @field_validator("sizes", "extra_keys", "recommended")
    @classmethod
    def _unique(cls, values: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        if any(not v or v != v.strip() for v in values):
            raise ValueError(f"{info.field_name} must be non-blank")
        if len(set(values)) != len(values):
            raise ValueError(f"{info.field_name} repeat")
        return values


class CategoryRow(_Frozen):
    slug: str
    label: str = Field(min_length=1, max_length=40)
    group: Group
    family: Family
    # the builder's arguments: only the bottomwear family takes any (W3C-08)
    family_args: BottomwearArgs | None
    switch: str | None
    health_scored: bool
    # None only for the general family: no one heading fits every kind of clothing, so none is
    # suggested
    hsn: str | None
    sku_code: str
    package_range: PackageRangeId
    size_profile: str | None
    extra_needs: ExtraNeeds
    marketplaces: Marketplaces
    rule_index: int = Field(ge=1)
    # W3C-09: the row whose RuleSets a new row copies (same family), or None for a row that has
    # its own sets in rules.seed.json (every row today)
    rules_from: str | None

    @model_validator(mode="after")
    def _family_args(self) -> CategoryRow:
        if (self.family == "bottomwear") != (self.family_args is not None):
            raise ValueError(f"{self.slug}: family_args is given for the bottomwear family only")
        if self.hsn is None and self.family != "general":
            raise ValueError(f"{self.slug}: only the general family may have no hsn")
        return self

    @field_validator("slug")
    @classmethod
    def _slug(cls, slug: str) -> str:
        if not SLUG.fullmatch(slug):
            raise ValueError(f"slug {slug!r} must match {SLUG.pattern}")
        return slug

    @field_validator("label")
    @classmethod
    def _label(cls, label: str) -> str:
        if not label.strip() or label != label.strip() or _CONTROL.search(label):
            raise ValueError("label must be plain text with no control characters")
        return label

    @field_validator("hsn")
    @classmethod
    def _hsn(cls, hsn: str | None) -> str | None:
        if hsn is not None and not HSN.fullmatch(hsn):
            raise ValueError(f"hsn {hsn!r} must match {HSN.pattern}")
        return hsn

    @field_validator("sku_code")
    @classmethod
    def _sku_code(cls, code: str) -> str:
        if not SKU_CODE.fullmatch(code):
            raise ValueError(f"sku_code {code!r} must match {SKU_CODE.pattern}")
        if code == NO_CATEGORY_CODE:
            raise ValueError(f"sku_code {code!r} is kept for products with no category")
        return code

    @field_validator("switch", "size_profile", "rules_from")
    @classmethod
    def _name(cls, name: str | None) -> str | None:
        if name is not None and not SLUG.fullmatch(name):
            raise ValueError(f"{name!r} must match {SLUG.pattern}")
        return name


class Registry(_Frozen):
    version: int = Field(ge=1)
    groups: tuple[GroupWords, ...]
    product_types: ProductTypes
    categories: tuple[CategoryRow, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _whole(self) -> Registry:
        named = [g.group for g in self.groups]
        if sorted(named) != sorted(GROUPS):
            raise ValueError(f"groups must list each of {GROUPS} once, got {named}")
        words = [w for g in self.groups for w in g.words]
        shared = sorted({w for w in words if words.count(w) > 1})
        if shared:
            raise ValueError(f"words in more than one group: {shared}")
        for field in ("slug", "sku_code", "rule_index"):
            values = [getattr(r, field) for r in self.categories]
            repeats = sorted({str(v) for v in values if values.count(v) > 1})
            if repeats:
                raise ValueError(f"{field} repeats: {repeats}")
        for r in self.categories:
            amazon = self.product_types.amazon.get(r.marketplaces.amazon.product_type)
            if amazon is None:
                raise ValueError(f"{r.slug}: amazon product type not in product_types")
            if r.marketplaces.flipkart.product_type not in self.product_types.flipkart:
                raise ValueError(f"{r.slug}: flipkart product type not in product_types")
            if amazon.audience and AUDIENCE_NEED not in r.extra_needs.amazon:
                raise ValueError(f"{r.slug}: an audience product type needs {AUDIENCE_NEED!r}")
            if r.rules_from is not None:
                source = next((s for s in self.categories if s.slug == r.rules_from), None)
                if source is None or source is r or source.family != r.family:
                    raise ValueError(f"{r.slug}: rules_from must name another row of its family")
        return self


def _no_constant(token: str) -> Any:
    raise ValueError(f"{token} is not allowed in the registry")


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    repeats = sorted({k for k in keys if keys.count(k) > 1})
    if repeats:
        raise ValueError(f"repeated key in the registry: {repeats}")
    return dict(pairs)


def parse(data: Any) -> Registry:
    """A validated registry; a bad one raises `ValueError` (pydantic's, naming the rule).
    Validated as JSON in strict mode: no type coercion, and NaN or Infinity is refused."""
    return Registry.model_validate_json(json.dumps(data, allow_nan=False))


def load_file(path: Path) -> Registry:
    """Read and validate a registry file (NaN and Infinity tokens and repeated keys are
    refused)."""
    data = json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=_no_constant,
        object_pairs_hook=_no_repeats,
    )
    return parse(data)


@lru_cache(maxsize=1)
def registry() -> Registry:
    """The shipped registry, read once from `REGISTRY_PATH`."""
    return load_file(REGISTRY_PATH)


def rows(reg: Registry) -> tuple[CategoryRow, ...]:
    """The rows in file order."""
    return reg.categories


def row(reg: Registry, slug: str | None) -> CategoryRow | None:
    """The row for `slug`, or None for an unknown or empty slug."""
    return next((r for r in reg.categories if r.slug == slug), None) if slug else None


def is_general(slug: str | None) -> bool:
    """`slug` is a row of the shipped registry's general family (`other_clothing`): clothing whose
    real marketplace type nobody has confirmed, so its product types are placeholders."""
    found = row(registry(), slug)
    return found is not None and found.family == "general"


def send_state(reg: Registry, marketplace: str, product_type: str | None) -> Send:
    """The Amazon product type's `send`; a type the registry does not name is `guarded`, and the
    adapter's definition guard reads it so (W3C-20). Only Amazon has a definition guard, so any
    other marketplace is refused."""
    if marketplace != "amazon":
        raise ValueError(f"send_state is for amazon product types, not {marketplace!r}")
    known = reg.product_types.amazon.get(product_type) if product_type else None
    return DEFAULT_SEND if known is None else known.send


def group_words(reg: Registry) -> dict[str, tuple[str, ...]]:
    """The honesty words of each group that has any, in file order."""
    return {g.group: g.words for g in reg.groups if g.words}
