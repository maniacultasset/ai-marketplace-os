"""S3 T15 (AC9): an implemented route ships its whole case matrix and drops presence-only auth."""

from __future__ import annotations

from collections import defaultdict
from typing import NoReturn

import pytest
from app.api.errors import NotImplementedYet
from app.api.v1.deps import bearer_required
from app.api.v1.surface import OPS, cases, is_stub, route, stub
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from tests.endpoint_cases import (
    REQUIRED_VARIANTS,
    Found,
    MarkerError,
    guard_failures,
    missing_cases,
    scan,
    scan_source,
    v1_routes,
)


def test_implemented_routes_have_case_matrix(v1_app: FastAPI) -> None:
    failures = [f for f in guard_failures(v1_app, scan()) if "presence-only" not in f]
    assert failures == []


def test_implemented_routes_not_presence_only(v1_app: FastAPI) -> None:
    failures = [f for f in guard_failures(v1_app, scan()) if "presence-only" in f]
    assert failures == []


# The ops S10, S12, S13, S14b, S15, S16 and S17b implement; every other /api/v1 route is still
# S3's 501 stub.
IMPLEMENTED: frozenset[str] = frozenset(
    {
        "auth_login",
        "auth_refresh",
        "auth_logout",
        "auth_me",
        "auth_switch_tenant",
        "members_list",
        "members_patch",
        "jobs_get",
        "jobs_cancel",
        "products_create",
        "products_get",
        "products_list",
        "products_update",
        "brand_profile_get",
        "brand_profile_update",
        "images_delete",
        "marketplaces_connect",
        "marketplaces_callback",
        "marketplaces_connect_confirm",
        "marketplaces_accounts",
        "marketplaces_accounts_revoke",
        "rules_list",
        "rules_dry_run",
        "products_bulk",
        "imports_list",
        "imports_get",
        "imports_rows",
        "imports_rows_retry",
        "tenants_me",
        "tenants_me_update",
        "brand_documents_upload",
        "brand_documents_list",
        "brand_documents_delete",
        "images_upload_url",
        "images_upload",
        "images_report",
        "listings_generate",
        "listings_regenerate",
        "listings_status",
        "listings_content_patch",
        "listings_validate",
        "listings_preview",
        "listings_list",
        "listings_get",
        "listings_history",
        "listings_versions",  # item 17
        "listings_requirements",  # item 16
        "listings_approve",
        "issues_list",
        "issues_dismiss",
        "tasks_list",
        "tasks_answer",
        # SI7
        "image_candidates_create",
        "size_chart_read_create",  # SI12
        "catalog_requirements_get",  # SI12
        # client feedback 11 Nov
        "catalog_categories_list",
        "catalog_category_suggest",
        "catalog_category_suggestion_get",
        "catalog_photo_check_create",  # 3.1.0
        "catalog_photo_check_get",
        "skus_availability",
        "skus_availability_check",
        "skus_suggest",
        "products_category_suggest",  # SI14
        "products_size_run_create",  # V1.1
        "images_photo_match_keep",  # V1.1
        "images_update",  # V1.1 (feedback 7)
        "tenants_create",  # ADR-0032
        "imports_column_map_create",  # SI14
        "imports_column_map_get",  # SI14
        "imports_column_map_confirm",  # SI14
        "analytics_quality",  # SI14
        "admin_quality",  # SI14
        "home_summary",  # FB6
        "home_brands",  # FB18
        "inbox_groups_list",  # G1
        "inbox_groups_answer",  # G1
        "products_photo_links_retry",  # G2
        "imports_photo_links_retry",  # G2
        "photo_links_dismiss",  # G2
        "image_candidates_list",
        "image_candidates_accept",
        "image_candidates_reject",
        # SI9
        "tasks_close",
        "products_recategorize",
        # PD1
        "products_delete",
        "products_bulk_delete",
        "products_archive",  # Chrome pass 2
        "products_unarchive",
        # S21
        "listings_publish",
        "listings_retry_fields",
        "listings_submissions",
        "listings_resolution",
        "listings_issue_history",
        "listings_fixes_apply",  # client item 20
        "listings_refresh_status",
        "analytics_get",
        "analytics_summary",
        # ADR-0019
        "signup_create",
        "signup_status",
        "signup_status_poll",
        "signup_status_reply",  # client item 2
        "admin_signup_requests_list",
        "admin_signup_requests_approve",
        "admin_signup_requests_reject",
        "admin_signup_requests_ask",  # client item 2
        # SI10
        "admin_ai_credit_get",
        "admin_ai_credit_resume",
        # DPP-1
        "auth_login_mfa",
        "auth_login_mfa_enroll",
        "auth_login_mfa_confirm",
        "auth_password_expired",
        "auth_mfa_totp_enroll",
        "auth_mfa_totp_confirm",
        "auth_security",
        "auth_mfa_recovery_codes",
        "auth_mfa_step_up",
        "auth_password_change",
        # ADR-0020
        "auth_google_config",
        "auth_google_start",
        "auth_google_callback",
        "auth_google_complete",
        "auth_google_link",
        "auth_google_unlink",
        "signup_google",
        # ADR-0023
        "auth_devices_list",
        "auth_devices_remove",
        "auth_devices_sign_out_all",
        # SI5 (ADR-0029)
        "invites_create",
        "invites_list",
        "invites_revoke",
        "invites_lookup",
        "invites_accept",
        "invites_join",
        "members_password_reset",
        "auth_password_reset",
        "admin_tenants_list",
        "admin_tenants_activate",
        "admin_tenants_extend_trial",
        # v2-3 (M4-02): the scan request, history and read (v2-0 served a fixture read)
        "listing_health_scans_create",
        "listing_health_scans_list",
        "listing_health_scans_get",
        # v2-5 (M5-02): the fix request, the fix read and the fix list
        "listing_health_scans_fix",
        "listing_health_fixes_get",
        "listing_health_fixes_list",
        "listing_health_fix_history",  # Week 1 v1.1 (M5-02)
        "listing_health_listing_fix_history",
        "listing_health_fixes_create",  # v2-5 W2-C: bulk "fix selected"
        "listing_health_fixes_rollback",  # DOC 2.13
        "listing_health_snapshots_adopt",  # v2-5 W2-B: Bring into Kuinn
        "imports_sheet_read",  # v2-2
        "imports_draft",  # v2-2
        "listings_generate_batch",  # v2-2
        "batches_get",  # v2-2
        "batches_failed_items",  # Week 1 item 5
        "batches_failed_items_csv",  # Week 1 item 5
        "batches_retry_failed",  # Week 1 item 5
        # v2-4 PR-3: continuous monitoring
        "monitoring_alerts_list",
        "monitoring_alerts_get",
        "monitoring_alerts_acknowledge",
        "monitoring_listing_timeline",
        "monitoring_listing_sent",
        "monitoring_listing_sent_resend",  # V2 week 2 T66
        "monitoring_listing_sent_keep",
        "monitoring_listings_list",  # V2 week 2 T48
        "keywords_listing_get",  # v2-6
        "keywords_listing_apply",  # v2-6
        "listing_health_listings_refresh_snapshot",  # W1 audit P0-3
        "listing_health_catalog_imports_create",  # v2-1 Week 2
        "listing_health_snapshots_list",  # v2-1 Week 2
        "analytics_ai_spend",  # W3 SPEND-06
        "catalog_category_requests_create",  # W3C-38
        "competitors_listing_get",  # W3CA-29
        "competitors_listing_refresh",  # W3CA-29
        "competitors_product_get",  # V2 week 2 T15
        "competitors_product_refresh",  # V2 week 2 T15
        "profit_calculate",  # W4-P3 (tier A)
        "profit_fee_tables_list",  # W4-P3 (tier A)
    }
)


def test_every_route_is_a_stub_in_s3(v1_app: FastAPI) -> None:
    # Every /api/v1 route, not only those with an operation_id (R1-2): a hidden route added with
    # include_in_schema=False has none and must still fail here.
    routes = list(v1_routes(v1_app))
    assert [r.label for r in routes if r.operation_id is None] == []
    assert {r.operation_id for r in routes} == set(OPS)
    assert sorted((m, r.path) for r in routes for m in r.methods) == sorted(
        (op.method, f"/api/v1{op.path}") for op in OPS.values()
    )
    assert {r.operation_id for r in routes if not is_stub(r.endpoint)} == IMPLEMENTED


def _app_with(fn_is_stub: bool) -> FastAPI:
    router = APIRouter()

    async def auth_me() -> NoReturn:
        raise NotImplementedYet("auth_me")

    handler = stub(auth_me) if fn_is_stub else auth_me
    route(router, OPS["auth_me"])(handler)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app


def _all_cases(op_id: str) -> Found:
    found: Found = defaultdict(lambda: defaultdict(set))
    for case in cases(OPS[op_id]):
        variants: set[str | None] = set(REQUIRED_VARIANTS.get(case, {None}))
        found[op_id][case] |= variants
    return found


def test_guard_flags_a_route_without_its_cases() -> None:
    failures = guard_failures(_app_with(fn_is_stub=False), scan_dir_empty())
    assert any(f.startswith("auth_me: missing endpoint cases: ") for f in failures)
    message = next(f for f in failures if "missing endpoint cases" in f)
    for needed in ("success", "missing_auth", "wrong_tenant", "invalid_token[expired]"):
        assert needed in message


def test_guard_flags_presence_only_bearer() -> None:
    # S10's route() wires require()/public(); a route that still adds S3's presence-only check
    # by hand is flagged.
    router = APIRouter()

    async def auth_me() -> NoReturn:
        raise NotImplementedYet("auth_me")

    router.add_api_route(
        "/auth/me",
        auth_me,
        methods=["GET"],
        operation_id="auth_me",
        response_model=None,
        dependencies=[Depends(bearer_required)],
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    assert guard_failures(app, _all_cases("auth_me")) == ["auth_me: presence-only bearer_required"]
    assert guard_failures(_app_with(fn_is_stub=False), _all_cases("auth_me")) == []


def test_guard_skips_stubs() -> None:
    assert guard_failures(_app_with(fn_is_stub=True), scan_dir_empty()) == []


def _app_with_hidden_route(*, stubbed: bool = False, websocket: bool = False) -> FastAPI:
    """The tester's repro (R1-2): a stub registry route plus an implemented, unauthenticated
    /api/v1 route that has no operation_id and is not in openapi.json."""
    router = APIRouter()

    async def auth_me() -> NoReturn:
        raise NotImplementedYet("auth_me")

    route(router, OPS["auth_me"])(stub(auth_me))

    async def export() -> dict[str, str]:
        return {"rows": "every tenant's products"}

    async def feed(ws: WebSocket) -> None:
        await ws.close()

    if websocket:
        router.add_api_websocket_route("/products/feed", feed)
    else:
        router.add_api_route(
            "/products/export",
            stub(export) if stubbed else export,
            methods=["GET"],
            include_in_schema=False,
        )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app


def test_guard_flags_a_hidden_route() -> None:
    failures = guard_failures(_app_with_hidden_route(), scan())
    assert failures == ["GET /api/v1/products/export: route is not in the registry"]


def test_guard_flags_a_stub_marked_hidden_route() -> None:
    failures = guard_failures(_app_with_hidden_route(stubbed=True), scan())
    assert failures == ["GET /api/v1/products/export: route is not in the registry"]


def test_guard_flags_a_hidden_websocket_route() -> None:
    failures = guard_failures(_app_with_hidden_route(websocket=True), scan())
    assert failures == ["WEBSOCKET /api/v1/products/feed: route is not in the registry"]


def test_guard_flags_a_registry_op_id_on_the_wrong_path() -> None:
    router = APIRouter()

    async def auth_me() -> NoReturn:
        raise NotImplementedYet("auth_me")

    router.add_api_route(
        "/auth/me2", stub(auth_me), methods=["GET"], operation_id="auth_me", response_model=None
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    assert guard_failures(app, scan_dir_empty()) == [
        "GET /api/v1/auth/me2: route is not in the registry"
    ]


def test_guard_flags_a_mount_under_api_v1() -> None:
    app = _app_with(fn_is_stub=True)
    app.mount("/api/v1/raw", FastAPI())
    assert guard_failures(app, scan_dir_empty()) == [
        "MOUNT /api/v1/raw: route is not in the registry"
    ]


def test_guard_ignores_routes_outside_api_v1() -> None:
    app = _app_with(fn_is_stub=True)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v10/x")
    async def other() -> dict[str, str]:
        return {}

    assert guard_failures(app, scan_dir_empty()) == []


async def _leak() -> dict[str, str]:
    return {"rows": "every tenant's products"}


def test_guard_flags_a_templated_prefix_route() -> None:
    # R2-1: a path parameter in the prefix serves /api/v1 URLs from a non-/api/v1 declared path.
    app = _app_with(fn_is_stub=True)
    app.add_api_route("/api/{ver}/products/export", _leak, methods=["GET"], include_in_schema=False)
    assert TestClient(app).get("/api/v1/products/export").status_code == 200
    assert guard_failures(app, scan()) == [
        "GET /api/{ver}/products/export: route is not in the registry"
    ]


def test_guard_flags_a_catch_all_route() -> None:
    # R2-1: a catch-all glued to the prefix.
    app = _app_with(fn_is_stub=True)
    app.add_api_route("/api/v1{rest:path}", _leak, methods=["GET"], include_in_schema=False)
    assert TestClient(app).get("/api/v1/products/export").status_code == 200
    assert guard_failures(app, scan()) == ["GET /api/v1{rest:path}: route is not in the registry"]


def test_guard_flags_a_route_in_a_sub_app_mounted_at_api() -> None:
    # R2-1: a mount above /api/v1 whose sub-app serves /v1/...; its other routes stay out of scope.
    app = _app_with(fn_is_stub=True)
    sub = FastAPI()
    sub.add_api_route("/v1/products/export", _leak, methods=["GET"])
    app.mount("/api", sub)
    assert TestClient(app).get("/api/v1/products/export").status_code == 200
    assert guard_failures(app, scan()) == [
        "GET /api/v1/products/export: route is not in the registry"
    ]


def test_guard_flags_an_opaque_mount_above_api_v1() -> None:
    # A mounted ASGI app the guard cannot look into is flagged whole when it serves /api/v1 URLs.
    async def raw(scope: object, receive: object, send: object) -> None: ...

    app = _app_with(fn_is_stub=True)
    app.mount("/api", raw)
    assert guard_failures(app, scan()) == ["MOUNT /api: route is not in the registry"]


def test_guard_flags_a_second_route_for_a_registry_op() -> None:
    # A copy of a registry op served from a mounted sub-app must not pass as the op itself.
    app = _app_with(fn_is_stub=True)

    async def auth_me() -> NoReturn:
        raise NotImplementedYet("auth_me")

    sub_copy = FastAPI()
    sub_copy.add_api_route(
        "/v1/auth/me", stub(auth_me), methods=["GET"], operation_id="auth_me", response_model=None
    )
    app.mount("/api", sub_copy)
    assert guard_failures(app, scan_dir_empty()) == [
        "GET /api/v1/auth/me: duplicate route for auth_me"
    ]


def scan_dir_empty() -> Found:
    return defaultdict(lambda: defaultdict(set))


def test_missing_cases_needs_each_variant() -> None:
    found = _all_cases("listings_approve")
    assert missing_cases(OPS["listings_approve"], found) == []
    found["listings_approve"]["maker_checker"].discard("editor_approves")
    assert missing_cases(OPS["listings_approve"], found) == ["maker_checker[editor_approves]"]
    callback = _all_cases("marketplaces_callback")
    callback["marketplaces_callback"]["bad_state"].discard("replayed")
    assert missing_cases(OPS["marketplaces_callback"], callback) == ["bad_state[replayed]"]


def test_scanner_reads_literal_markers() -> None:
    source = (
        "import pytest\n"
        '@pytest.mark.endpoint("auth_me", case="success")\n'
        "def test_a(): ...\n"
        '@pytest.mark.endpoint("auth_me", case="invalid_token", variant="expired")\n'
        "def test_b(): ...\n"
    )
    assert scan_source(source, "x.py") == [
        ("auth_me", "success", None),
        ("auth_me", "invalid_token", "expired"),
    ]


@pytest.mark.parametrize(
    "marker",
    [
        "pytest.mark.endpoint(OP, case='success')",
        "pytest.mark.endpoint('auth_me', case=CASE)",
        "pytest.mark.endpoint('auth_me', case='invalid_token', variant=V)",
        "pytest.mark.endpoint('auth_me', case=f'succ{1}')",
        "pytest.mark.endpoint('auth_me')",
        "pytest.mark.endpoint('auth_me', 'success')",
        "pytest.mark.endpoint('auth_me', case='success', **extra)",
        "pytest.mark.endpoint('auth_me', case='success', other='x')",
    ],
)
def test_scanner_rejects_non_literal_marker(marker: str) -> None:
    with pytest.raises(MarkerError):
        scan_source(f"import pytest\n@{marker}\ndef test_x(): ...\n", "x.py")


@pytest.mark.parametrize(
    "marker",
    [
        "pytest.mark.endpoint('no_such_op', case='success')",
        "pytest.mark.endpoint('auth_me', case='no_such_case')",
        "pytest.mark.endpoint('jobs_dead_letter', case='success')",
    ],
)
def test_scanner_unknown_op_or_case_fails(marker: str) -> None:
    with pytest.raises(MarkerError):
        scan_source(f"import pytest\n@{marker}\ndef test_x(): ...\n", "x.py")


def test_scan_of_the_repo_parses() -> None:
    scan()
