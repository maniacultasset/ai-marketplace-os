"""W3C-09: the platform RuleSets file (`packages/schemas/fixtures/rules.seed.json`) from the
registry.

`render_rule_sets(existing, reg)` keeps every committed set as it is, in order, then appends, for
each registry row with `rules_from` and no set yet, a copy of the `rules_from` row's set on each
marketplace. The copy keeps everything but the category and the rule ids (CODE-PLAN B5): a source
id `5eed0000-0000-4000-8000-{mp}{cat}{suffix}` (`mp` 0001 Amazon or 0002 Flipkart) keeps its `mp`
and its 4-digit suffix and takes the new row's `rule_index` as `{cat}` (`{:04x}`); any other
source id (the #218 `...0007...` rules) becomes `uuid5(<source rule id>, <slug>)`. Both are
stable across runs, and an id that is already taken is refused. On Amazon, when the new row's product type differs from the type the source rules
were read from, the policy title says the new type is assumed the same until its definition is
stored (the #214 wording). No row has `rules_from` today, so the committed file renders byte for
byte. A new row's sets are reviewed like any data change; the ids of existing sets never move.

Pure: stdlib, the registry and the template model only (no I/O beyond the path constant).
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from mkos_schemas.jobs import CategoryTemplate

from app.core.category_registry import MARKETPLACES, CategoryRow, Registry, row, rows

__all__ = ["RULES_SEED_PATH", "render_rule_sets", "template_required"]

_RULES_SEED: Final = "packages/schemas/fixtures/rules.seed.json"
# a seeded rule id: marketplace field (0001|0002), category field, fixed per-kind suffix (B5)
_SEEDED_ID: Final = re.compile(r"^(5eed0000-0000-4000-8000-000[12])[0-9a-f]{4}([0-9a-f]{4})$")
_TITLE: Final = re.compile(
    r"^(Amazon LISTING product type definition) \(([A-Z_]+)(?:; [A-Z_]+ assumed the same until "
    r"stored)?\)$"
)


def _seed_path(here: Path) -> Path:
    """The repo's platform RuleSets file: the nearest parent that holds it (the rule
    `app.cli.RULES_SEED_PATH` follows; a test pins the two equal)."""
    for parent in here.parents:
        if (parent / _RULES_SEED).is_file():
            return parent / _RULES_SEED
    return here.parents[4] / _RULES_SEED


RULES_SEED_PATH: Final = _seed_path(Path(__file__).resolve())


def template_required(template: CategoryTemplate) -> set[str]:
    """The keys a template requires: its `required_attributes` and every spec marked required
    (Amazon apparel requires `style` through its spec only). The RuleSets require the same set
    (invariant 2)."""
    return set(template.required_attributes) | {
        key for key, spec in template.specs.items() if spec.requirement == "required"
    }


def _title(title: Any, new_type: str) -> Any:
    match = _TITLE.fullmatch(title) if isinstance(title, str) else None
    if match is None:
        return title
    head, stored = match.group(1), match.group(2)
    if stored == new_type:
        return f"{head} ({stored})"
    return f"{head} ({stored}; {new_type} assumed the same until stored)"


def _rule_id(source_id: str, target: CategoryRow) -> str:
    """The copied rule's id (module docstring): the category field set to `rule_index`, or
    `uuid5(source, slug)` for a source id off the seeded pattern."""
    match = _SEEDED_ID.fullmatch(source_id)
    if match is None:
        return str(uuid.uuid5(uuid.UUID(source_id), target.slug))
    if target.rule_index > 0xFFFF:
        raise ValueError(f"{target.slug}: rule_index {target.rule_index} does not fit the id field")
    return f"{match.group(1)}{target.rule_index:04x}{match.group(2)}"


def _copy(
    source: dict[str, Any], target: CategoryRow, marketplace: str, taken: set[str]
) -> dict[str, Any]:
    added = copy.deepcopy(source)
    added["category"] = target.slug
    new_type = getattr(target.marketplaces, marketplace).product_type
    for rule in added["rules"]:
        rule_id = _rule_id(rule["id"], target)
        if rule_id in taken:
            raise ValueError(f"{target.slug}: rule id {rule_id} collides with an existing rule")
        taken.add(rule_id)
        rule["id"] = rule_id
        rule["category"] = target.slug
        if marketplace == "amazon":
            policy = rule.get("rule_def", {}).get("policy_ref")
            if isinstance(policy, dict) and "title" in policy:
                policy["title"] = _title(policy["title"], new_type)
    return added


def render_rule_sets(existing: Sequence[dict[str, Any]], reg: Registry) -> str:
    """The RuleSets file: `existing` unchanged, then the appended copies (module docstring), as
    2-space JSON with one trailing newline."""
    out = [copy.deepcopy(s) for s in existing]
    have = {(s["marketplace"], s["category"]) for s in out}
    taken = {r["id"] for s in out for r in s["rules"]}
    for target in rows(reg):
        if target.rules_from is None:
            continue
        source_row = row(reg, target.rules_from)
        if source_row is None:  # pragma: no cover - the registry validator refuses it
            raise ValueError(f"{target.slug}: rules_from {target.rules_from!r} is not a row")
        for marketplace in MARKETPLACES:
            if (marketplace, target.slug) in have:
                continue
            sources = [
                s
                for s in out
                if (s["marketplace"], s["category"]) == (marketplace, source_row.slug)
            ]
            if len(sources) != 1:
                raise ValueError(
                    f"{target.slug}: no single {marketplace} RuleSet for {source_row.slug}"
                )
            out.append(_copy(sources[0], target, marketplace, taken))
            have.add((marketplace, target.slug))
    return json.dumps(out, indent=2, ensure_ascii=False) + "\n"
