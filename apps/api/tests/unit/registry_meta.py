"""W3C-11 (PLAN AC9): the registry meta checks, as pure functions over plain data (a test helper).

`problems(reg, templates, rule_sets)` names every registry row that is not complete on both
marketplaces: its template at the row's version (with the row's product type), a RuleSet whose
required attributes equal the template's (`seed_rules.template_required`, invariant 2), HSN and
SKU code (no HSN only for the general family), a size profile key in `size_profiles.json` (none only
for the lamp and general families), a photo
checklist, and extra needs that are attribute dictionary keys. The data-only add probe runs the
same checks on its output (`test_registry_add_category.py`).

`availability_problems(matrix, reg, released)` checks the launch matrix's category availability
against the registry: `draft` needs a registry row (its V1 template drafts it), `available` a
registry row and a released pack. `not_available` and `unknown` claim nothing.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import mkos_schemas
from app.core import category_registry as cr

API = Path(__file__).resolve().parents[2]
REPO = API.parents[1]
TEMPLATES_FILE = API / "app" / "db" / "seed_data" / "platform_templates.json"
MATRIX_FILE = REPO / "docs" / "v2" / "launch-matrix.json"
DICTIONARY = Path(mkos_schemas.__file__).resolve().parent / "data" / "attribute_dictionary.json"

# (marketplace, slug) -> (product type, version, the template's required keys)
Templates = Mapping[tuple[str, str], tuple[str, int, frozenset[str]]]
# (marketplace, slug) -> the RuleSet's required attributes
RuleSets = Mapping[tuple[str, str], frozenset[str]]


def dictionary_keys() -> frozenset[str]:
    data = json.loads(DICTIONARY.read_text(encoding="utf-8"))
    return frozenset(row["key"] for row in data["attributes"])


def committed_templates() -> Templates:
    from app.db.seed_rules import template_required
    from mkos_schemas.jobs import CategoryTemplate

    out: dict[tuple[str, str], tuple[str, int, frozenset[str]]] = {}
    for entry in json.loads(TEMPLATES_FILE.read_text(encoding="utf-8")):
        template = CategoryTemplate.model_validate(entry["template"])
        key = (template.marketplace.value, template.category)
        out[key] = (entry["product_type"], entry["version"], frozenset(template_required(template)))
    return out


def rule_sets_of(sets: list[dict[str, Any]]) -> RuleSets:
    return {
        (s["marketplace"], s["category"]): frozenset(
            r["rule_def"]["attribute"]
            for r in s["rules"]
            if r["rule_def"]["type"] == "required_attribute"
        )
        for s in sets
    }


def committed_rule_sets() -> RuleSets:
    from app.db.seed_rules import RULES_SEED_PATH

    return rule_sets_of(json.loads(RULES_SEED_PATH.read_text(encoding="utf-8")))


def problems(reg: cr.Registry, templates: Templates, rule_sets: RuleSets) -> list[str]:
    from app.services import photo_views
    from app.services.size_profiles import load
    from mkos_schemas.enums import Marketplace

    profiles = load()
    keys = dictionary_keys()
    found: list[str] = []
    for row in cr.rows(reg):
        for mp in cr.MARKETPLACES:
            mapping = getattr(row.marketplaces, mp)
            template = templates.get((mp, row.slug))
            if template is None or template[:2] != (mapping.product_type, mapping.version):
                found.append(
                    f"{row.slug}: no {mp} template {mapping.product_type} v{mapping.version}"
                )
                continue
            required = rule_sets.get((mp, row.slug))
            if required is None:
                found.append(f"{row.slug}: no {mp} RuleSet")
            elif required != template[2]:
                found.append(
                    f"{row.slug}: {mp} RuleSet requires {sorted(required)}, "
                    f"the template {sorted(template[2])}"
                )
            if not photo_views.checklist(Marketplace(mp), row.slug):
                found.append(f"{row.slug}: no {mp} photo checklist")
            unknown = sorted(set(getattr(row.extra_needs, mp)) - keys)
            if unknown:
                found.append(f"{row.slug}: {mp} extra needs {unknown} are not dictionary keys")
        if (not row.hsn and row.family != "general") or not row.sku_code:
            found.append(f"{row.slug}: no HSN or SKU code")
        if row.size_profile is None:
            if row.family not in ("lamp", "general"):
                found.append(
                    f"{row.slug}: no size profile (only the lamp and general families have none)"
                )
        elif row.size_profile not in profiles:
            found.append(f"{row.slug}: size profile {row.size_profile!r} is not in size_profiles")
    return found


def matrix() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(MATRIX_FILE.read_text(encoding="utf-8"))
    return data


def availability_problems(
    launch: Mapping[str, Any], reg: cr.Registry, released: Collection[str]
) -> list[str]:
    """`released`: the slugs with a released category pack."""
    found: list[str] = []
    for cat in launch["categories"]:
        slug, availability = cat["id"], cat["availability"]
        if availability in ("not_available", "unknown"):
            continue
        if cr.row(reg, slug) is None:
            found.append(f"{slug}: {availability} but no registry row")
        if availability == "available" and slug not in released:
            found.append(f"{slug}: available but no released pack")
        if availability not in ("draft", "available"):
            found.append(f"{slug}: unknown availability {availability!r}")
    return found
