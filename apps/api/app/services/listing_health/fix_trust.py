"""Trust rules for a `propose_fix` answer (v2-5 T14; security). Pure: no I/O.

The backend is the only writer, so it re-checks the engine's answer before anything is merged:

- every change is on a requested target (`path_covers`: a whole list target covers its items)
  and under no lock;
- every change's `before` is the request listing's value at that path (text compared NFC and
  trimmed, lists item by item), so a model that worked on stale or invented content is refused;
- every `FixRequest` names a requested target and only requested issues;
- every run record is the health agent's `correct` run for this tenant.

A refused answer stores no version; its run records are still kept (invariant 7). The caps of the
merged listing are checked when the merged `CanonicalListing` validates (the job, T20).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.errors import ErrorItem
from mkos_schemas.health import ProposeFixRequest, ProposeFixResult, path_covers
from mkos_schemas.listing import CanonicalListing

from app.services.listing_health import report_fields as rf
from app.services.rules_engine.text import KEYWORD_FIELDS
from app.services.sections import covered

__all__ = [
    "FIX_AGENT",
    "FIX_TRIGGER",
    "TrustVerdict",
    "blamed_path",
    "check_fix",
    "normalised",
    "overlaps",
    "touches",
    "value_at",
]

FIX_AGENT: Final = "health"  # B13: v2-0 shipped AgentName `health`
FIX_TRIGGER: Final = "correct"
_BULLETS: Final = "content.bullets["


@dataclass(frozen=True, slots=True)
class TrustVerdict:
    ok: bool
    reason: str | None = None


def overlaps(a: str, b: str) -> bool:
    """Whether two field paths name the same field or one holds the other (a list target and
    one of its items, an `attributes` map and one key): the engine may rewrite an item under a
    list target (`path_covers`), so a check on either side still applies."""
    return covered(a, (b,)) or covered(b, (a,))


def touches(field: str, paths: Iterable[str]) -> bool:
    """Whether `field` overlaps any of `paths`."""
    return any(overlaps(field, p) for p in paths)


def blamed_path(item: ErrorItem, paths: Collection[str]) -> str | None:
    """Where a change of `paths` meets the fault `item` names, or None when it does not. Both
    keyword lists are sent as one value, so a full value is met by a change of either list,
    whichever one the item is on."""
    if touches(item.field, paths):
        return item.field
    if item.error_code is ErrorCode.BYTE_BUDGET_EXCEEDED and item.field in KEYWORD_FIELDS:
        return next((p for p in paths if touches(p, KEYWORD_FIELDS)), None)
    return None


def _bullet_index(path: str) -> int | None:
    if not (path.startswith(_BULLETS) and path.endswith("]")):
        return None
    digits = path[len(_BULLETS) : -1]
    return int(digits) if digits.isdigit() else None


def value_at(listing: CanonicalListing, path: str) -> object:
    """The listing's value at a mergeable path (None when absent)."""
    content, keywords = listing.content, listing.keywords
    if path == "content.title":
        return content.title
    if path == "content.description":
        return content.description
    if path == "content.bullets":
        return list(content.bullets)
    index = _bullet_index(path)
    if index is not None:
        return content.bullets[index] if index < len(content.bullets) else None
    if path == "keywords.search_terms":
        return list(keywords.search_terms)
    if path == "keywords.hidden_terms":
        return list(keywords.hidden_terms)
    if path.startswith("attributes."):
        value = listing.attributes.get(path.split(".", 1)[1])
        return list(value) if isinstance(value, list | tuple) else value
    return None


def normalised(value: object) -> object:
    """Text NFC and trimmed; a list item by item; anything else as is."""
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value).strip()
    if isinstance(value, list | tuple):
        return [normalised(v) for v in value]
    return value


def check_fix(result: ProposeFixResult, request: ProposeFixRequest) -> TrustVerdict:
    targets = request.target_fields
    locked = request.locked_paths
    asked = set(request.issue_keys)
    for change in result.changes:
        path = change.field_path
        if not any(path_covers(t, path) for t in targets):
            return TrustVerdict(False, "off_target")
        if covered(path, locked):
            return TrustVerdict(False, "locked")
        if normalised(change.before) != normalised(value_at(request.listing, path)):
            return TrustVerdict(False, "before_mismatch")
    for fix in result.fix_requests:
        if not any(path_covers(t, rf.fix_request_target(fix)) for t in targets):
            return TrustVerdict(False, "fix_request_target")
        if not set(rf.fix_request_issue_keys(fix)) <= asked:
            return TrustVerdict(False, "fix_request_issue")
    for record in result.agent_runs:
        if record.tenant_id != request.tenant_id:
            return TrustVerdict(False, "record_tenant")
        if record.agent_name != FIX_AGENT or record.trigger != FIX_TRIGGER:
            return TrustVerdict(False, "record_agent")
    return TrustVerdict(True)
