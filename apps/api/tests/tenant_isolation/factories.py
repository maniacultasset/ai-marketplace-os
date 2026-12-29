"""Row factories for the isolation suite (S9 T16-T18): one row per TenantScoped table per
tenant, built on the admin connection with the schema-test factories (every CHECK and composite
FK satisfied), plus the NULL-tenant rows of `rules` and `audit_log`.

`build_world(conn, n)` returns a `World`: for each table, the primary-key value of each
tenant's row (`None` for a table whose key is not a single `id`)."""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import psycopg
import tests.integration.factories as f
import tests.integration.ops_support as ops
from psycopg.types.json import Jsonb

Conn = psycopg.Connection[tuple[Any, ...]]
_counter = itertools.count(1)


def table_name(model: type[Any]) -> str:
    """A mapped class's table name (typed for mypy, which sees the mixin, not the mapping)."""
    return str(model.__table__.name)


@dataclass
class World:
    tenants: list[UUID]
    rows: dict[str, dict[UUID, Any]] = field(default_factory=dict)
    platform_rows: dict[str, Any] = field(default_factory=dict)

    def put(self, table: str, tenant_id: UUID, key: Any) -> None:
        self.rows.setdefault(table, {})[tenant_id] = key


def invitation(conn: Conn, tenant_id: UUID, invited_by: UUID) -> UUID:
    n = next(_counter)
    return f.insert(  # type: ignore[no-any-return]
        conn,
        "invitations",
        tenant_id=tenant_id,
        email=f"invite{n}@x.test",
        role="operator",
        token_hash=hashlib.sha256(f"invite-{n}-{tenant_id}".encode()).digest(),
        invited_by_user_id=invited_by,
        expires_at="2099-01-01T00:00:00Z",
    )


def reset_link(conn: Conn, tenant_id: UUID, issued_by: UUID) -> UUID:
    """SI5 (0017): a live reset link for a fresh reviewer of the tenant."""
    n = next(_counter)
    target = f.member(conn, tenant_id, "reviewer")
    return f.insert(  # type: ignore[no-any-return]
        conn,
        "password_reset_links",
        tenant_id=tenant_id,
        user_id=target,
        issued_by_user_id=issued_by,
        token_hash=hashlib.sha256(f"reset-{n}-{tenant_id}".encode()).digest(),
        expires_at=conn.execute("SELECT now() + interval '1 hour'").fetchone()[0],  # type: ignore[index]
    )


def _tenant_rows(conn: Conn, world: World) -> None:
    side = ops.seed_tenant(conn)
    t = side.tenant_id
    world.tenants.append(t)
    put: Callable[[str, Any], None] = lambda table, key: world.put(table, t, key)  # noqa: E731
    put("tenants", t)
    put("listings", side.listing_id)
    put("listing_versions", side.version_id)
    put("listing_items", side.item_id)
    put("marketplace_accounts", side.account_id)
    put("batches", side.batch_id)
    membership = conn.execute(
        "SELECT id FROM tenant_memberships WHERE tenant_id = %s AND user_id = %s",
        [t, side.user_id],
    ).fetchone()
    assert membership is not None
    put("tenant_memberships", membership[0])
    put("invitations", invitation(conn, t, side.user_id))
    put("password_reset_links", reset_link(conn, t, side.user_id))
    put("business_parties", f.party(conn, t))
    f.brand_profile(conn, t)
    put("brand_profiles", None)
    style = f.product(conn, t, "style", size_run=["s"])
    put("products", side.product_id)
    colourway = f.colourway(conn, t, style)
    put("product_colourways", colourway)
    # 0004's matrix guard: a size_color cell names both axes, and its size is in the run
    put("variant_matrix_cells", f.cell(conn, t, style, colourway_id=colourway, size_key="s"))
    image_id = f.image(conn, t, side.product_id)
    put("images", image_id)
    put("image_candidates", f.image_candidate(conn, t, side.product_id, image_id))
    put("brand_documents", f.brand_document(conn, t))
    put("brand_chunks", f.brand_chunk(conn, t))
    put("audit_log", f.audit(conn, t))
    put("rules", f.rule(conn, t))
    put(
        "review_decisions",
        f.review_decision(
            conn, t, side.listing_id, side.version_id, decided_by_user_id=side.user_id
        ),
    )
    put("validation_runs", f.validation_run(conn, t, side.listing_id))
    put("agent_runs", f.agent_run(conn, t))
    put("performance", f.performance(conn, t, side.listing_id))
    put("human_tasks", f.human_task(conn, t, product_id=side.product_id))
    put("listing_issues", f.listing_issue(conn, t, side.listing_id))
    put("listing_repairs", f.listing_repair(conn, t, side.listing_id, listing_item_id=side.item_id))
    put("job_runs", ops.job_run(conn, t))
    import_id = ops.import_run(conn, side)
    put("imports", import_id)
    put("import_rows", ops.import_row(conn, t, import_id))
    # 0027 (SI14): a column map with seller sample cells
    put(
        "import_column_maps",
        f.insert(
            conn,
            "import_column_maps",
            tenant_id=t,
            status="ready",
            headers=["item sku"],
            headers_digest="0" * 64,
            mappings=Jsonb([]),
            samples={"item sku": ["A-1"]},
            created_by_user_id=side.user_id,
        ),
    )
    # 0029 (client feedback 11 Nov): a SKU counter
    put(
        "sku_counters",
        f.insert(conn, "sku_counters", tenant_id=t, code="ACME-KUR", last_value=1),
    )
    # 0040 (G2): a sheet photo link of the product
    put("photo_links", f.photo_link(conn, t, side.product_id))
    # 0042 (V2): a marketplace snapshot of the listing's SKU
    snapshot = f.listing_snapshot(conn, t, side.account_id, listing_id=side.listing_id)
    put("listing_snapshots", snapshot)
    # 0042 (V2): a draft scan of the listing's version with a result, an issue and a fix, and a
    # snapshot scan chained after it
    scan = f.health_scan(conn, t, listing_id=side.listing_id, listing_version_id=side.version_id)
    f.health_scan(conn, t, snapshot_id=snapshot, previous_scan_id=scan)
    put("health_scans", scan)
    put("health_check_results", f.health_check_result(conn, t, scan))
    put("health_issues", f.health_issue(conn, t, scan))
    fix = f.optimization_version(conn, t, side.listing_id, side.version_id, scan)
    put("optimization_versions", fix)
    # 0046 (V2 v1.1): a fix event (the log trigger also wrote the fix's `state` event) and a
    # bulk-draft item of a generate batch
    put("fix_events", f.fix_event(conn, t, fix, side.listing_id))
    batch = f.batch(conn, t, kind="generate", created_by_user_id=side.user_id)
    put("batch_items", f.batch_item(conn, t, batch, side.product_id, listing_id=side.listing_id))
    # 0047 (V2 Week 2): a keyword set of the draft scan
    put(
        "listing_keyword_sets",
        f.listing_keyword_set(conn, t, side.listing_id, side.version_id, scan_id=scan),
    )
    # 0048 (V2 Week 3): the seller's words for a missing category, of the product
    put("category_requests", f.category_request(conn, t, side.user_id, side.product_id))
    # 0050 (V2 Week 3): a stored competitor refresh of the listing, read through its account
    put("comparables", f.comparable(conn, t, side.listing_id, side.account_id))
    # 0054 (V2 Week 2): a stored research of the product itself
    f.product_comparable(conn, t, side.product_id, side.account_id)
    # 0051 (V2 Week 4): a brand's own fee table (opaque rules, no fee value)
    put("fee_tables", f.fee_table(conn, t, side.user_id))
    ops.idempotency_key(conn, side)
    put("idempotency_keys", None)
    put("refresh_tokens", ops.refresh_token(conn, side))
    put("oauth_states", ops.oauth_state(conn, side))
    # 0004's ls_guard admits a submission only for a publishing listing with an approved,
    # validated version and its publish job. The isolation suite needs one row per table, not that
    # flow (test_0004_* covers it), so these two rows skip user triggers on the admin login.
    publish_job = ops.job_run(conn, t, created_by=side.user_id)  # with its triggers (queue)
    conn.execute("SET session_replication_role = replica")
    try:
        submission_id = ops.submission(conn, side, job_id=publish_job)
        result_id = ops.field_result(conn, side, submission_id)
    finally:
        conn.execute("RESET session_replication_role")
    put("listing_submissions", submission_id)
    put("publish_field_results", result_id)


def build_world(conn: Conn, tenants: int = 2) -> World:
    """`tenants` tenants with one row in every tenant table each, and one NULL-tenant row in
    each of `rules` and `audit_log`. Runs on the caller's (admin) connection."""
    world = World(tenants=[])
    for _ in range(tenants):
        _tenant_rows(conn, world)
    world.platform_rows["rules"] = f.rule(conn, None)
    world.platform_rows["audit_log"] = f.audit(conn, None)
    return world
