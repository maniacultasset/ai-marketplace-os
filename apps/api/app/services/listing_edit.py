"""A human content edit (S18 T23; D13; CP7; DATABASE.md:1384, :1461).

`edit_content(uow, principal, listing_id, if_match, patch)`, under the listing's row lock:

1. the status: `generating` → 409 `LISTING_BUSY`; `created` or no current version → 409
   `INVALID_STATUS_TRANSITION` (CP7: regenerate instead); paused/archived → 409
   `LISTING_PAUSED|LISTING_ARCHIVED`; `if_match` ≠ the current version → 409 `STALE_VERSION`;
2. the new listing: `content` replaced, `keywords` and `attributes` only when sent, images kept;
3. no change → the current detail, no version;
4. otherwise a version (`origin=edit`, the parent, the top-level `changed_paths`, the parent's
   maker kept as `generated_by_user_id`, the caller as `edited_by_user_id`, the parent's pins;
   prod feedback 18 Nov: a listing the marketplace never accepted takes the category's current
   template instead, so a fix after a template bump is sent with the new mapping, `template_pin`);
5. the Rules Engine on it, one run (attempt 1, linked); SI9 B4: the marketplace check on the
   new content before the insert, its items synced under `schema` (cause `edit`). The stored
   photo checks are read again too (`recheck_photos`): an edit keeps the photos, but one checked
   again since must not stay an open problem of the new version;
6. the move (event `edit`) to `validated`, `needs_review` or `blocked/validation_errors`, the
   approval cleared (an edit voids it; the editor can no longer approve, lv_guard). A blocked
   listing the edit leaves blocked is saved too, with the reason of the edited version, or still
   `rejected` after a person's rejection (`_move_edited`);
7. SI4 A13: the questions (`ask_after_check`): tasks whose issues all closed are cancelled, and
   an open error row only the seller can fix opens or reuses one task (a question the seller
   already answered is not asked again while its value is on the product and no generation of
   this listing is newer than the answer); then the
   `human_task_opened` move to `blocked/human_task_open`. An edit is never auto-fixed (D6).

V2 keyword apply (v2-6; V2-W2-0047-DESIGN 9 Q6 default): with `refuse_paths`, a blocking item
of step 5's Rules Engine or marketplace check on one of those paths refuses the edit with 422
`VALIDATION_FAILED` at that item's field before anything is inserted, the refusing checks' own
codes in the `error_report` (`refuse_blocking`; fix
checks 1 and 2 on the edited path, local half: no dry run, no claims check). A plain seller edit
passes none and saves as before.

Adopted listing (v2-5 W2-A, D8): steps 5-7 judge the edit by what its publish would send, the
published -> new text diff (`adopted_scope`). An error it would not carry (a seller fact such as
MRP, price or colour that an imported product lacks, an image, text outside the diff) opens no
issue row or question and does not block (`edit_move`); the run keeps the whole report, and the
approve reads it the same way. An error inside the diff still blocks.

Client feedback 14 (field locks, `services/sections.py`): every path the edit changes is locked,
and `unlock` releases the paths it names (an edited path stays locked), written before step 3,
so a PATCH that only unlocks changes no content and makes no version. No regenerate changes a
locked path.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ListingStatus
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords
from pydantic import ValidationError

from app.adapters.registry import adds_sizes
from app.core.errors import ConflictError, InputError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.listings import NewVersion, SourceVersion, UserActor
from app.repositories.templates import takes_current
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.adapter_check import adapter_check, without_repeats
from app.services.adopted_checks import (
    adopted_scope,
    adopted_summary,
    adopted_view,
    edit_move,
    version_summary,
)
from app.services.auto_fix.policy import fact_key
from app.services.generation_context import previous_listing
from app.services.issue_questions import ask_after_check
from app.services.issues import sync_issues
from app.services.keyword_reasons import refresh_keyword_reasons
from app.services.listing_display import needs_you_counts, publish_states
from app.services.listing_health.adopt import is_adopted
from app.services.listing_health.fix_trust import blamed_path
from app.services.listing_health.fixes import on_seller_edit as on_fix_seller_edit
from app.services.listing_health.fixes import reconcile as reconcile_fix
from app.services.listing_reads import affected, approve_fields
from app.services.listing_validate import recheck_photos
from app.services.listings import insert_run, rules_check, to_detail
from app.services.resolution.plan import ADAPTER_SOURCES, CATALOG_RECORD_CODES
from app.services.resolution.read import part_of_family_refused
from app.services.sections import MAX_LOCKS, edited_paths, next_locks
from app.services.seller_facts import FACTUAL_KEYS

log = get_logger(__name__)
REJECTED: Final = "rejected"

# `refuse_blocking`'s two sentences (a seller may read them)
FIELD_FULL: Final = "There is no room for these search terms. Remove some first. Nothing was saved."
CHECK_REFUSED: Final = "The edit breaks a blocking check on this field; nothing was saved."


def _gate(listing: Any, if_match: uuid.UUID) -> None:
    if listing.status == "generating":
        raise ConflictError(ErrorCode.LISTING_BUSY, "listings")
    if getattr(listing, "paused_at", None) is not None:
        raise ConflictError(ErrorCode.LISTING_PAUSED, "listings")
    if getattr(listing, "archived_at", None) is not None:
        raise ConflictError(ErrorCode.LISTING_ARCHIVED, "listings")
    if listing.status == "created" or listing.current_version_id is None:
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listings")
    if if_match != listing.current_version_id:
        raise ConflictError(ErrorCode.STALE_VERSION, "listing_versions")


def edit_gate(listing: Any, if_match: uuid.UUID) -> None:
    """Step 1's refusals, for a caller that must refuse before it builds the edit (v2-6 keyword
    apply: a request that adds nothing still answers 409 on a busy or stale listing)."""
    _gate(listing, if_match)


def refuse_blocking(reports: Sequence[ErrorReport | None], paths: Sequence[str]) -> None:
    """422 `VALIDATION_FAILED` at the first blocking item on one of `paths` (module docstring);
    items elsewhere (an older block the edit did not cause) never refuse.

    The error's `error_report.errors` names every check that refused, by its own `error_code`, so
    a client tells a full field (`BYTE_BUDGET_EXCEEDED`) from any other rule. Only the field, the
    code and a fixed sentence are sent, never the item's own text or value."""
    refused = [
        item.model_copy(update={"field": path})
        for report in reports
        for item in ([] if report is None else report.blocking)
        if (path := blamed_path(item, paths)) is not None
    ]
    if not refused:
        return
    full = any(item.error_code is ErrorCode.BYTE_BUDGET_EXCEEDED for item in refused)
    raise InputError(
        ErrorCode.VALIDATION_FAILED,
        refused[0].field,
        FIELD_FULL if full else CHECK_REFUSED,
        report=ErrorReport(
            status="failed",
            error_code=ErrorCode.VALIDATION_FAILED,
            errors=[
                ErrorItem(
                    field=item.field,
                    error_code=item.error_code,
                    message=(
                        FIELD_FULL
                        if item.error_code is ErrorCode.BYTE_BUDGET_EXCEEDED
                        else CHECK_REFUSED
                    ),
                    source=item.source,
                    retryable=False,
                )
                for item in refused[:MAX_ERROR_ITEMS]
            ],
        ),
    )


def _factual_edit(old: CanonicalListing, new: CanonicalListing) -> str | None:
    """SI2 T17 (D5, CP-D7): the first factual attribute (sorted) the edit changes, adds or
    removes. A factual value is the seller's, edited on the product, never on the listing."""
    touched = sorted(k for k in FACTUAL_KEYS if old.attributes.get(k) != new.attributes.get(k))
    return f"attributes.{touched[0]}" if touched else None


def _changed(old: CanonicalListing, new: CanonicalListing) -> list[str]:
    return [
        path
        for path in ("content", "keywords", "attributes")
        if getattr(old, path) != getattr(new, path)
    ]


async def edit_content(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    if_match: uuid.UUID,
    *,
    content: ListingContent,
    keywords: ListingKeywords | None,
    attributes: dict[str, Any] | None,
    unlock: Sequence[str] = (),
    refuse_paths: Sequence[str] = (),
) -> dict[str, Any]:
    listing = await uow.listings.get_for_update(listing_id)
    if listing is None:
        raise NotFoundError("listing_id")
    _gate(listing, if_match)
    parent = await uow.listing_versions.current(listing)
    old = previous_listing(listing, parent)
    if parent is None or old is None:
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listing_versions")
    update: dict[str, Any] = {"content": content}
    if keywords is not None:
        update["keywords"] = keywords
    if attributes is not None:
        update["attributes"] = attributes
    try:
        new = CanonicalListing.model_validate({**old.model_dump(), **update})
    except ValidationError as exc:
        # The patch schema is looser than the canonical caps (128 attributes, 256-char values):
        # a 422 on the first failing path, the value never echoed.
        loc = exc.errors(include_input=False)[0]["loc"]
        raise InputError(ErrorCode.VALIDATION_FAILED, ".".join(str(p) for p in loc)) from None
    # client feedback 11: the reasons of the terms still listed, `used_in` on the edited copy
    new = refresh_keyword_reasons(new, (old,))
    factual = _factual_edit(old, new)
    if factual is not None:
        # 422 VALIDATION_FAILED at the attribute (the declared code; the value never echoed)
        raise InputError(ErrorCode.VALIDATION_FAILED, factual)
    current = list(listing.locked_paths or [])
    locks = next_locks(current, unlock=unlock, edited=edited_paths(old, new))
    if locks != sorted(current):
        if len(locks) > MAX_LOCKS:  # `ck_listings_locked_paths`: unlock some first
            raise InputError(ErrorCode.VALIDATION_FAILED, "unlock")
        listing = await uow.listings.set_locks(listing.id, locks)
        await _locks_changed(uow, principal, listing.id, current, locks)
    changed = _changed(old, new)
    if not changed:
        summary = await version_summary(uow, listing, parent.id, old)
        counts = await needs_you_counts(uow, [listing])
        states = await publish_states(uow, [listing])
        body = to_detail(listing, old, summary, counts.get(listing.id, 0), states.get(listing.id))
        body["affected_sections"] = await affected(uow, listing, parent)
        return body
    return await save_edit(uow, principal, listing, parent, new, changed, refuse_paths=refuse_paths)


async def _locks_changed(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    before: Sequence[str],
    after: Sequence[str],
) -> None:
    """Client feedback 14: a released lock lets any later AI run rewrite the seller's text, so an
    unlock is audited with who did it (paths only, never values); a new lock is the edit's own
    audit row."""
    added, removed = sorted(set(after) - set(before)), sorted(set(before) - set(after))
    log.info(
        "listing.locks_changed",
        listing_id=str(listing_id),
        locked=len(added),
        unlocked=len(removed),
    )
    if not removed:
        return
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action="listing.unlocked",
        entity_type="listing",
        entity_id=listing_id,
        reason=("unlocked: " + ", ".join(removed))[:500],
    )


async def template_pin(
    uow: TenantUnitOfWork, listing: Any, parent: Any, current: uuid.UUID | None
) -> uuid.UUID | None:
    """The template an edit version pins (module docstring step 4): the parent's, or `current`
    (the category's current template, the one the edit was just checked against) when the
    marketplace never accepted the listing (no published or live version) and the parent's
    template is of the listing's category. A live listing keeps its pin; a recategorised one
    keeps its old pin, so publish still asks for the regenerate."""
    pinned: uuid.UUID | None = parent.category_template_id
    if current is None or pinned is None or pinned == current:
        return pinned
    old = await uow.templates.pinned(pinned)
    accepted = listing.published_version_id is not None or listing.live_version_id is not None
    repin = takes_current(
        pinned_id=pinned,
        pinned_category=None if old is None else old.template.category,
        current_id=current,
        listing_category=listing.category,
        accepted=accepted,
    )
    return current if repin else pinned


async def _move_edited(
    uow: TenantUnitOfWork,
    listing: Any,
    *,
    to: str,
    reason: str | None,
    actor: UserActor,
    version_id: uuid.UUID,
) -> Any:
    """Step 6's move. `listing_status_transitions` has no `blocked` -> `blocked` row for `edit`,
    so an edit that leaves a blocked listing blocked needs one of:

    - the same reason: no status change, only the new current version;
    - `rejected`: the reason stays. A recheck or a dry run lifts `validation_errors` by itself
      and never `rejected`, so only an edit that passes every check takes a person's rejection
      off (then a person other than the editor approves);
    - any other reason (an open question, spent corrections or sends, a marketplace action) was
      about the version before the edit: the edit reopens the draft (`edit` to `needs_review`)
      and its check blocks it again (`revalidate`), two seeded moves in the caller's transaction
      under the row lock, so no reader sees the first. `ask_after_check` then says
      `human_task_open` while a question is open."""
    stays = listing.status == "blocked" and to == "blocked"
    if stays and listing.status_reason == REJECTED:
        reason = REJECTED
    reopens = stays and listing.status_reason != reason
    moved = await uow.listings.move(
        listing,
        to="needs_review" if reopens else to,
        event="edit",
        reason=None if reopens else reason,
        actor=actor,
        current_version_id=version_id,
        clear_approval=True,
    )
    if not reopens:
        return moved
    return await uow.listings.move(moved, to=to, event="revalidate", reason=reason, actor=actor)


async def save_edit(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing: Any,
    parent: Any,
    new: CanonicalListing,
    changed: list[str],
    *,
    action: str = "listing.edited",
    refuse_paths: Sequence[str] = (),
    reason_text: str | None = None,
) -> dict[str, Any]:
    """Steps 4-7 of the module docstring: the `edit` version, its checks, the move and the
    questions. SI11 T17's fact-only version (`fact_edit`) goes through the same steps, audited
    as `listing.fact_answered` (no text changed, so the history never calls it a text edit).
    `reason_text` is the audit row's reason (names of fields, never a value)."""
    from_status = listing.status
    number = await uow.listing_versions.next_version(listing.id)
    check = await rules_check(uow, listing, new)
    pin = await template_pin(uow, listing, parent, check.pins.template_id)
    # SI9 B4 (CP-D2): the marketplace check on the new content before the insert
    new_id = uuid.uuid4()
    adapter = await adapter_check(
        uow,
        listing.id,
        version=SourceVersion(new_id, number, new.model_dump(mode="json"), pin),
    )
    refuse_blocking((check.report, without_repeats(adapter, check.report)), refuse_paths)
    scope = await adopted_scope(uow, listing, new, changed)
    to, reason = edit_move(check.report, adapter, scope)
    stored = new.model_copy(
        update={"version": number, "status": ListingStatus(to), "created_at": None}
    )
    version = await uow.listing_versions.insert(
        NewVersion(
            id=new_id,
            listing_id=listing.id,
            version=number,
            content_json=stored.model_dump(mode="json"),
            image_reports_json=list(parent.image_reports_json or []),
            generated_by_user_id=parent.generated_by_user_id,
            edited_by_user_id=principal.user_id,
            origin="edit",
            parent_version_id=parent.id,
            changed_paths=changed,
            locale=parent.locale,
            rules_version=parent.rules_version,
            category_template_id=pin,
        )
    )
    # v2-5 W2-A: an adopted listing's issues are only what its PATCH would carry, so a seller
    # fact it never sends opens no row, no question and no publish-gate block
    run = await insert_run(
        uow,
        listing,
        version.id,
        check,
        cause="edit",
        issues=None if scope is None else adopted_view(check.report, scope),
    )
    if adapter is not None:
        await sync_issues(
            uow,
            listing,
            "schema",
            without_repeats(
                adapter if scope is None else adopted_view(adapter, scope), check.report
            ),
            run_id=None,
            cause="edit",
            version_id=version.id,
            critical_keys=await uow.product_facts.critical_keys(),
        )
    if scope is None:
        await recheck_photos(uow, listing, stored, version)
    listing = await _move_edited(
        uow,
        listing,
        to=to,
        reason=reason,
        actor=UserActor(principal.user_id),
        version_id=version.id,
    )
    reason = listing.status_reason  # a rejection the edit did not lift keeps its own
    # DOC 2.15: the seller's edit of a fix in review is kept, then (v2-5 T23, CD9) the edit
    # supersedes the drafted fix
    await on_fix_seller_edit(uow, listing.id, parent.id, version.id, changed, principal.user_id)
    await reconcile_fix(uow, listing)
    listing = await ask_after_check(
        uow, listing, UserActor(principal.user_id), stored.images, template=check.template
    )
    # `audit()` keeps only the listing's allow-listed keys (0004: status, status_reason, ...);
    # the version link is in listing_versions (origin=edit, parent_version_id).
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action=action,
        entity_type="listing",
        entity_id=listing.id,
        before=json.dumps({"status": from_status}),
        after=json.dumps({"status": to, "status_reason": reason}),
        reason=reason_text,
    )
    log.info(
        action,
        listing_id=str(listing.id),
        version_id=str(version.id),
        status=to,
        changed=len(changed),
    )
    counts = await needs_you_counts(uow, [listing])
    states = await publish_states(uow, [listing])
    body = to_detail(
        listing,
        stored,
        adopted_summary([run], scope),
        counts.get(listing.id, 0),
        states.get(listing.id),
    )
    # client feedback 14: an edit is not an AI write, so the answers it did not use still show
    body["affected_sections"] = await affected(uow, listing, version)
    return body


async def edit(
    principal: Principal,
    listing_id: uuid.UUID,
    if_match: uuid.UUID,
    *,
    content: ListingContent,
    keywords: ListingKeywords | None,
    attributes: dict[str, Any] | None,
    unlock: Sequence[str] = (),
) -> dict[str, Any]:
    """The route's transaction: the caller's unit of work (the user is the move's actor). The
    answer carries the new version's approve state as the detail read does, so a client that
    stores it never shows Approve as allowed for the version the caller just edited (prod Chrome
    pass 12 Nov, B10: `can_approve` was null here and Approve showed active until a refetch)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        body = await edit_content(
            uow,
            principal,
            listing_id,
            if_match,
            content=content,
            keywords=keywords,
            attributes=attributes,
            unlock=unlock,
        )
        listing = await uow.listings.get(listing_id)
        version = None if listing is None else await uow.listing_versions.current(listing)
        body.update(await approve_fields(uow, principal, listing, version))
        return body


async def fact_edit(
    uow: TenantUnitOfWork, principal: Principal, listing: Any, paths: list[str]
) -> uuid.UUID | None:
    """SI11 T17 (P:B6 revise R5, T51): the seller answered the fact question behind a marketplace
    refusal. A fact-only version (`origin edit`, the content copied from the current version,
    `changed_paths` the answered fact paths, the answerer its editor) so the answerer can never
    approve what the answer changed (`lv_guard`), revalidated in the same request, then one
    marketplace dry run of it. Returns the new version id (None when the listing cannot take an
    edit now: generating, paused, archived, or no current version)."""
    from app.services.remote_preview import request_preview

    if (
        listing.status in ("generating", "created", "publishing")
        or listing.current_version_id is None
        or getattr(listing, "paused_at", None) is not None
        or getattr(listing, "archived_at", None) is not None
    ):
        return None
    parent = await uow.listing_versions.current(listing)
    old = previous_listing(listing, parent)
    if parent is None or old is None:
        return None
    await save_edit(
        uow, principal, listing, parent, old, sorted(set(paths)), action="listing.fact_answered"
    )
    moved = await uow.listings.get(listing.id)
    if moved is None or moved.current_version_id is None:
        return None
    version_id: uuid.UUID = moved.current_version_id
    await request_preview(uow, moved, version_id, trigger="system")
    log.info("listing.fact_edited", listing_id=str(listing.id), version_id=str(version_id))
    return version_id


CORRECTABLE: Final[Mapping[str, frozenset[str]]] = {
    # a price and its MRP go out together, so either one can be the correction of the other
    "mrp": frozenset({"mrp", "selling_price"}),
    "selling_price": frozenset({"mrp", "selling_price"}),
    "country_of_origin": frozenset({"country_of_origin"}),
    "identifier": frozenset({"identifier"}),  # the barcode, or the exemption in its place
}
BARCODE_REFUSALS: Final = CATALOG_RECORD_CODES | {"4005007", "4005008", "8560"}
"""Amazon's codes about the barcode that name no field: the brand or GS1 does not know it, no
product matches it (or the exemption is not approved), or it belongs to another product."""


def _of_product(path: str, product: Any) -> bool:
    """A size's own value corrects only the refusal of that size (or of the whole listing)."""
    if product.parent_product_id is None or not path.startswith("variants["):
        return True
    return path.startswith(f"variants[{product.sku}].")


def about_barcode(issue: Any) -> bool:
    """A refusal of the barcode or of the exemption in its place."""
    if issue.field_path == "listing":
        return issue.marketplace_code in BARCODE_REFUSALS
    return bool(fact_key(issue.field_path) == "identifier")


def _corrects(issue: Any, product: Any, fixes: Collection[str]) -> bool:
    if issue.field_path == "listing" and "identifier" in fixes:
        return about_barcode(issue)
    return fact_key(issue.field_path) in fixes and _of_product(issue.field_path, product)


def _stopped_later(listing: Any) -> bool:
    """`blocked` on a step at the marketplace that a read showed after the send was accepted: the
    step alone never sends that version again, so a corrected value needs its own."""
    return bool(
        listing.published_version_id is not None and listing.marketplace_state == "rejected"
    )


async def _takes_correction(uow: TenantUnitOfWork, listing: Any, fixes: Collection[str]) -> bool:
    """A `failed` listing, or one corrected and approved already whose value changes once more
    before it is sent: a version is approved once only (`lv_guard`), so it needs a new one. A
    barcode Amazon wants proof for is `blocked` on that proof: another barcode needs none. One
    the marketplace refused after it took it (`_stopped_later`) is never sent again as it is. A
    `published` one that is not for sale: the marketplace took the send and showed the refusal on
    a later read. One on sale is left alone: its correction is an update of what is being sold."""
    if listing.status == "failed":
        return True
    if listing.status == "published":
        return bool(listing.marketplace_state == "inactive")
    if listing.status == "blocked":
        return listing.status_reason == "marketplace_action_required" and (
            "identifier" in fixes or _stopped_later(listing)
        )
    if listing.status not in ("approved", "validated", "needs_review"):
        return False
    version = await uow.listing_versions.current(listing)
    return version is not None and version.approved_at is not None


async def keeps_its_barcode(
    uow: TenantUnitOfWork, listing: Any, skus: Collection[str] | None = None
) -> bool:
    """The marketplace took the listing, so no send of it carries a barcode any more. A family
    whose missing sizes a later send makes (`adds_sizes`) is asked by size: `skus`, or None for a
    value of the style, which is still sent as long as one size was never taken."""
    if adds_sizes(listing.marketplace):
        items = await uow.listing_items.for_listing(listing.id)
        if len(items) > 1:
            asked = {i.seller_sku for i in items if i.item_role != "parent"}
            taken = await uow.submissions.accepted_skus(listing.id)
            return (asked if skus is None else set(skus)) <= taken
    return listing.published_version_id is not None or await uow.submissions.listing_has_outcome(
        listing.id, ("partially_accepted",)
    )


async def _carried(
    uow: TenantUnitOfWork, listing: Any, facts: Sequence[str], product: Any
) -> list[str]:
    """The corrected facts of `product` the next send of `listing` carries: a barcode only while
    the marketplace took nothing of it, as an update of an item it has never sends one."""
    size = None if product.parent_product_id is None else (product.sku,)
    if "identifier" in facts and await keeps_its_barcode(uow, listing, size):
        return [key for key in facts if key != "identifier"]
    return list(facts)


async def resend_corrected(
    uow: TenantUnitOfWork, principal: Principal, product: Any, changed: Collection[str]
) -> None:
    """The seller corrected on the product a price, an MRP, a country of origin or a barcode (or
    gave the exemption in its place, `identifier`) the marketplace refused: each listing with that
    refusal still open that can take it (`_takes_correction`) gets a fact-only version
    (`fact_edit`: the same text, a teammate approves it, its first try). Any other listing is
    left as it is; one being sent keeps its job, which stops at the changed value
    and sends nothing. The caller holds the product row; a listing another transaction holds is
    409 LISTING_BUSY and nothing of the product edit is kept.

    Left alone too: an adopted listing, whose update never carries these values, and a family the
    marketplace took only a part of (`part_of_family_refused`), where no later send can make the
    size it refused (`adds_sizes`)."""
    facts = sorted(CORRECTABLE.keys() & set(changed))
    if not facts:
        return
    fixes = frozenset[str]().union(*(CORRECTABLE[key] for key in facts))
    owner = product.parent_product_id or product.id
    waiting = {
        x.id
        for x in await uow.listings.for_product(owner)
        if await _takes_correction(uow, x, fixes)
    }
    if not waiting:
        return
    for listing in await uow.listings.for_product_for_update(owner):
        if listing.id not in waiting or not await _takes_correction(uow, listing, fixes):
            continue
        carried = await _carried(uow, listing, facts, product)
        own = frozenset[str]().union(*(CORRECTABLE[key] for key in carried))
        if listing.status == "blocked" and not _stopped_later(listing):
            # only another barcode takes that step away
            own &= {"identifier"}
        rows = await uow.listing_issues.open_errors(
            listing.id, sorted(ADAPTER_SOURCES), channel="live"
        )
        if not any(_corrects(row, product, own) for row in rows):
            continue
        if await is_adopted(uow, listing.id):
            continue
        if not adds_sizes(listing.marketplace) and await part_of_family_refused(uow, listing):
            continue
        await fact_edit(uow, principal, listing, [f"facts.{key}" for key in carried])
