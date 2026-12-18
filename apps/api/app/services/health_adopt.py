"""Bring into Kuinn (v2-5 W2-B): the service of
`POST /listing-health/snapshots/{snapshot_id}/adopt` (the pure mapping and the patch-only rule
are `app.services.listing_health.adopt`).

`adopt_snapshot` runs once the router has seen both switches on for the caller's tenant. In one
tenant transaction, each refusal before any write:

1. the snapshot, tenant-scoped (missing or another tenant's: 404 `NOT_FOUND`); its seller
   account not `active` -> 422 `VALIDATION_FAILED` at `snapshot_id` (a revoked seller's SKU is
   never matched to a newer seller's listing);
2. a transaction lock on (account, SKU), so two adopts of one SKU run one after the other;
3. the SKU is already an item of a Kuinn listing **on the same account** -> 200 with that
   listing's ids and `created` false, nothing written;
4. the row is not the SKU's newest read and its content differs from the newest -> 409
   `STALE_VERSION` (adopt what the marketplace shows now);
5. a variation parent or child (`registry.variation_role`) -> 422 `VALIDATION_FAILED` at
   `snapshot_id`: only standalone listings are brought in;
6. the category: the snapshot's own rule (`inputs.snapshot_category`: one category maps the
   read's product type); none, several, switched off or with no current template -> 422
   `CATEGORY_NOT_MAPPED`;
7. the SKU is not a valid Kuinn SKU -> 422 `VALIDATION_FAILED` at `snapshot_id`; it is held by
   another product of the tenant (a deleted one too) -> 409 `SKU_CONFLICT`;
8. the read's text as a `CanonicalListing` (`canonical_from_snapshot`): a missing title, bullet
   or description, or a value over a contract cap, is 422 `VALIDATION_FAILED` naming the field;
   nothing is cut;
9. the writes: the product (title, category and SKU; the adopter is its creator), the
   marketplace facts the dictionary takes from a marketplace (`marketplace_facts`, each with its
   `listing:<snapshot id>` evidence), the listing (`published`, `processing`), its `import`
   version (the adopter is its maker, unapproved), its standalone item, one status sync job
   (reason `refresh`, which reads the listing live and records its next snapshot against the
   new listing) and one `listing.adopted` audit row -> 201, `created` true.

Images, prices and stock are never brought into the listing; the price and image attributes of
the read are skipped. The idempotency wrapper replays the stored answer for the same key.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.adapters.registry import snapshot_index, snapshot_price, variation_role
from app.adapters.snapshots import SnapshotRow
from app.core.config import get_settings
from app.core.errors import ConflictError, InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.jobs import EnqueueSpec
from app.repositories.listings import AdoptedListing, NewVersion
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.category_gate import category_enabled
from app.services.listing_health.adopt import canonical_from_snapshot, marketplace_facts
from app.services.listing_health.inputs import snapshot_category
from app.services.product_facts import STANDALONE, seller_provenance
from app.workers.payloads import StatusSyncPayload, dump

__all__ = ["ADOPTED_ACTION", "accept_adopt", "adopt_snapshot"]

ADOPTED_ACTION: Final = "listing.adopted"
FIELD: Final = "snapshot_id"
METHOD: Final = "POST"
# `ck_products_sku`: no whitespace and no `]`, 1-64 characters
SKU_RE: Final = re.compile(r"[^\]\s]{1,64}")
# dictionary value types a plain marketplace value cannot fill (a composition needs its parsed
# form): such keys are left for the seller
SKIPPED_FACT_TYPES: Final = frozenset({"composition"})


def _out(
    product_id: uuid.UUID, listing_id: uuid.UUID, version_id: uuid.UUID, created: bool
) -> dict[str, Any]:
    return {
        "product_id": str(product_id),
        "listing_id": str(listing_id),
        "listing_version_id": str(version_id),
        "created": created,
    }


def _row(snapshot: Any) -> SnapshotRow:
    return SnapshotRow(
        id=snapshot.id,
        listing_id=snapshot.listing_id,
        marketplace=snapshot.marketplace,
        product_type=snapshot.product_type,
        content=dict(snapshot.content or {}),
        attributes=dict(snapshot.attributes or {}),
        price=snapshot_price(snapshot.marketplace, snapshot.offers),
        fetched_at=snapshot.fetched_at,
    )


async def _replay(uow: TenantUnitOfWork, snapshot: Any) -> dict[str, Any] | None:
    """Step 3: the Kuinn listing already holding the SKU on this account, as a 200 body."""
    found = await uow.listing_items.listing_ids_by_sku(
        snapshot.marketplace_account_id, [snapshot.seller_sku]
    )
    listing_id = found.get(snapshot.seller_sku)
    if listing_id is None:
        return None
    listing = await uow.listings.get(listing_id)
    if listing is None or listing.marketplace_account_id != snapshot.marketplace_account_id:
        return None
    version = listing.current_version_id or listing.published_version_id
    if version is None:
        return None
    return _out(listing.product_id, listing.id, version, False)


async def _writable(uow: TenantUnitOfWork, keys: Collection[str]) -> frozenset[str]:
    """The keys the dictionary takes from a marketplace on a standalone product."""
    if not keys:
        return frozenset()
    defs = {d.key: d for d in await uow.attribute_definitions.resolve(keys)}
    out: set[str] = set()
    for key in keys:
        definition = defs.get(key)
        if (
            definition is None
            or STANDALONE not in definition.owner_levels
            or definition.value_type in SKIPPED_FACT_TYPES
        ):
            continue
        if await uow.facts.accepts(key, "marketplace"):
            out.add(key)
    return frozenset(out)


async def adopt_snapshot(
    uow: TenantUnitOfWork, principal: Principal, snapshot_id: uuid.UUID
) -> tuple[int, dict[str, Any]]:
    """`(status, body)` of one Bring into Kuinn (module docstring), inside the caller's
    transaction. Every refusal is raised before the first write."""
    snapshot = await uow.listing_snapshots.get(snapshot_id)
    if snapshot is None:
        raise NotFoundError(FIELD)
    account_id = snapshot.marketplace_account_id
    account = await uow.marketplace_accounts.active_by_id(account_id)
    if account is None or account.status != "active":
        raise InputError(ErrorCode.VALIDATION_FAILED, FIELD)
    sku = snapshot.seller_sku
    await uow.job_runs.lock_entity(f"adopt:{account_id}:{sku}")
    replay = await _replay(uow, snapshot)
    if replay is not None:
        return 200, replay
    newest = (
        await uow.listing_snapshots.latest_for_skus(account_id, [sku], price_of=lambda _o: None)
    ).get(sku)
    if (
        newest is not None
        and newest.id != snapshot.id
        and newest.content_digest != bytes(snapshot.content_digest)
    ):
        raise ConflictError(ErrorCode.STALE_VERSION, FIELD)
    if variation_role(snapshot.marketplace, dict(snapshot.attributes or {})) != "standalone":
        raise InputError(ErrorCode.VALIDATION_FAILED, FIELD)
    row = _row(snapshot)
    category = await snapshot_category(uow, row)
    if category is None or not category_enabled(
        category, get_settings(), tenant_id=principal.tenant_id
    ):
        raise InputError(ErrorCode.CATEGORY_NOT_MAPPED, FIELD)
    current = await uow.templates.current(snapshot.marketplace, category)
    if current is None:
        raise InputError(ErrorCode.CATEGORY_NOT_MAPPED, FIELD)
    if not SKU_RE.fullmatch(sku):
        raise InputError(ErrorCode.VALIDATION_FAILED, FIELD)
    if await uow.products.holder_of_sku(sku) is not None:
        raise ConflictError(ErrorCode.SKU_CONFLICT, "products_tenant_sku_idx")
    index = snapshot_index(snapshot.marketplace, current.template)
    product_id, listing_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    listing = canonical_from_snapshot(
        row, index=index, category=category, product_id=product_id, listing_id=listing_id
    )
    now = datetime.now(UTC)
    facts = marketplace_facts(
        row,
        index=index,
        writable=await _writable(uow, listing.attributes.keys()),
        snapshot_id=snapshot.id,
        now=now,
    )
    # ---- the writes (nothing above wrote) ----
    # the adopter brings the listing in, so title and category carry the seller's stamp. The
    # marketplace product type is not a Kuinn `product_type` (`ck_products_product_type` takes a
    # lowercase key): the category's template names it, so the column stays empty.
    product = await uow.products.create(
        id=product_id,
        sku=sku,
        title=listing.content.title,
        category=category,
        attributes={},
        provenance=seller_provenance(now=now),
        created_by=principal.user_id,
    )
    for key, fact in facts.items():
        await uow.facts.set_attribute(product.id, key, fact)
    await uow.listings.insert_adopted(
        AdoptedListing(
            listing_id=listing_id,
            product_id=product.id,
            marketplace=snapshot.marketplace,
            category=category,
            account_id=account_id,
            version_id=version_id,
            external_id=snapshot.asin,
            marketplace_sku=sku,
            published_at=snapshot.fetched_at,
        )
    )
    await uow.listing_versions.insert(
        NewVersion(
            id=version_id,
            listing_id=listing_id,
            version=1,
            content_json=listing.model_dump(mode="json"),
            generated_by_user_id=principal.user_id,
            origin="import",
            locale=listing.locale,
            category_template_id=current.id,
        )
    )
    await uow.listing_items.add_adopted_standalone(
        listing_id=listing_id,
        marketplace=snapshot.marketplace,
        product_id=product.id,
        seller_sku=sku,
        external_id=snapshot.asin,
        submitted_at=snapshot.fetched_at,
    )
    await uow.job_runs.enqueue(
        EnqueueSpec(
            kind=JobKind.LISTING_STATUS_SYNC,
            entity_type="listing",
            entity_id=listing_id,
            listing_id=listing_id,
            created_by=principal.user_id,
            payload=dump(StatusSyncPayload(listing_id=listing_id, reason="refresh")),
        )
    )
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action=ADOPTED_ACTION,
        entity_type="listing",
        entity_id=listing_id,
    )
    return 201, _out(product.id, listing_id, version_id, True)


async def accept_adopt(
    principal: Principal, key: str, path: str, snapshot_id: uuid.UUID
) -> tuple[int, dict[str, Any]]:
    """Idempotent Bring into Kuinn: the same key and path answer the stored status and body;
    another path under the key is 409 `IDEMPOTENCY_KEY_REUSED`."""
    from app.services.idempotency import idempotent

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        return await adopt_snapshot(uow, principal, snapshot_id)

    return await idempotent(principal, key, METHOD, path, b"", handler)
