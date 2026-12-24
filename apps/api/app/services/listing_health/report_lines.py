"""A stored report as a person reads it: one line for a sentence said once per variant.

The marketplace check names a missing fact on the style and on each variant, so a family of four
without a manufacturer holds the same evidence five times. `one_line_each` keeps the first and
says which SKUs share it. Only lines about the same field join: the page names each line's field,
so one sentence about the title and about a bullet stays two lines. Pure, and only for reading: the
stored report, what a scan sends and every score stay as they are, so a report stored earlier reads
the same way.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from mkos_schemas.health import MAX_EVIDENCE_ITEMS, MAX_EVIDENCE_TEXT

__all__ = ["one_line_each"]

MAX_SKUS: Final = 6
_VARIANT: Final = re.compile(r"variants\[(.+)\](?:\.|$)")


def _sku(item: Mapping[str, Any]) -> str | None:
    found = _VARIANT.match(str(item.get("field_path") or ""))
    return None if found is None else found.group(1)


def _field(item: Mapping[str, Any]) -> str | None:
    """The field a line is about, the same for the product and each variant: `facts.mrp` for
    `variants[<sku>].facts.mrp`, and `listing` (the whole item) for `variants[<sku>]`."""
    path = item.get("field_path")
    return None if path is None else _VARIANT.sub("", str(path), count=1) or "listing"


def _shared(items: Sequence[Mapping[str, Any]], cut: bool) -> list[str]:
    """What to add to the sentence `items` share, the fullest first. `cut`: the check holds as
    much evidence as a report may, so more variants may share it than are listed."""
    skus = list(dict.fromkeys(sku for item in items if (sku := _sku(item)) is not None))
    least = "at least " if cut else ""
    if not skus:
        return [f" ({least}{len(items)} times)"]
    lead = "" if len(skus) == len(items) else "the product and "
    count = f"{least}{len(skus)} variant{'' if len(skus) == 1 else 's'}"
    named = ", ".join(skus[:MAX_SKUS])
    if len(skus) > MAX_SKUS:
        named += f" and {len(skus) - MAX_SKUS} more"
    return [f" (on {lead}{count}: {named})", f" (on {lead}{count})"]


def _lines(evidence: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for item in evidence:
        same = (
            item.get("text"),
            item.get("source_type"),
            item.get("penalised", True),
            _field(item),
        )
        groups.setdefault(same, []).append(item)
    out: list[dict[str, Any]] = []
    for items in groups.values():
        line = dict(items[0])
        if len(items) > 1:
            text = str(line["text"])
            for added in _shared(items, len(evidence) >= MAX_EVIDENCE_ITEMS):
                if len(text) + len(added) <= MAX_EVIDENCE_TEXT:
                    line["text"] = text + added
                    break
        out.append(line)
    return out


def one_line_each(report: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of a stored report (JSON) with each check's repeated evidence on one line."""
    return {
        **report,
        "dimensions": [
            {
                **dimension,
                "checks": [
                    {**check, "evidence": _lines(check.get("evidence") or [])}
                    for check in dimension.get("checks") or []
                ],
            }
            for dimension in report.get("dimensions") or []
        ],
    }
