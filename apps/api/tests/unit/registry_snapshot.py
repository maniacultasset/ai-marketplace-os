"""W3C-02: the byte-identity snapshot of today's category outputs (a test helper).

`render()` serialises every category output the registry refactor (W3C-03..09) touches, through
the public names that survive it: labels, groups, the lamps switch, HSN, SKU codes, package
ranges, size profiles, honesty words, the `seller_facts` kurta check, the Amazon and Flipkart
adapter constants, the category picker and classify offers, the needs per marketplace, and the
generated templates and RuleSets as sha256 digests. `text()` is the committed golden's exact
bytes (`tests/fixtures/registry/category_outputs.json`).

Key order: the per-slug maps are written sorted (no caller iterates them; only `.get` reads
them). Order is kept where a caller reads it: `GROUP_WORDS` (its key order is the order
`word_groups` answers in), size lists, template and RuleSet lists, offers and picker items.

Regenerate by hand only when a reviewed change is meant to move an output:
`uv run --frozen python -m tests.unit.registry_snapshot` (from `apps/api`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

API = Path(__file__).resolve().parents[2]
REPO = API.parents[1]
GOLDEN = API / "tests" / "fixtures" / "registry" / "category_outputs.json"
TEMPLATES_FILE = API / "app" / "db" / "seed_data" / "platform_templates.json"
RULES_FILE = REPO / "packages" / "schemas" / "fixtures" / "rules.seed.json"
# slugs no registry row has: the fallbacks (words, "other", GEN, the default range, no size step)
PROBES = ("new_thing_x", "home_decor_vases", "uncategorized", "")
HONESTY_TEXTS = (
    "Slim fit denim jeans",
    "Cotton kurta with palazzo pants",
    "Short sleeve t-shirt",
    "Short kurta",
    "Table top lamp, top quality",
    "Polo t-shirt and track pants",
    "Silk saree",
    "Men's shirt",
    "Hoodie",
    "Ceramic vase",
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, tuple | list):
        return [_plain(v) for v in value]
    if isinstance(value, frozenset | set):
        return sorted(_plain(v) for v in value)
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    return value


def _sorted_map(mapping: Mapping[Any, Any]) -> dict[str, Any]:
    """A mapping with its keys sorted (a `None` key reads as "null")."""
    return {("null" if k is None else str(k)): _plain(mapping[k]) for k in sorted(mapping, key=str)}


def _templates() -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = json.loads(TEMPLATES_FILE.read_text(encoding="utf-8"))
    return loaded


def _slugs() -> list[str]:
    return list(dict.fromkeys(e["template"]["category"] for e in _templates()))


def _settings(lamps: bool) -> Any:
    from app.core.config import Settings

    return Settings(_env_file=None, app_env="local", category_lamps_enabled=lamps)


def _per_slug(slug: str) -> dict[str, Any]:
    from app.services.catalog_categories import category_group, category_label
    from app.services.category_gate import category_enabled
    from app.services.hsn_suggest import suggest_hsn
    from app.services.package_sense import range_for
    from app.services.size_profiles import profile_for
    from app.services.sku_help import category_code

    hsn = suggest_hsn(slug, None)
    return {
        "label": category_label(slug),
        "group": category_group(slug),
        "enabled_lamps_off": category_enabled(slug, _settings(False)),
        "enabled_lamps_on": category_enabled(slug, _settings(True)),
        "hsn": None if hsn is None else _plain(hsn),
        "hsn_when_set": suggest_hsn(slug, "6109"),
        "sku_code": category_code(slug),
        "package_range": _plain(range_for(slug)),
        "size_profile": _plain(profile_for(slug)),
    }


def _style_checks() -> dict[str, Any]:
    """`seller_facts.style_value` over every Amazon and Flipkart template, with the seller's
    `kurta_type`, `fit`, `neckline` and `leg_style` (the kurta check takes `kurta_type`)."""
    from app.core.resolved_facts import ProductFacts, ResolvedFact
    from app.services.seller_facts import style_value
    from mkos_schemas.jobs import CategoryTemplate

    cases = {
        "kurta_type_only": {"kurta_type": "Straight"},
        "kurta_type_and_fit": {"kurta_type": "Anarkali", "fit": "Regular"},
        "fit_only": {"fit": "Slim"},
        "neckline_and_fit": {"neckline": "Round Neck", "fit": "Regular"},
        "leg_style_and_fit": {"leg_style": "Straight", "fit": "Slim"},
        "none": {},
    }
    out: dict[str, Any] = {}
    for entry in _templates():
        template = CategoryTemplate.model_validate(entry["template"])
        key = f"{template.marketplace}:{template.category}"
        results: dict[str, Any] = {}
        for name, attrs in cases.items():
            facts = ProductFacts(
                product_id=uuid.UUID(int=1),
                sku="SKU-1",
                level="standalone",
                attributes={
                    k: ResolvedFact(key=k, value=v, source="seller") for k, v in attrs.items()
                },
            )
            value = style_value(facts, template)
            results[name] = None if value is None else list(value)
        out[key] = results
    return out


def _needs() -> dict[str, Any]:
    from app.services.requirements import NEEDS, needs_for

    out: dict[str, Any] = {}
    for entry in _templates():
        t = entry["template"]
        for marketplace in NEEDS:
            if marketplace.value != t["marketplace"]:
                continue
            required = tuple(t["required_attributes"])
            out[f"{t['marketplace']}:{t['category']}"] = list(
                needs_for(marketplace, t["category"], required)
            )
    for marketplace in NEEDS:
        for probe in PROBES[:1]:
            out[f"{marketplace.value}:{probe}"] = list(needs_for(marketplace, probe))
    return out


@dataclass
class _Repo:
    categories: list[Any]

    async def current_categories(self) -> list[Any]:
        return self.categories


@dataclass
class _Uow:
    templates: _Repo


def _offers() -> dict[str, Any]:
    """`category_gate` offers and classify options over a fake repository holding one current
    category per slug (the Amazon template's keys), with lamps off and on."""
    from app.repositories.templates import CurrentCategory
    from app.services.category_gate import category_offers, classify_options, pickable

    rows = []
    for entry in _templates():
        t = entry["template"]
        if t["marketplace"] != "amazon":
            continue
        keys = (*t["required_attributes"], *t["recommended_attributes"], *t["optional_attributes"])
        rows.append(
            CurrentCategory(
                category=t["category"],
                version=entry["version"],
                required_attributes=tuple(t["required_attributes"]),
                attribute_keys=tuple(dict.fromkeys(keys)),
            )
        )
    uow = _Uow(_Repo(rows))
    out: dict[str, Any] = {}
    for lamps in (False, True):
        settings = _settings(lamps)
        offers = asyncio.run(category_offers(uow, settings))
        out[f"lamps_{'on' if lamps else 'off'}"] = {
            "offers": [_plain(o) for o in offers],
            "options": [o.model_dump(mode="json") for o in classify_options(offers)],
            "pickable": {
                slug: asyncio.run(pickable(uow, slug, settings)) for slug in [*_slugs(), *PROBES]
            },
        }
    return out


def _picker() -> dict[str, Any]:
    """`catalog_categories.build_categories` over the current templates, lamps off and on."""
    from app.repositories.templates import CurrentMapping
    from app.services.catalog_categories import build_categories, type_name

    mappings = [
        CurrentMapping(
            marketplace=e["template"]["marketplace"],
            category=e["template"]["category"],
            version=e["version"],
            product_type=e["product_type"],
            external_category_id=e["template"]["external_category_id"],
        )
        for e in _templates()
    ]
    types = {(e["template"]["marketplace"], e["product_type"]) for e in _templates()}
    names = {f"{mp}:{pt}": type_name(mp, pt) for mp, pt in sorted(types)}
    names |= {f"{mp}:NEW_TYPE_X": type_name(mp, "NEW_TYPE_X") for mp in ("amazon", "flipkart")}
    return {
        "lamps_off": _plain(build_categories(mappings, _settings(False))),
        "lamps_on": _plain(build_categories(mappings, _settings(True))),
        "type_names": names,
    }


def _honesty() -> dict[str, Any]:
    from app.services.category_honesty import GROUP_WORDS, LOOKS_LIKE_GROUPS, word_groups

    return {
        "GROUP_WORDS": [[group, list(words)] for group, words in GROUP_WORDS.items()],
        "LOOKS_LIKE_GROUPS": sorted(LOOKS_LIKE_GROUPS),
        "word_groups": {text: word_groups([text]) for text in HONESTY_TEXTS},
        "word_groups_joined": word_groups(HONESTY_TEXTS),
    }


def _constants() -> dict[str, Any]:
    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart
    from app.services import catalog_categories, hsn_suggest, package_sense, size_profiles, sku_help
    from app.services.category_gate import LAMPS

    consts: dict[str, Any] = {
        "catalog_categories.CATEGORY_LABELS": catalog_categories.CATEGORY_LABELS,
        "catalog_categories.CATEGORY_GROUPS": catalog_categories.CATEGORY_GROUPS,
        "hsn_suggest.HSN_BY_CATEGORY": hsn_suggest.HSN_BY_CATEGORY,
        "sku_help.CATEGORY_CODES": sku_help.CATEGORY_CODES,
        "package_sense.RANGES": package_sense.RANGES,
        "size_profiles.load()": size_profiles.load(),
        "amazon.EXTRA_NEEDS": amazon.EXTRA_NEEDS,
        "amazon.PRODUCT_TYPE_NAMES": amazon.PRODUCT_TYPE_NAMES,
        "flipkart.EXTRA_NEEDS": flipkart.EXTRA_NEEDS,
        "flipkart.PRODUCT_TYPE_NAMES": flipkart.PRODUCT_TYPE_NAMES,
    }
    out: dict[str, Any] = {name: _sorted_map(value) for name, value in consts.items()}
    out["container_types"] = {name: type(value).__name__ for name, value in consts.items()}
    out["package_sense.DEFAULT_RANGE"] = _plain(package_sense.DEFAULT_RANGE)
    out["amazon.AUDIENCE_PRODUCT_TYPES"] = sorted(amazon.AUDIENCE_PRODUCT_TYPES)
    out["amazon.PTD_REQUIRED_PRODUCT_TYPES"] = sorted(amazon.PTD_REQUIRED_PRODUCT_TYPES)
    out["amazon.PTD_REQUIRED_MESSAGE"] = amazon.PTD_REQUIRED_MESSAGE
    out["category_gate.LAMPS"] = LAMPS
    out["sku_help.NO_CATEGORY"] = sku_help.NO_CATEGORY
    return out


def _ptd_guard() -> dict[str, Any]:
    """Per Amazon template: whether its product type waits for a stored definition (the guard
    `amazon.mapping._awaits_definition` applies with no stored definition)."""
    from app.adapters.amazon import constants as amazon

    return {
        e["template"]["category"]: e["product_type"] in amazon.PTD_REQUIRED_PRODUCT_TYPES
        for e in _templates()
        if e["template"]["marketplace"] == "amazon"
    }


def _generated() -> dict[str, Any]:
    from app.db.seed_ops import render_platform_templates

    rendered = render_platform_templates()
    entries = json.loads(rendered)
    rules_bytes = RULES_FILE.read_bytes()
    rule_sets = json.loads(rules_bytes)
    return {
        "platform_templates.json": _sha(TEMPLATES_FILE.read_bytes()),
        "render_platform_templates()": _sha(rendered.encode("utf-8")),
        "templates": [
            [
                f"{e['template']['marketplace']}:{e['template']['category']}:v{e['version']}",
                e["product_type"],
                _sha(json.dumps(e, indent=2, ensure_ascii=False).encode("utf-8")),
            ]
            for e in entries
        ],
        "rules.seed.json": _sha(rules_bytes),
        "rule_sets": [
            [
                f"{s['marketplace']}:{s['category']}",
                len(s["rules"]),
                _sha(json.dumps(s, indent=2, ensure_ascii=False).encode("utf-8")),
            ]
            for s in rule_sets
        ],
    }


def render() -> dict[str, Any]:
    slugs = _slugs()
    return {
        "slugs": slugs,
        "per_slug": {slug: _per_slug(slug) for slug in [*slugs, *PROBES]},
        "constants": _constants(),
        "honesty": _honesty(),
        "seller_facts.style_value": _style_checks(),
        "requirements.needs_for": _needs(),
        "amazon.ptd_guard_without_definition": _ptd_guard(),
        "category_gate": _offers(),
        "catalog_categories": _picker(),
        "generated": _generated(),
    }


def text() -> str:
    """`render()` as the golden's bytes: 2-space JSON, one trailing newline."""
    return json.dumps(render(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":  # pragma: no cover - the regeneration command, run by hand
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(text(), encoding="utf-8")
