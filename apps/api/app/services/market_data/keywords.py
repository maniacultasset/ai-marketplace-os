"""The keyword route transactions and the apply (v2-6, Week 2; AC11; PLAN D15; CODE-PLAN T30).

Both routes ask `KEYWORDS_ENABLED` and `LISTING_HEALTH_ENABLED` through `v2_feature_on` first.

`merge_terms(current, requested, clusters)` is pure. Each requested term is looked up in the
keyword set by its case-folded key and appended to `keywords.search_terms` in the set's stored
spelling, never the request's, or skipped with one reason, checked in this order:

- `not_in_set`: the set has no such term;
- `low_relevance`: its relevance is `low` or `wrong`, or it is in a `wrong_intent` cluster (only
  `high` and `medium` terms of other clusters are applied);
- `already_present`: the listing (or an earlier term of this request) already has it;
- `cap`: the listing already holds `MAX_SEARCH_TERMS` (50, `ListingKeywords`).

`apply_terms(...)` runs under the listing's row lock: the V1 edit gate first (busy, paused,
archived, not yet drafted, stale `based_on_version_id`: 409), then the set (another listing's or
unknown: 422 `VALIDATION_FAILED`; not the listing's latest set: 409 `STALE_VERSION`). Nothing
added: no version, the current version returned. Otherwise one new version through the V1 seller
edit (`listing_edit.edit_content`, backend search terms only): the edited path is locked, the
approval cleared, and the caller is its editor, so the caller can never approve it
(maker-checker, `lv_guard`). The seller edit already runs the Rules Engine and the local
marketplace check on the new content before its insert; the apply adds the design's default (9
Q6, open for Ashish): a blocking item of either on `keywords.search_terms` refuses the apply with
422 `VALIDATION_FAILED` before any version is written (`listing_edit.refuse_blocking`; terms that
do not fit the marketplace's bytes carry `BYTE_BUDGET_EXCEEDED` in the `error_report`, and no term
is trimmed or dropped to make them fit), so the terms it adds never block the listing. A blocking
item elsewhere (an older block, or a marketplace check that could not run, field `listing`) does
not refuse it, and the edit then moves the listing as any seller edit does (`blocked`
included). Not run: the marketplace dry run and the claims part of fix check 1 (a dry run would be
a marketplace call per apply).

The competitor-brand guard of the parked lane needs stored comparable sets, which come with the
competitor step (v2-6 PR-2); it returns with them. Its skip reason `competitor_brand` is already
in the API vocabulary (a closed `Literal`: adding a member later would be MAJOR) and is never
emitted before then.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import keyword_key

from app.core.errors import ConflictError, InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services import listing_edit
from app.services.generation_context import previous_listing
from app.services.market_data.views import keywords_view

__all__ = [
    "APPLIED_RELEVANCE",
    "MAX_SEARCH_TERMS",
    "Merge",
    "SkipReason",
    "Skipped",
    "apply_terms",
    "keywords_apply",
    "keywords_get",
    "merge_terms",
]

# `competitor_brand` (the API vocabulary's) is never produced here until competitor sets exist
SkipReason = Literal["not_in_set", "low_relevance", "competitor_brand", "already_present", "cap"]
APPLIED_RELEVANCE: Final = frozenset({"high", "medium"})
WRONG_INTENT: Final = "wrong_intent"  # the cluster kind whose terms are never applied
SEARCH_TERMS: Final = "keywords.search_terms"  # the one path an apply edits
MAX_SEARCH_TERMS: Final = 50  # `ListingKeywords.search_terms` (mkos_schemas.listing)
METHOD: Final = "POST"


@dataclass(frozen=True, slots=True)
class Skipped:
    term: str
    reason: SkipReason


@dataclass(frozen=True, slots=True)
class Merge:
    terms: list[str]
    added: list[str] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)


def set_terms(clusters: Iterable[Any]) -> dict[str, tuple[str, str]]:
    """`{case-folded key: (stored spelling, relevance)}` of a stored set's clusters; a term in two
    clusters keeps its first spelling, and a non-applied relevance always wins (a `wrong` copy
    blocks). Every term of a `wrong_intent` cluster counts as `wrong`, whatever its own relevance
    says, so it is never applied and its copy in another cluster is blocked too."""
    found: dict[str, tuple[str, str]] = {}
    for cluster in clusters:
        if not isinstance(cluster, Mapping):
            continue
        terms = cluster.get("terms")
        wrong_intent = cluster.get("kind") == WRONG_INTENT
        for term in terms if isinstance(terms, list) else ():
            if not isinstance(term, Mapping) or not isinstance(term.get("term"), str):
                continue
            key = keyword_key(term["term"])
            relevance = "wrong" if wrong_intent else str(term.get("relevance"))
            kept = found.get(key)
            if kept is None or relevance not in APPLIED_RELEVANCE:
                found[key] = (kept[0] if kept else term["term"], relevance)
    return found


def merge_terms(current: Sequence[str], requested: Sequence[str], clusters: Iterable[Any]) -> Merge:
    in_set = set_terms(clusters)
    terms = list(current)
    present = {keyword_key(t) for t in current}
    added: list[str] = []
    skipped: list[Skipped] = []
    for asked in requested:
        key = keyword_key(asked)
        found = in_set.get(key)
        if found is None:
            skipped.append(Skipped(asked, "not_in_set"))
            continue
        spelling, relevance = found
        reason: SkipReason | None = None
        if relevance not in APPLIED_RELEVANCE:
            reason = "low_relevance"
        elif key in present:
            reason = "already_present"
        elif len(terms) >= MAX_SEARCH_TERMS:
            reason = "cap"
        if reason is not None:
            skipped.append(Skipped(asked, reason))
            continue
        terms.append(spelling)
        added.append(spelling)
        present.add(key)
    return Merge(terms=terms, added=added, skipped=skipped)


def _out(listing_id: uuid.UUID, version_id: uuid.UUID | None, merge: Merge) -> dict[str, Any]:
    return {
        "listing_id": str(listing_id),
        "version_id": None if version_id is None else str(version_id),
        "added": list(merge.added),
        "skipped": [{"term": s.term, "reason": s.reason} for s in merge.skipped],
    }


async def apply_terms(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    *,
    keyword_set_id: uuid.UUID,
    based_on_version_id: uuid.UUID,
    terms: Sequence[str],
) -> dict[str, Any]:
    listing = await uow.listings.get_for_update(listing_id)
    if listing is None:
        raise NotFoundError("listing_id")
    # the V1 edit gate first, so "nothing added" never answers 200 on a busy, paused, archived
    # or stale listing (edit_content runs it again under the same lock)
    listing_edit.edit_gate(listing, based_on_version_id)
    keyword_set = await uow.keyword_sets.get(keyword_set_id)
    if keyword_set is None or keyword_set.listing_id != listing.id:
        raise InputError(ErrorCode.VALIDATION_FAILED, "keyword_set_id")
    latest = await uow.keyword_sets.latest(listing.id)
    if latest is None or latest.id != keyword_set.id:
        raise ConflictError(ErrorCode.STALE_VERSION, "listing_keyword_sets")
    parent = await uow.listing_versions.current(listing)
    old = previous_listing(listing, parent)
    if old is None:
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listing_versions")
    merge = merge_terms(old.keywords.search_terms, terms, keyword_set.clusters or [])
    if not merge.added:
        return _out(listing.id, listing.current_version_id, merge)
    await listing_edit.edit_content(
        uow,
        principal,
        listing.id,
        based_on_version_id,
        content=old.content,
        keywords=old.keywords.model_copy(update={"search_terms": merge.terms}),
        attributes=None,
        refuse_paths=(SEARCH_TERMS,),
    )
    edited = await uow.listings.get(listing.id)
    return _out(listing.id, None if edited is None else edited.current_version_id, merge)


async def keywords_get(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await keywords_view(uow, listing_id)


def _json(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def apply_payload(
    keyword_set_id: uuid.UUID, based_on_version_id: uuid.UUID, terms: Sequence[str]
) -> bytes:
    return json.dumps(
        {
            "keyword_set_id": str(keyword_set_id),
            "based_on_version_id": str(based_on_version_id),
            "terms": list(terms),
        },
        sort_keys=True,
    ).encode()


async def keywords_apply(
    principal: Principal,
    key: str,
    path: str,
    listing_id: uuid.UUID,
    *,
    keyword_set_id: uuid.UUID,
    based_on_version_id: uuid.UUID,
    terms: Sequence[str],
) -> dict[str, Any]:
    """The idempotent 200: one transaction (the key's), the caller as the version's editor."""
    from app.services.idempotency import idempotent

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        body = await apply_terms(
            uow,
            principal,
            listing_id,
            keyword_set_id=keyword_set_id,
            based_on_version_id=based_on_version_id,
            terms=terms,
        )
        return 200, json.loads(json.dumps(body, default=_json))

    payload = apply_payload(keyword_set_id, based_on_version_id, terms)
    _status, stored = await idempotent(principal, key, METHOD, path, payload, handler)
    return stored
