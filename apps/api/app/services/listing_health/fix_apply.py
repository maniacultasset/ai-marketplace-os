"""Merge a trusted `propose_fix` answer into the base listing (v2-5 T20). Pure: no I/O.

`apply_changes` writes each change's `after` at its path on a copy of the base, then keeps only
the target paths (`merge_targets`, the V1 AI-field merge) and copies every locked path back from
the base (`keep_locked`). `changed_paths` lists the paths whose value differs from the base (a
fix that changes nothing saves no version, CODE-PLAN B4). `content_digest` is the 32-byte digest
of a version's stored content, for `optimization_versions.before_digest`/`after_digest`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from mkos_schemas.health import FixChange
from mkos_schemas.listing import CanonicalListing

from app.services.listing_health.fix_trust import normalised, value_at
from app.services.resolution.merge import merge_targets
from app.services.sections import keep_locked

__all__ = ["apply_changes", "changed_paths", "content_digest"]

_BULLETS = "content.bullets["


def content_digest(content: Mapping[str, Any]) -> bytes:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).digest()


def _set(body: dict[str, Any], path: str, value: object) -> None:
    root, _, rest = path.partition(".")
    if root == "attributes":
        body["attributes"][rest] = value
        return
    if path.startswith(_BULLETS):
        index = int(path[len(_BULLETS) : -1])
        bullets = list(body["content"]["bullets"])
        if index < len(bullets):
            bullets[index] = value
            body["content"]["bullets"] = bullets
        return
    body[root][rest] = value


def apply_changes(
    base: CanonicalListing, changes: Sequence[FixChange], locked: Sequence[str]
) -> CanonicalListing:
    """The base with the changes on their paths only and every lock kept (raises
    `ValueError` when the merged listing is not a valid canonical listing, e.g. over a cap)."""
    body = base.model_dump(mode="python")
    for change in changes:
        _set(body, change.field_path, change.after)
    changed = CanonicalListing.model_validate(body)
    merged = merge_targets(base, changed, [c.field_path for c in changes])
    return keep_locked(merged, base, locked)


def changed_paths(
    base: CanonicalListing, merged: CanonicalListing, paths: Sequence[str]
) -> tuple[str, ...]:
    """The given paths whose value differs (NFC, trimmed), sorted, once each."""
    return tuple(
        sorted(
            {p for p in paths if normalised(value_at(merged, p)) != normalised(value_at(base, p))}
        )
    )
