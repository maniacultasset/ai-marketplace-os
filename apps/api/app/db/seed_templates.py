"""The Amazon category mappings for the two launch categories (S20 T5; PLAN D8; DATABASE.md:529-544).

Two new template rows, written by `seed_amazon_mappings` (`app/db/seed_ops.py`) through the S13
template loader, so a rerun is a no-op and content is never edited in place (0004's template
guard keeps it immutable; only `is_current` moves):

- Amazon `ethnic_wear_kurta_sets` **version 3** (SI2): version 2 (S9's v1 content plus the
  Amazon `product_type`, each spec's `marketplace_field` and `value_map`, adapter-only columns,
  invariant 4, and the three neutral axis sets as `variation_themes`) with wider colour and
  fabric lists and value maps, `fabric_type` sent as `material`, and the seller-fact specs
  `fiber_composition` (Amazon `fabric_type`), `manufacturer` and an enum `country_of_origin`
  (ISO codes). Promoted over version 2.
- Amazon `tshirts` **version 2** (SI2), the same changes over version 1.

S9's v1 rows (`seed_ops._template_rows`) are not touched. A2 (ai-deps PLAN) adds the
`home_decor_lamps` mappings for both marketplaces at the end of this module.

Client feedback item 10 (11 Nov 2026) adds `recommended_attributes` to every mapping, one
version up each (Amazon kurta v4, tshirts v3, lamps v3; Flipkart the same): optional keys that
help search and filters and that the seller can fill on the product page. The levels, per key:

| Level | Kurta sets | T-shirts | Lamps |
|---|---|---|---|
| required | color, fabric_type | color, fabric_type | color, product_dimensions |
| recommended | fit, kurta_type, neckline, pattern, sleeve_length | fit, neckline, pattern, sleeve_length | lamp_material, lamp_type, light_source_type, shade_material |
| optional | country_of_origin, fiber_composition, manufacturer, number_of_pieces, size | the kurta list without kurta_type, plus product_weight | country_of_origin |

Prod feedback 18 Nov (a T-shirt create refused with "'Style' is required but missing"): one more
Amazon version each (kurta v5, tshirts v4, the five bottomwear categories v2) with a `style`
spec sent as Amazon `style`, required. Kurta `kurta_type` keeps its level but no longer has an
Amazon field of its own: its value reaches `style` through the seller overlay's fallback
(`services/seller_facts.style_value`), so Amazon never gets two `style` values. Flipkart is
unchanged.

`country_of_origin` and `manufacturer` stay optional here because the adapters already require
them as seller facts; `size` is a variation axis. A missing recommended key is a non-blocking
warning (`rules_engine.template`); a value is only ever filled from a fact. To change a level,
edit the lists here, regenerate `seed_data/platform_templates.json` and bump the version: the
migrate job's `templates load` promotes it with no code change.

Every Amazon name here (`product_type`, attribute names, enum spellings) is believed from the
public SP-API product type definitions, not yet confirmed against a sandbox or a PTD fetch: DW1
and DW2 confirm them, and `templates refresh` (T53) replaces them. The `required_attributes`
match the seeded RuleSets (`rules.seed.json`: `color`, `fabric_type`), so the adapter never
requires what the Rules Engine does not (invariant 2).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from mkos_schemas.jobs import CategoryTemplate

from app.core.category_registry import CategoryRow, Registry, registry, rows

SOURCE: Final = "manual"

# SI2: the seller's own colours and fabrics (gap doc :15); every map target is an allowed value
_EXTRA_COLORS: Final = (
    "Beige",
    "Brown",
    "Charcoal",
    "Coral",
    "Cream",
    "Gold",
    "Lavender",
    "Mint",
    "Multicolor",
    "Mustard",
    "Off White",
    "Olive",
    "Orange",
    "Peach",
    "Purple",
    "Rust",
    "Silver",
    "Teal",
)
_COLOR_SYNONYMS: Final = {
    "multicolour": "Multicolor",
    "multi": "Multicolor",
    "off-white": "Off White",
    "off white": "Off White",
    "mustard yellow": "Mustard",
    "peach puff": "Peach",
}
COLORS: Final = tuple(
    sorted(
        (
            "Black",
            "Blue",
            "Green",
            "Grey",
            "Indigo",
            "Maroon",
            "Navy",
            "Pink",
            "Red",
            "White",
            "Yellow",
            *_EXTRA_COLORS,
        )
    )
)
COLOR_MAP: Final = {
    "navy blue": "Navy",
    "dark blue": "Navy",
    "wine": "Maroon",
    "burgundy": "Maroon",
    "gray": "Grey",
    **_COLOR_SYNONYMS,
}
SIZES: Final = ("XS", "S", "M", "L", "XL", "XXL", "3XL")
SIZE_MAP: Final = {"small": "S", "medium": "M", "large": "L", "2xl": "XXL", "xxxl": "3XL"}
_EXTRA_FABRICS: Final = (
    "Chanderi",
    "Chiffon",
    "Cotton Blend",
    "Cotton Lycra",
    "Crepe",
    "Denim",
    "Georgette",
    "Khadi",
    "Modal",
    "Muslin",
    "Net",
    "Satin",
    "Velvet",
    "Wool",
)
_FABRIC_SYNONYMS: Final = {
    "cotton spandex": "Cotton Lycra",
    "lycra cotton": "Cotton Lycra",
    "poly cotton": "Cotton Blend",
}
FABRICS: Final = tuple(
    sorted(
        (
            "Cotton",
            "Linen",
            "Organic Cotton",
            "Polyester",
            "Rayon",
            "Silk",
            "Viscose",
            *_EXTRA_FABRICS,
        )
    )
)
FABRIC_MAP: Final = {
    "organic cotton blend": "Organic Cotton",
    "poly": "Polyester",
    **_FABRIC_SYNONYMS,
}
# SI2 (AC6): the country of origin. Amazon takes ISO 3166-1 alpha-2 codes (believed; DW1/DW2),
# Flipkart the English name. Each map takes the common names and spellings sellers write.
COUNTRIES: Final = {
    "BD": "Bangladesh",
    "CN": "China",
    "GB": "United Kingdom",
    "ID": "Indonesia",
    "IN": "India",
    "IT": "Italy",
    "LK": "Sri Lanka",
    "NP": "Nepal",
    "PK": "Pakistan",
    "TH": "Thailand",
    "TR": "Turkey",
    "US": "United States",
    "VN": "Vietnam",
}
_COUNTRY_SYNONYMS: Final = {
    "bharat": "IN",
    "hindustan": "IN",
    "prc": "CN",
    "people's republic of china": "CN",
    "uk": "GB",
    "great britain": "GB",
    "britain": "GB",
    "england": "GB",
    "usa": "US",
    "united states of america": "US",
    "america": "US",
    "türkiye": "TR",
    "turkiye": "TR",
    "viet nam": "VN",
}
COUNTRY_CODES: Final = tuple(sorted(COUNTRIES))
COUNTRY_TO_CODE: Final = {
    **{name.casefold(): code for code, name in COUNTRIES.items()},
    **_COUNTRY_SYNONYMS,
}
COUNTRY_NAMES: Final = tuple(sorted(COUNTRIES.values()))
CODE_TO_NAME: Final = {
    **{code.casefold(): name for code, name in COUNTRIES.items()},
    **{k: COUNTRIES[v] for k, v in _COUNTRY_SYNONYMS.items()},
}
SLEEVES: Final = ("Long Sleeve", "Short Sleeve", "Sleeveless", "Three-Quarter Sleeve")
SLEEVE_MAP: Final = {
    "long": "Long Sleeve",
    "full": "Long Sleeve",
    "short": "Short Sleeve",
    "half": "Short Sleeve",
    "sleeveless": "Sleeveless",
    "three_quarter": "Three-Quarter Sleeve",
    "3/4": "Three-Quarter Sleeve",
}
FITS: Final = ("Regular", "Relaxed", "Slim")
NECKS: Final = ("Crew Neck", "Mandarin Collar", "Polo Collar", "Round Neck", "V-Neck")
NECK_MAP: Final = {
    "round": "Round Neck",
    "crew": "Crew Neck",
    "v_neck": "V-Neck",
    "v neck": "V-Neck",
}
THEMES: Final = [["size"], ["color"], ["size", "color"]]
# feedback item 10: optional keys worth adding (search, filters), on the same keys both marketplaces
APPAREL_RECOMMENDED: Final = ("fit", "neckline", "pattern", "sleeve_length")
KURTA_RECOMMENDED: Final = tuple(sorted((*APPAREL_RECOMMENDED, "kurta_type")))


def _enum(
    field: str, allowed: tuple[str, ...], mapping: dict[str, str], req: str
) -> dict[str, Any]:
    return {
        "requirement": req,
        "marketplace_field": field,
        "value_type": "enum",
        "allowed_values": list(allowed),
        "value_map": dict(mapping),
    }


def _text(field: str, req: str = "optional", max_length: int | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {"requirement": req, "marketplace_field": field, "value_type": "text"}
    if max_length is not None:
        spec["max_length"] = max_length
    return spec


def _apparel_specs() -> dict[str, Any]:
    return {
        "color": _enum("color", COLORS, COLOR_MAP, "required"),
        "fabric_type": _enum("material", FABRICS, FABRIC_MAP, "required"),
        "size": _enum("size", SIZES, SIZE_MAP, "optional"),
        "sleeve_length": _enum("sleeve_length_description", SLEEVES, SLEEVE_MAP, "optional"),
        "fit": _enum("fit_type", FITS, {}, "optional"),
        "neckline": _enum("neck_style", NECKS, NECK_MAP, "optional"),
        "pattern": _text("pattern"),
        "country_of_origin": _enum("country_of_origin", COUNTRY_CODES, COUNTRY_TO_CODE, "optional"),
        "number_of_pieces": {
            "requirement": "optional",
            "marketplace_field": "number_of_items",
            "value_type": "number",
        },
        # SI2: seller facts the adapter sends at `facts.<key>` (never AI attributes)
        "fiber_composition": _text("fabric_type"),
        "manufacturer": _text("manufacturer"),
    }


# 18 Nov: Amazon `style` is required for every apparel product type we send (module docstring)
STYLE_SPEC_KEY: Final = "style"


def _with_style(specs: dict[str, Any]) -> dict[str, Any]:
    return {**specs, STYLE_SPEC_KEY: _text("style", "required")}


def _kurta(slug: str) -> dict[str, Any]:
    specs = _with_style(_apparel_specs())
    # the kurta type is the fallback for `style`, never an Amazon field of its own (two values)
    specs["kurta_type"] = {"requirement": "optional", "value_type": "text"}
    return {
        "marketplace": "amazon",
        "category": slug,
        "external_category_id": None,
        "required_attributes": ["color", "fabric_type"],
        "optional_attributes": sorted(
            k for k in specs if k not in ("color", "fabric_type", STYLE_SPEC_KEY)
        ),
        "recommended_attributes": list(KURTA_RECOMMENDED),
        "specs": specs,
        "variation_themes": THEMES,
    }


def _tshirt(slug: str) -> dict[str, Any]:
    specs = _with_style(_apparel_specs())
    specs["product_weight"] = {
        "requirement": "optional",
        "marketplace_field": "item_weight",
        "value_type": "measurement",
        "unit": "grams",
    }
    return {
        "marketplace": "amazon",
        "category": slug,
        "external_category_id": None,
        "required_attributes": ["color", "fabric_type"],
        "optional_attributes": sorted(
            k for k in specs if k not in ("color", "fabric_type", STYLE_SPEC_KEY)
        ),
        "recommended_attributes": list(APPAREL_RECOMMENDED),
        "specs": specs,
        "variation_themes": THEMES,
    }


@dataclass(frozen=True)
class SeedTemplate:
    product_type: str
    version: int
    template: CategoryTemplate


def _first_type(family: str, marketplace: str) -> str:
    """The product type of the first registry row of `family` on `marketplace`."""
    first = next(r for r in rows(registry()) if r.family == family)
    return (
        first.marketplaces.amazon if marketplace == "amazon" else first.marketplaces.flipkart
    ).product_type


KURTA_PRODUCT_TYPE: Final = _first_type("kurta", "amazon")
TSHIRT_PRODUCT_TYPE: Final = _first_type("tshirt", "amazon")


# W3C-08: one builder per registry `family`; each takes the row (its slug, and for bottomwear its
# `family_args` and product types). The registry rows give the product type and version.
_AMAZON_BUILDERS: Final[dict[str, Callable[[CategoryRow], dict[str, Any]]]] = {
    "kurta": lambda r: _kurta(r.slug),
    "tshirt": lambda r: _tshirt(r.slug),
    "lamp": lambda r: _amazon_lamp(r.slug),
    "bottomwear": lambda r: _amazon_bottom(bottomwear(r)),
    "general": lambda r: _general("amazon", r.slug),
}


def seed_templates(reg: Registry | None = None) -> list[SeedTemplate]:
    """One Amazon mapping per registry row, in file order, as the S13 loader takes them (no
    database needed). `reg`: the shipped registry unless given (a fixture in tests)."""
    return [
        SeedTemplate(
            r.marketplaces.amazon.product_type,
            r.marketplaces.amazon.version,
            CategoryTemplate.model_validate(_AMAZON_BUILDERS[r.family](r)),
        )
        for r in rows(registry() if reg is None else reg)
    ]


# ---- S22 T5/T15 (PLAN D4, D7; C7): the Flipkart mappings for the two launch categories ----
#
# Flipkart kurta **version 3** and `tshirts` **version 2** (SI2): version 2 / 1 (S9's v1 content
# plus the Flipkart vertical, each spec's `marketplace_field` and `value_map`) with the same wider
# colour and fabric lists as Amazon, in Flipkart spelling, and the seller-fact specs
# `fiber_composition` (`Fabric Composition`), `manufacturer` (`Manufacturer Details`) and an enum
# `country_of_origin` (English names). Every Flipkart name (vertical, attribute names, enum
# spellings) is believed (spec L10635: canonical `color="navy blue"` -> Flipkart `Colour="Navy
# Blue"`), not confirmed: DW1 and DW2 confirm them. The lamp mapping (A2) is at the end of this
# module. Price and MRP travel as the adapter's own `price` block (SI2 T10), never as a template
# spec; no stock, HSN, package or fulfilment attribute.

FK_COLORS: Final = tuple(
    sorted(
        (
            "Black",
            "Blue",
            "Green",
            "Grey",
            "Indigo",
            "Maroon",
            "Navy Blue",
            "Pink",
            "Red",
            "White",
            "Yellow",
            *_EXTRA_COLORS,
        )
    )
)
FK_COLOR_MAP: Final = {
    "navy blue": "Navy Blue",
    "navy": "Navy Blue",
    "dark blue": "Navy Blue",
    "wine": "Maroon",
    "burgundy": "Maroon",
    "gray": "Grey",
    **_COLOR_SYNONYMS,
}
FK_FABRICS: Final = tuple(
    sorted(
        {
            "Cotton",
            "Cotton Blend",
            "Linen",
            "Polyester",
            "Rayon",
            "Silk",
            "Viscose",
            *_EXTRA_FABRICS,
        }
    )
)
FK_FABRIC_MAP: Final = {
    "organic cotton": "Cotton",
    "organic cotton blend": "Cotton Blend",
    "poly": "Polyester",
    **_FABRIC_SYNONYMS,
}
FK_SLEEVES: Final = ("3/4 Sleeve", "Full Sleeve", "Half Sleeve", "Sleeveless")
FK_SLEEVE_MAP: Final = {
    "long": "Full Sleeve",
    "full": "Full Sleeve",
    "short": "Half Sleeve",
    "half": "Half Sleeve",
    "sleeveless": "Sleeveless",
    "three_quarter": "3/4 Sleeve",
}
FK_NECKS: Final = ("Collared Neck", "Mandarin Collar", "Round Neck", "V-Neck")
FK_NECK_MAP: Final = {
    "round": "Round Neck",
    "crew": "Round Neck",
    "v_neck": "V-Neck",
    "v neck": "V-Neck",
    "polo": "Collared Neck",
}


def _flipkart_apparel_specs() -> dict[str, Any]:
    return {
        "color": _enum("Colour", FK_COLORS, FK_COLOR_MAP, "required"),
        "fabric_type": _enum("Fabric", FK_FABRICS, FK_FABRIC_MAP, "required"),
        "size": _enum("Size", SIZES, SIZE_MAP, "optional"),
        "sleeve_length": _enum("Sleeve", FK_SLEEVES, FK_SLEEVE_MAP, "optional"),
        "fit": _enum("Fit", FITS, {}, "optional"),
        "neckline": _enum("Neck", FK_NECKS, FK_NECK_MAP, "optional"),
        "pattern": _text("Pattern"),
        "country_of_origin": _enum("Country of Origin", COUNTRY_NAMES, CODE_TO_NAME, "optional"),
        "number_of_pieces": {
            "requirement": "optional",
            "marketplace_field": "Number of Contents in Sales Package",
            "value_type": "number",
        },
        # SI2: seller facts the adapter sends at `facts.<key>` (never AI attributes)
        "fiber_composition": _text("Fabric Composition"),
        "manufacturer": _text("Manufacturer Details"),
    }


def _flipkart(
    category: str, extra: dict[str, Any], recommended: tuple[str, ...] = APPAREL_RECOMMENDED
) -> dict[str, Any]:
    specs = {**_flipkart_apparel_specs(), **extra}
    return {
        "marketplace": "flipkart",
        "category": category,
        "external_category_id": None,
        "required_attributes": ["color", "fabric_type"],
        "optional_attributes": sorted(k for k in specs if k not in ("color", "fabric_type")),
        "recommended_attributes": list(recommended),
        "specs": specs,
        "variation_themes": THEMES,
    }


FLIPKART_KURTA_VERTICAL: Final = _first_type("kurta", "flipkart")
FLIPKART_TSHIRT_VERTICAL: Final = _first_type("tshirt", "flipkart")

_FLIPKART_BUILDERS: Final[dict[str, Callable[[CategoryRow], dict[str, Any]]]] = {
    "kurta": lambda r: _flipkart(r.slug, {"kurta_type": _text("Type")}, KURTA_RECOMMENDED),
    "tshirt": lambda r: _flipkart(r.slug, {}),
    "lamp": lambda r: _flipkart_lamp(r.slug),
    "bottomwear": lambda r: _flipkart_bottom(bottomwear(r)),
    "general": lambda r: _general("flipkart", r.slug),
}


def flipkart_seed_templates(reg: Registry | None = None) -> list[SeedTemplate]:
    """One Flipkart mapping per registry row, in file order, as the S13 loader takes them (no
    database needed). `reg`: the shipped registry unless given (a fixture in tests)."""
    return [
        SeedTemplate(
            r.marketplaces.flipkart.product_type,
            r.marketplaces.flipkart.version,
            CategoryTemplate.model_validate(_FLIPKART_BUILDERS[r.family](r)),
        )
        for r in rows(registry() if reg is None else reg)
    ]


# ---- A2 (ai-deps PLAN; C1, C20): the home_decor_lamps mappings ----
#
# Amazon `LAMP` and Flipkart `table_lamp`, both **version 2**: promoted over S9's empty v1 rows
# (left as they are), or over nothing on a database without them (prod). `required_attributes`
# are `color` and `product_dimensions`, the attributes the seeded lamp RuleSets require
# (invariant 2). The lamp keys are canonical dictionary keys; the lamp material is
# `lamp_material`, because `material` is already `fabric_type`'s input alias (C1). A lamp family
# varies by colour only. The product dimensions travel as the seller's text (for example
# "30 x 15 x 15 cm"). Every marketplace name here (product type, vertical, attribute names, enum
# spellings) is believed, not confirmed: DW1 and DW2 confirm them, as for the apparel mappings.

LAMP_PRODUCT_TYPE: Final = _first_type("lamp", "amazon")
FLIPKART_LAMP_VERTICAL: Final = _first_type("lamp", "flipkart")
LAMP_THEMES: Final = [["color"]]
LAMP_REQUIRED: Final = ("color", "product_dimensions")
LAMP_RECOMMENDED: Final = ("lamp_material", "lamp_type", "light_source_type", "shade_material")
LAMP_COLORS: Final = (
    "Beige",
    "Black",
    "Blue",
    "Brass",
    "Bronze",
    "Brown",
    "Copper",
    "Gold",
    "Green",
    "Grey",
    "Red",
    "Silver",
    "White",
    "Yellow",
)
LAMP_COLOR_MAP: Final = {
    "golden": "Gold",
    "antique brass": "Brass",
    "gray": "Grey",
    "off white": "White",
    "cream": "Beige",
}
FK_LAMP_COLORS: Final = (*LAMP_COLORS, "Navy Blue")
FK_LAMP_COLOR_MAP: Final = {**LAMP_COLOR_MAP, "navy blue": "Navy Blue", "navy": "Navy Blue"}


def _lamp(marketplace: str, slug: str, specs: dict[str, Any]) -> dict[str, Any]:
    return {
        "marketplace": marketplace,
        "category": slug,
        "external_category_id": None,
        "required_attributes": list(LAMP_REQUIRED),
        "optional_attributes": sorted(k for k in specs if k not in LAMP_REQUIRED),
        "recommended_attributes": list(LAMP_RECOMMENDED),
        "specs": specs,
        "variation_themes": LAMP_THEMES,
    }


# product_dimensions goes out as one text value, a stopgap: the dictionary declares it a measure in
# cm, and Amazon's item_dimensions is likely structured (length, width, height, each with a unit).
# DW1/DW2 confirm the shape; a structured one needs a multi-part measurement in the adapter.
def _amazon_lamp(slug: str) -> dict[str, Any]:
    return _lamp(
        "amazon",
        slug,
        {
            "color": _enum("color", LAMP_COLORS, LAMP_COLOR_MAP, "required"),
            "product_dimensions": _text("item_dimensions", "required"),
            "lamp_type": _text("lamp_type"),
            "lamp_material": _text("material"),
            "shade_material": _text("shade_material"),
            "light_source_type": _text("light_source_type"),
            "country_of_origin": _text("country_of_origin"),
        },
    )


def _flipkart_lamp(slug: str) -> dict[str, Any]:
    return _lamp(
        "flipkart",
        slug,
        {
            "color": _enum("Colour", FK_LAMP_COLORS, FK_LAMP_COLOR_MAP, "required"),
            "product_dimensions": _text("Dimensions", "required"),
            "lamp_type": _text("Type"),
            "lamp_material": _text("Material"),
            "shade_material": _text("Shade Material"),
            "light_source_type": _text("Bulb Type"),
            "country_of_origin": _text("Country of Origin"),
        },
    )


# ---- Client feedback 17 Nov (P1-A): the bottomwear mappings ----
#
# Five new categories, each **version 1** on both marketplaces, so no existing row moves. Built
# from canonical dictionary keys only, with no sleeve_length or neckline. The waist categories
# take waist sizes (26-44 in inches, "32W" reads as "32"); every one also takes the letter sizes,
# so a seller who sizes track pants or skirts S-XL is never refused. Required attributes are
# color and fabric_type, the same as tshirts and the seeded RuleSets (invariant 2).
#
# Every Amazon product type (PANTS, SHORTS, SKIRT), Flipkart vertical and attribute name here is
# believed, not confirmed: no product type definition is stored for them yet, so Amazon check and
# publish refuse these categories (`adapters/amazon/mapping.py`) until the owner's PTD refresh.

WAIST_MAP: Final = {f"{n}w": str(n) for n in range(26, 46, 2)} | {
    f"w{n}": str(n) for n in range(26, 46, 2)
}
BOTTOM_FITS: Final = ("Loose", "Regular", "Relaxed", "Slim")
BOTTOM_RECOMMENDED: Final = ("fit", "leg_style", "pattern", "rise")


@dataclass(frozen=True)
class Bottomwear:
    category: str
    amazon_type: str
    flipkart_vertical: str
    sizes: tuple[str, ...]
    extra_keys: tuple[str, ...] = ()
    recommended: tuple[str, ...] = BOTTOM_RECOMMENDED


# W3C-08: each bottomwear row's sizes, extra keys and recommended keys are its registry
# `family_args` (app/core/data/category_registry.json), in the order the templates list them.
# marketplace field per bottomwear key: (Amazon, Flipkart)
_BOTTOM_FIELDS: Final = {
    "rise": ("rise_style", "Rise"),
    "leg_style": ("leg_style", "Leg Style"),
    "closure": ("closure_type", "Closure"),
    "waist_style": ("waist_style", "Waistband"),
    "stretch": ("fabric_stretchability", "Stretchable"),
    "wash": ("finish_type", "Wash"),
    "distressed": ("special_feature", "Distressed"),
}


def bottomwear(row: CategoryRow) -> Bottomwear:
    """The bottomwear builder's arguments for a registry row of the bottomwear family."""
    args = row.family_args
    if args is None:
        raise ValueError(f"{row.slug}: a bottomwear row needs family_args")
    unknown = [k for k in args.extra_keys if k not in _BOTTOM_FIELDS]
    if unknown:
        raise ValueError(f"{row.slug}: unknown bottomwear keys {unknown}")
    return Bottomwear(
        row.slug,
        row.marketplaces.amazon.product_type,
        row.marketplaces.flipkart.product_type,
        args.sizes,
        args.extra_keys,
        args.recommended,
    )


BOTTOMWEAR: Final = tuple(bottomwear(r) for r in rows(registry()) if r.family == "bottomwear")
BOTTOMWEAR_CATEGORIES: Final = frozenset(b.category for b in BOTTOMWEAR)


def _bottomwear_specs(b: Bottomwear, *, flipkart: bool) -> dict[str, Any]:
    """The bottomwear specs on one marketplace: the shared apparel specs without the topwear
    keys, the bottomwear sizes and fits, and the bottomwear keys as text."""
    base = _flipkart_apparel_specs() if flipkart else _apparel_specs()
    specs = {k: v for k, v in base.items() if k not in ("sleeve_length", "neckline")}
    size_map = {k: v for k, v in {**SIZE_MAP, **WAIST_MAP}.items() if v in b.sizes}
    specs["size"] = _enum("Size" if flipkart else "size", b.sizes, size_map, "optional")
    specs["fit"] = _enum("Fit" if flipkart else "fit_type", BOTTOM_FITS, {}, "optional")
    keys = ("rise", "leg_style", "closure", "waist_style", "stretch", *b.extra_keys)
    for key in keys:
        specs[key] = _text(_BOTTOM_FIELDS[key][1 if flipkart else 0])
    return specs


def _bottom(b: Bottomwear, marketplace: str, specs: dict[str, Any]) -> dict[str, Any]:
    return {
        "marketplace": marketplace,
        "category": b.category,
        "external_category_id": None,
        "required_attributes": ["color", "fabric_type"],
        "optional_attributes": sorted(
            k for k in specs if k not in ("color", "fabric_type", STYLE_SPEC_KEY)
        ),
        "recommended_attributes": list(b.recommended),
        "specs": specs,
        "variation_themes": THEMES,
    }


def _amazon_bottom(b: Bottomwear) -> dict[str, Any]:
    return _bottom(b, "amazon", _with_style(_bottomwear_specs(b, flipkart=False)))


def _flipkart_bottom(b: Bottomwear) -> dict[str, Any]:
    return _bottom(b, "flipkart", _bottomwear_specs(b, flipkart=True))


# ---- Any clothing category (slice 1): the general mapping ----
#
# `other_clothing` holds clothing whose real marketplace type nobody has confirmed yet, so its
# template is for drafting only. It lists canonical dictionary keys the seller may fill, all
# optional, and names no marketplace field and no allowed value: nothing here is known about the
# marketplace's format. An adapter reads a template with no `marketplace_field` as not mapped
# (`adapters/*/mapping.is_mapped`), so check, approve and publish refuse it
# (`CATEGORY_NOT_MAPPED`) on both marketplaces, whatever the product type says.

GENERAL_KEYS: Final = (
    "closure",
    "color",
    "country_of_origin",
    "fabric_type",
    "fiber_composition",
    "fit",
    "garment_length",
    "hood",
    "insulation",
    "manufacturer",
    "neckline",
    "number_of_pieces",
    "pattern",
    "rise",
    "size",
    "sleeve_length",
    "waist_style",
    "wash_care",
)
_GENERAL_NUMBERS: Final = frozenset({"number_of_pieces"})


def _general(marketplace: str, slug: str) -> dict[str, Any]:
    return {
        "marketplace": marketplace,
        "category": slug,
        "external_category_id": None,
        "required_attributes": [],
        "optional_attributes": list(GENERAL_KEYS),
        "recommended_attributes": [],
        "specs": {
            key: {
                "requirement": "optional",
                "value_type": "number" if key in _GENERAL_NUMBERS else "text",
            }
            for key in GENERAL_KEYS
        },
        "variation_themes": THEMES,
    }
