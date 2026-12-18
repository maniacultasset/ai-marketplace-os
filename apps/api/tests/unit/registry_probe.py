"""W3C-10: the data-only add probe (a test helper, run as a subprocess from `apps/api`).

`python -m tests.unit.registry_probe <registry.json>` points `category_registry.REGISTRY_PATH` at
the given file before any consumer is imported, so every module-level constant is built from it,
exactly as the shipped file builds them. It then prints, as JSON on stdout: what each consumer
gives every registry row, the Amazon and Flipkart templates and RuleSets the generators emit,
the Amazon send state of each row's type, the registry meta checks (W3C-11) on that output,
and the byte-identity snapshot of today's outputs
(`registry_snapshot.render()`). It writes no file. No env var and no production hook: the lazy
loader is enough.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class _Repo:
    categories: list[Any]

    async def current_categories(self) -> list[Any]:
        return self.categories


@dataclass
class _Uow:
    templates: _Repo


def _settings(lamps: bool) -> Any:
    from app.core.config import Settings

    return Settings(_env_file=None, app_env="local", category_lamps_enabled=lamps)


def probe() -> dict[str, Any]:
    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart
    from app.core import category_registry as cr
    from app.db.seed_ops import platform_template_loads
    from app.db.seed_rules import RULES_SEED_PATH, render_rule_sets, template_required
    from app.repositories.templates import CurrentCategory
    from app.services import photo_views
    from app.services.catalog_categories import category_group, category_label
    from app.services.category_gate import category_enabled, category_offers
    from app.services.hsn_suggest import HSN_BY_CATEGORY
    from app.services.package_sense import RANGES
    from app.services.requirements import needs_for
    from app.services.size_profiles import profile_for
    from app.services.sku_help import CATEGORY_CODES
    from mkos_schemas.enums import Marketplace
    from tests.unit.registry_meta import problems, rule_sets_of
    from tests.unit.registry_snapshot import render

    reg = cr.registry()
    loads = platform_template_loads()
    templates = {(t.template.marketplace.value, t.template.category): t for t in loads}
    rows: dict[str, Any] = {}
    for row in cr.rows(reg):
        out: dict[str, Any] = {
            "label": category_label(row.slug),
            "group": category_group(row.slug),
            "enabled_lamps_off": category_enabled(row.slug, _settings(False)),
            "hsn": HSN_BY_CATEGORY.get(row.slug),
            "sku_code": CATEGORY_CODES.get(row.slug),
            "package_range": row.slug in RANGES,
            "size_profile": profile_for(row.slug) is not None,
            "amazon_extra_needs": list(amazon.EXTRA_NEEDS.get(row.slug, ())),
            "send_state": cr.send_state(reg, "amazon", row.marketplaces.amazon.product_type),
            "ptd_required": row.marketplaces.amazon.product_type
            in amazon.PTD_REQUIRED_PRODUCT_TYPES,
            "audience": row.marketplaces.amazon.product_type in amazon.AUDIENCE_PRODUCT_TYPES,
        }
        for marketplace, names in (
            (Marketplace.AMAZON, amazon.PRODUCT_TYPE_NAMES),
            (Marketplace.FLIPKART, flipkart.PRODUCT_TYPE_NAMES),
        ):
            mp = marketplace.value
            load = templates.get((mp, row.slug))
            out[mp] = {
                "template": (
                    None
                    if load is None
                    else [load.product_type, load.version, list(load.template.required_attributes)]
                ),
                "type_name": names.get(getattr(row.marketplaces, mp).product_type),
                "photo_checklist": len(photo_views.checklist(marketplace, row.slug)),
                "needs": list(
                    needs_for(
                        marketplace,
                        row.slug,
                        () if load is None else tuple(load.template.required_attributes),
                    )
                ),
            }
        rows[row.slug] = out
    current = [
        CurrentCategory(
            category=t.template.category,
            version=t.version,
            required_attributes=tuple(t.template.required_attributes),
            attribute_keys=tuple(t.template.specs),
        )
        for t in loads
        if t.template.marketplace.value == "amazon"
    ]
    offers = asyncio.run(category_offers(_Uow(_Repo(current)), _settings(False)))
    committed = json.loads(RULES_SEED_PATH.read_text(encoding="utf-8"))
    rule_sets = json.loads(render_rule_sets(committed, reg))
    return {
        "rows": rows,
        "offers": [o.category for o in offers],
        "templates": [
            [t.template.marketplace.value, t.template.category, t.product_type, t.version]
            for t in loads
        ],
        "rule_sets": [
            {
                "key": [s["marketplace"], s["category"]],
                "ids": [r["id"] for r in s["rules"]],
                "required": sorted(
                    r["rule_def"]["attribute"]
                    for r in s["rules"]
                    if r["rule_def"]["type"] == "required_attribute"
                ),
            }
            for s in rule_sets
        ],
        # W3C-11: the registry meta checks on what the generators emitted
        "meta": problems(
            reg,
            {
                key: (t.product_type, t.version, frozenset(template_required(t.template)))
                for key, t in templates.items()
            },
            rule_sets_of(rule_sets),
        ),
        "snapshot": render(),
    }


def main(path: str) -> None:
    from app.core import category_registry as cr

    cr.REGISTRY_PATH = Path(path)  # type: ignore[misc]  # the probe's only hook: before any read
    cr.registry.cache_clear()
    sys.stdout.write(json.dumps(probe(), ensure_ascii=False))


if __name__ == "__main__":  # pragma: no cover - run as a subprocess by the test
    main(sys.argv[1])
