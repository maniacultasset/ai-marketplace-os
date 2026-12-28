"""The S26 security suites (OWASP API Top 10 as tests, secrets, prompt injection).

Every test here is marked `security` and runs in `make api-tests` against mos_test, through the
integration suite's fixtures (`auth_db`, `api`, `superuser_conn`), re-exported below.

`world2` is the two-tenant world: acme and bharat, one user per role each (S10 `build_world`),
and in each tenant one product, import, listing (with a version), image, job, marketplace
account, brand document, issue and open fact question (SI3), built on the admin connection.
Every text field carries the tenant's canary (`ACMEzq9-<hex>`, `BHARATzq9-<hex>`), so a
cross-tenant leak is a substring check.

Helpers:
- `ops(*, public=None, path_id=None)`: the registry ops, filtered;
- `call_for(op, world, slug)`: a valid request whose path and body ids name `slug`'s rows;
- `tenant_counts(conn, tenant_id)`: `count(*)` per tenant table, to prove a call changed nothing.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from tests.integration.auth_support import (
    PASSWORD,
    ROLES,
    World,
    bearer,
    build_world,
    tokens_for,
)

# The integration fixtures, re-exported for this folder (a conftest's fixtures reach only the
# tests below it).
from tests.integration.conftest import (  # noqa: F401
    LOCAL_HOSTS,
    api,
    auth_db,
    clean_tenant_db,
    db_settings,
    superuser_conn,
)

if TYPE_CHECKING:
    from app.api.v1.surface import Operation
    from tests.api_requests import Call

HERE = Path(__file__).resolve().parent
SLUGS = ("acme", "bharat")
# A category with a seeded template (tests/integration/imports_support.py), so every op that
# reads the template (validate, generate, preview, dry-run) runs its real path.
CATEGORY = "ethnic_wear_kurta_sets"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if HERE in Path(str(item.path)).resolve().parents:
            item.add_marker(pytest.mark.security)
            item.add_marker(pytest.mark.allow_hosts(LOCAL_HOSTS))


def canary_for(slug: str) -> str:
    return f"{slug.upper()}zq9-{secrets.token_hex(8)}"


@dataclass
class Side:
    slug: str
    tenant_id: uuid.UUID
    canary: str
    ids: dict[str, Any] = field(default_factory=dict)


@dataclass
class World2:
    base: World
    sides: dict[str, Side]

    def side(self, slug: str) -> Side:
        return self.sides[slug]

    def token(self, email: str, slug: str | None = None, role: str | None = None) -> str:
        return tokens_for(self.base, email, slug or email.split("@", 1)[1].split(".")[0], role)

    def headers(self, email: str, slug: str | None = None) -> dict[str, str]:
        return bearer(self.token(email, slug))

    def caller_headers(self, op: Operation) -> dict[str, str]:
        """The headers of a caller `op` lets through in acme: none for a public op; for a
        platform-admin op (ADR-0019) acme's operator, flagged a platform admin for this test
        only (no member is one in the shared world, so every role still gets its 403
        elsewhere); else the first role the op allows."""
        if op.public:
            return {}
        if op.platform_admin:
            self.base.conn.execute(
                "UPDATE users SET is_platform_admin = true WHERE email = 'operator@acme.test'"
            )
            return self.headers("operator@acme.test")
        role = next(r for r in ROLES if r in (op.roles or ()))
        return self.headers(f"{role}@acme.test")

    def foreign_values(self, slug: str) -> list[str]:
        """Every id and canary of `slug`'s side, as text (what must never cross over)."""
        side = self.sides[slug]
        values = [side.canary, str(side.tenant_id)]
        values += [str(v) for k, v in side.ids.items() if k != "storage_prefix"]
        values += [str(self.base.user(f"{r}@{slug}.test")) for r in ROLES]
        return values


def _side(conn: Any, world: World, slug: str) -> Side:
    import tests.integration.factories as f
    import tests.integration.ops_support as ops_support
    from psycopg.types.json import Jsonb

    t = world.tenant(slug)
    owner = world.user(f"owner@{slug}.test")
    operator = world.user(f"operator@{slug}.test")
    canary = canary_for(slug)
    product_id = f.product(
        conn, t, sku=f"{slug.upper()}-SKU-1", title=f"{canary} kurta", category=CATEGORY
    )
    account_id = f.marketplace_account(
        conn, t, connected_by_user_id=owner, seller_id=f"{slug.upper()}SELLER"
    )
    listing_id = f.listing(
        conn, t, product_id, marketplace_account_id=account_id, category=CATEGORY
    )
    version_id = f.version(
        conn,
        t,
        listing_id,
        generated_by_user_id=operator,
        content_json={
            "title": f"{canary} listing title",
            "bullets": ["Soft cotton fabric"],
            "description": f"{canary} listing description",
        },
    )
    conn.execute(
        "UPDATE listings SET current_version_id = %s WHERE id = %s", [version_id, listing_id]
    )
    seed = ops_support.TenantSeed(
        t, owner, product_id, account_id, listing_id, version_id, uuid.uuid4(), uuid.uuid4()
    )
    job_id = ops_support.job_run(conn, t, created_by=operator)
    # the import's own job has finished: the tenant holds one live import job (the cap is 2)
    import_job = ops_support.job_run(
        conn, t, status="succeeded", started_at="2026-10-06T00:00:00Z",
        finished_at="2026-10-06T00:00:01Z", attempt=1,
    )  # fmt: skip
    import_id = ops_support.import_run(conn, seed, filename=f"{canary}.csv", job_id=import_job)
    # client feedback 11 Nov: an answered category suggestion made before a product was saved
    suggestion_id = ops_support.job_run(
        conn, t, kind="image_compliance", entity_type="category_suggestion",
        payload_json={"category_draft": {"text": {"title": f"{canary} kurta", "attributes": {}}}},
        result_json={"status": "suggested", "candidates": [], "calibration_version": "v1"},
        status="succeeded", started_at="2026-10-06T00:00:00Z",
        finished_at="2026-10-06T00:00:01Z", attempt=1, created_by=operator,
    )  # fmt: skip
    # 3.1.0: an answered photo check made before a product was saved
    check_id = ops_support.job_run(
        conn, t, kind="image_compliance", entity_type="photo_match",
        payload_json={"photo_draft": {"title": f"{canary} kurta", "category": "kurtas",
                                      "colour": "Green"}},
        result_json={"status": "checked", "sha256": "e" * 64, "photo_match": {
            "status": "mismatch", "reason": f"{canary} photo", "product_match": 0.9,
            "colour_match": 0.05, "seen_colour": "red"}},
        status="succeeded", started_at="2026-10-06T00:00:00Z",
        finished_at="2026-10-06T00:00:01Z", attempt=1, created_by=operator,
    )  # fmt: skip
    ops_support.import_row(conn, t, import_id)
    image_id = f.image(conn, t, product_id)
    # SI7: the live main with a clean copy (a candidate's source) and a ready candidate of it
    source_image_id = f.image(
        conn,
        t,
        product_id,
        slot="main",
        clean_content_hash=uuid.uuid4().hex * 2,
        clean_mime_type="image/png",
    )
    candidate_id = f.image_candidate(
        conn, t, product_id, source_image_id, status="ready", storage_key=f"{canary}-candidate"
    )
    # G2: a failed sheet photo link of the product (the retry and dismiss path ids)
    link_id = f.photo_link(
        conn, t, product_id, status="failed", problem="not_found", requested_by=operator,
        import_id=import_id, row_number=2,
    )  # fmt: skip
    document_id = f.brand_document(conn, t, created_by=owner, filename=f"{canary}.pdf")
    issue_id = f.listing_issue(conn, t, listing_id, message=f"{canary} issue")
    # v2-4 PR-3: an open monitor alert on the listing (the monitoring alert ops' path id); monitor
    # rows are inert, so it changes no gate or status the other ops read
    alert_id = f.listing_issue(
        conn, t, listing_id, source="monitor", field_path="content.title",
        error_code="CONTENT_DRIFT", error_class="content_error", severity="warning",
        message=f"{canary} This listing changed on Amazon, not through Kuinn.",
        dedupe_key=f"monitor|content.title|CONTENT_DRIFT|sku:{canary}",
    )  # fmt: skip
    # v2-3: the listing's stored marketplace snapshot and one finished scan of it
    snapshot_id = f.listing_snapshot(
        conn, t, account_id, listing_id=listing_id, content={"title": f"{canary} snapshot"}
    )
    scan_id = f.health_scan(conn, t, snapshot_id=snapshot_id)
    # v2-5: a proposed fix of the listing from that scan (`listing_health_fixes_get`)
    fix_id = f.optimization_version(conn, t, listing_id, version_id, scan_id)
    # SI3: an open photo colour question on the product, answerable by the registry's valid
    # `tasks_answer` body ({"value": "maroon"}, tests/api_requests.py)
    task_id = f.human_task(
        conn,
        t,
        product_id=product_id,
        target_path="facts.attributes.color",
        question=f"{canary} What is the colour of this product?",
        reason=f"{canary} The photos suggest maroon, but not clearly enough to use it.",
        expected_answer={"kind": "enum", "allowed_values": ["black", "maroon", "navy blue"]},
    )
    # SI9: an open account task on the tenant's marketplace account, the one task kind
    # `tasks_close` closes (a fact question is 422 there by design)
    account_task_id = f.insert(
        conn,
        "human_tasks",
        tenant_id=t,
        kind="marketplace_error_review",
        target_path="account.listing_error",
        marketplace_account_id=account_id,
        question=f"{canary} Review the error Amazon reported for this listing.",
        reason=f"{canary} Amazon refused the listing for a reason only the seller can check.",
        expected_answer={"kind": "acknowledge"},
        resume_from="publish",
    )
    # SI5 (ADR-0029): a pending invite of the tenant (the revoke op's path id)
    invite_id = f.insert(
        conn,
        "invitations",
        tenant_id=t,
        email=f"invitee-{slug}@x.test",
        role="reviewer",
        token_hash=hashlib.sha256(f"invite-{canary}".encode()).digest(),
        invited_by_user_id=owner,
        expires_at="2099-01-01T00:00:00Z",
    )
    # SI14: a ready column map whose first column waits for the seller, answerable by the
    # registry's valid `imports_column_map_confirm` body (position 1 -> seller_sku)
    map_id = f.insert(
        conn,
        "import_column_maps",
        tenant_id=t,
        status="ready",
        headers=[f"{canary} Item No", "product_name", "category"],
        headers_digest="0" * 64,
        mappings=Jsonb(
            [
                {"position": 1, "key": None, "method": "none", "confidence": 0.0,
                 "needs_review": True},
                {"position": 2, "key": "product_name", "method": "exact", "confidence": 1.0,
                 "needs_review": False},
                {"position": 3, "key": "category", "method": "exact", "confidence": 1.0,
                 "needs_review": False},
            ]
        ),
        samples={},
        created_by_user_id=owner,
    )  # fmt: skip
    # v2-2: a `generate` batch of the tenant (the batch read's path id)
    batch_id = f.batch(conn, t, kind="generate", item_count=1, created_by_user_id=operator)
    ids: dict[str, Any] = {
        "batch_id": batch_id,
        "product_id": product_id,
        "map_id": map_id,
        "suggestion_id": suggestion_id,
        "check_id": check_id,
        "account_id": account_id,
        "marketplace_account_id": account_id,  # Week 2: the catalog import body
        "listing_id": listing_id,
        "listing_version_id": version_id,
        "job_id": job_id,
        "import_id": import_id,
        "image_id": image_id,
        "source_image_id": source_image_id,
        "candidate_id": candidate_id,
        "link_id": link_id,
        "document_id": document_id,
        "issue_id": issue_id,
        "alert_id": alert_id,
        "snapshot_id": snapshot_id,
        "scan_id": scan_id,
        "fix_id": fix_id,
        "task_id": task_id,
        "account_task_id": account_task_id,
        "invite_id": invite_id,
        "user_id": operator,
        "target_tenant_id": t,
        "storage_prefix": f"{t}/images/",
    }
    return Side(slug, t, canary, ids)


def build_world2(conn: Any) -> World2:
    from tests.integration.imports_support import seed_templates
    from tests.integration.products_support import seed_dictionary
    from tests.support.rate_limits import reset_rate_limits

    seed_dictionary(conn)
    seed_templates(conn)
    base = build_world(conn)
    sides = {slug: _side(conn, base, slug) for slug in SLUGS}
    reset_rate_limits(conn)
    return World2(base, sides)


@pytest.fixture
def world2(auth_db: Any) -> World2:  # noqa: F811 - the re-exported fixture
    return build_world2(auth_db)


@pytest.fixture(autouse=True)
def _listing_health_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """v2-0: Listing Health on, so the fixture scan read (`listing_health_scans_get`) answers
    for real instead of the switched-off 501, which the 5xx checks would flag. v2-4: the
    monitoring routes (`monitoring_*`) need both switches. v2-6: keywords (`keywords_listing_*`)
    ride the health scan and need both switches. Week 2: the catalog import
    (`listing_health_catalog_imports_create`) needs its own switch and Listing Health. W3
    SPEND-06: the AI spend view (`analytics_ai_spend`) needs its own switch; W3C-38 the
    category request (`catalog_category_requests_create`) its own; W3CA-29 competitors
    (`competitors_listing_*`) need their switch and Listing Health; W4-P1 profit
    (`profit_*`) its own switch alone."""
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("MONITORING_ENABLED", "on")
    monkeypatch.setenv("KEYWORDS_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ADOPT_ENABLED", "on")  # v2-5 W2-B: the adopt answers
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_FIXES_ENABLED", "on")  # the fix requests past the switch
    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    monkeypatch.setenv("CATEGORY_REQUESTS_ENABLED", "on")  # W3C-38
    monkeypatch.setenv("COMPETITORS_ENABLED", "on")  # W3CA-29, with Listing Health
    monkeypatch.setenv("PROFIT_ENABLED", "on")  # W4-P1/P3, alone
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def ops(
    *, public: bool | None = None, path_id: bool | None = None, body: bool | None = None
) -> list[Operation]:
    from app.api.v1.surface import OPS

    out = list(OPS.values())
    if public is not None:
        out = [op for op in out if op.public is public]
    if path_id is not None:
        out = [op for op in out if (op.path_id is not None) is path_id]
    if body is not None:
        out = [op for op in out if op.has_body is body]
    return out


def ids_of(items: Iterable[Operation]) -> list[str]:
    return [op.op_id for op in items]


def resolve_id(world: World2, slug: str, name: str) -> Any:
    """The id `name` (a path id or body id, a list item's `items[].x` or
    `image_uploads[].storage_key` included) names in `slug`'s side."""
    key = name.rsplit("[].", 1)[-1]
    if key == "product_ids[]":  # PD1: a list of product ids
        key = "product_id"
    if key in {"images", "storage_key"}:
        return world.side(slug).ids["image_id"]
    return world.side(slug).ids[key]


# The world id an op's path names where the op takes one kind of row only
PATH_ID_KEY = {"tasks_close": "account_task_id"}


def call_for(op: Operation, world: World2, slug: str) -> Call:
    """`valid_request(op)` with every path and body id naming `slug`'s rows."""
    from tests.api_requests import valid_request

    call = valid_request(op)
    side = world.side(slug)
    if op.path_id:
        value = str(side.ids[PATH_ID_KEY.get(op.op_id, op.path_id)])
        placeholder = "0b1c2d3e-0000-4000-8000-00000000abcd"
        call.url = call.url.replace(placeholder, value)
    if call.json is not None:
        body = dict(call.json)
        if op.op_id == "products_create":
            body["category"] = CATEGORY
        if op.op_id == "rules_dry_run":
            body["listing"] = {**body["listing"], "category": CATEGORY}
        if op.op_id == "auth_password_change":
            # DPP-1 (ADR-0021): a wrong current password is a 422 by design, so the valid call
            # carries the seeded caller's real one
            body["current_password"] = PASSWORD
        if op.op_id == "catalog_category_requests_create":
            # W3C-38: the valid body leaves the optional product out (tests/api_requests.py), so
            # the side's product is named here and a foreign call sends a foreign product_id
            body["product_id"] = str(side.ids["product_id"])
        if op.op_id == "catalog_photo_check_create":  # 3.1.0: a photo of the side's tenant
            body["storage_key"] = "/".join(
                (
                    str(side.tenant_id),
                    str(side.ids["product_id"]),
                    "images",
                    str(side.ids["image_id"]),
                )
            )
        for name in (
            "product_id",
            "listing_id",
            "target_tenant_id",
            "source_image_id",
            "marketplace_account_id",
        ):
            if name in body:
                body[name] = str(side.ids[name])
        if "targets" in body:  # v2-3: a scan of the side's listing
            body["targets"] = [{"listing_id": str(side.ids["listing_id"])}]
        if "product_ids" in body:  # PD1
            body["product_ids"] = [str(side.ids["product_id"])]
        if "items" in body:
            body["items"] = [
                {
                    **item,
                    # an item names the side's listing, or (v2-5 W2-C bulk fix) its scan
                    **(
                        {"scan_id": str(side.ids["scan_id"])}
                        if "scan_id" in item
                        else {"listing_id": str(side.ids["listing_id"])}
                    ),
                    **(
                        {"listing_version_id": str(side.ids["listing_version_id"])}
                        if "listing_version_id" in item
                        else {}
                    ),
                }
                for item in body["items"]
            ]
        call.json = body
    if call.data is not None and "product_id" in call.data:
        call.data = {**call.data, "product_id": str(side.ids["product_id"])}
    if op.idempotency:
        call.headers["Idempotency-Key"] = f"s26-{uuid.uuid4().hex}"
    return call


async def send(client: Any, call: Call, headers: dict[str, str]) -> Any:
    kwargs: dict[str, Any] = {"headers": {**call.headers, **headers}, "params": call.params}
    if call.json is not None:
        kwargs["json"] = call.json
    if call.files is not None:
        kwargs["files"] = call.files
    if call.data is not None:
        kwargs["data"] = call.data
    return await client.request(call.method, call.url, **kwargs)


def tenant_tables(conn: Any) -> list[str]:
    rows = conn.execute(
        "SELECT c.table_name FROM information_schema.columns c "
        "JOIN information_schema.tables t USING (table_schema, table_name) "
        "WHERE c.table_schema = 'public' AND c.column_name = 'tenant_id' "
        "AND t.table_type = 'BASE TABLE' ORDER BY 1"
    ).fetchall()
    return [r[0] for r in rows]


def tenant_counts(conn: Any, tenant_id: uuid.UUID) -> dict[str, int]:
    """`count(*)` of `tenant_id`'s rows per tenant table, on the admin connection."""
    from psycopg import sql

    out: dict[str, int] = {}
    for table in tenant_tables(conn):
        query = sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(
            sql.Identifier(table)
        )
        row = conn.execute(query, [tenant_id]).fetchone()
        out[table] = int(row[0]) if row else 0
    return out


def tenant_fingerprint(conn: Any, tenant_id: uuid.UUID) -> dict[str, str]:
    """An md5 of every tenant table's rows for `tenant_id` (catches updates, not only inserts)."""
    from psycopg import sql

    out: dict[str, str] = {}
    for table in tenant_tables(conn):
        query = sql.SQL(
            "SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) "
            "FROM {} t WHERE tenant_id = %s"
        ).format(sql.Identifier(table))
        row = conn.execute(query, [tenant_id]).fetchone()
        out[table] = str(row[0]) if row else ""
    return out


def walk(value: Any) -> Iterable[tuple[str, Any]]:
    """Every (key, value) pair in a JSON body, at any depth."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key, inner
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)


# ---- a production app (API5, API8): the CI block plus what a deployed boot needs ----


def prod_env() -> dict[str, str]:
    from tests.support.deployed_env import DEPLOYED_S15_ENV

    return {
        "APP_ENV": "production",
        "DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:5432/x",
        "JWT_SECRET": "x" * 32,
        "SENTRY_DSN": "https://public@o0.ingest.example.invalid/0",
        "ADMIN_ENABLED": "false",
        **DEPLOYED_S15_ENV,
    }


@pytest.fixture
async def prod_client(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An httpx client on `create_app()` under APP_ENV=production (no database is touched)."""
    import httpx
    from app.core.config import get_settings
    from tests.conftest import CI_DATABASE_URL, CI_JWT_SECRET

    # `app.main` builds a module-level app on first import, so a worker whose first test is this
    # one would boot it on `clean_env`'s empty env and exit. Import it under the CI env block.
    for key, value in {
        "APP_ENV": "local",
        "DATABASE_URL": CI_DATABASE_URL,
        "JWT_SECRET": CI_JWT_SECRET,
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    import app.main

    for key, value in prod_env().items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    monkeypatch.setattr(app.main, "init_sentry", lambda _: False)
    transport = httpx.ASGITransport(app=app.main.create_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    get_settings.cache_clear()


# ---- API7/API10: every outbound connection the code under test opens ----


@pytest.fixture
def socket_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Records the (host, port) of every Python-level socket connect and every httpx request
    while the test runs (libpq, the database driver, connects in C and is not seen). The real
    call still happens, under pytest-socket's host allow-list."""
    import socket

    import httpx

    seen: list[tuple[str, int]] = []
    sock_cls = socket.socket
    connect, connect_ex = sock_cls.connect, sock_cls.connect_ex

    def _record(address: Any) -> None:
        if isinstance(address, tuple) and len(address) >= 2:
            seen.append((str(address[0]), int(address[1])))
        else:
            seen.append((str(address), 0))

    def spy_connect(self: Any, address: Any) -> Any:
        _record(address)
        return connect(self, address)

    def spy_connect_ex(self: Any, address: Any) -> Any:
        _record(address)
        return connect_ex(self, address)

    monkeypatch.setattr(sock_cls, "connect", spy_connect)
    monkeypatch.setattr(sock_cls, "connect_ex", spy_connect_ex)
    for transport in (httpx.AsyncHTTPTransport, httpx.ASGITransport):
        original = transport.handle_async_request

        def make(orig: Any) -> Any:
            async def spy(self: Any, request: Any) -> Any:
                if request.url.host != "testserver":
                    seen.append((request.url.host, request.url.port or 0))
                return await orig(self, request)

            return spy

        monkeypatch.setattr(transport, "handle_async_request", make(original))
    return seen
