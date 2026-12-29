"""S3 T6 (AC1, AC5, AC9; D1, D9, D10): the frozen `/api/v1` operation registry."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from app.api.v1.surface import (
    ALL_ROLES,
    CASES,
    OPS,
    Operation,
    cases,
    declared_responses,
)
from app.core.rbac import Action
from mkos_schemas.codes import ErrorCode

# The frozen list (PLAN D1): 35 operations at S3 plus S10's switch and members (38), no
# dead-letter path. Later steps add ops as
# "merged literal + N" (S10 38, S15 40, S16 43, S19 47, S20 48, S21 50, ADR-0019 55, DPP-1 65,
# ADR-0020 72, SI1 79, SI3 80, SI5 91).
FROZEN: tuple[tuple[str, str, str], ...] = (
    ("auth_login", "POST", "/auth/login"),
    ("auth_refresh", "POST", "/auth/refresh"),
    ("auth_logout", "POST", "/auth/logout"),
    ("auth_me", "GET", "/auth/me"),
    ("auth_switch_tenant", "POST", "/auth/switch-tenant"),
    # DPP-1: MFA, step-up and passwords (55 + 10)
    ("auth_login_mfa", "POST", "/auth/login/mfa"),
    ("auth_login_mfa_enroll", "POST", "/auth/login/mfa/enroll"),
    ("auth_login_mfa_confirm", "POST", "/auth/login/mfa/confirm"),
    ("auth_password_expired", "POST", "/auth/password/expired"),
    ("auth_mfa_totp_enroll", "POST", "/auth/mfa/totp/enroll"),
    ("auth_mfa_totp_confirm", "POST", "/auth/mfa/totp/confirm"),
    ("auth_security", "GET", "/auth/security"),
    ("auth_mfa_recovery_codes", "POST", "/auth/mfa/recovery-codes"),
    ("auth_mfa_step_up", "POST", "/auth/mfa/step-up"),
    ("auth_password_change", "POST", "/auth/password"),
    # SI5: the copied reset link's redeem (80 + 1)
    ("auth_password_reset", "POST", "/auth/password/reset"),
    # ADR-0020: Google sign-in (65 + 7, with signup_google below)
    ("auth_google_config", "GET", "/auth/google/config"),
    ("auth_google_start", "GET", "/auth/google/start"),
    ("auth_google_callback", "GET", "/auth/google/callback"),
    ("auth_google_complete", "POST", "/auth/google/complete"),
    ("auth_google_link", "POST", "/auth/google/link"),
    ("auth_google_unlink", "POST", "/auth/google/unlink"),
    # ADR-0023: trusted browsers (72 + 3)
    ("auth_devices_list", "GET", "/auth/devices"),
    ("auth_devices_remove", "DELETE", "/auth/devices/{device_id}"),
    ("auth_devices_sign_out_all", "POST", "/auth/devices/sign-out-all"),
    ("members_list", "GET", "/members"),
    ("members_patch", "PATCH", "/members/{user_id}"),
    # SI5: reset links and team invites (+ 7)
    ("members_password_reset", "POST", "/members/{user_id}/password-reset"),
    ("invites_create", "POST", "/invites"),
    ("invites_list", "GET", "/invites"),
    ("invites_revoke", "POST", "/invites/{invite_id}/revoke"),
    ("invites_lookup", "POST", "/invites/lookup"),
    ("invites_accept", "POST", "/invites/accept"),
    ("invites_join", "POST", "/invites/join"),
    ("tenants_me", "GET", "/tenants/me"),
    # S16: the profile update, the document list and delete (40 + 3)
    ("tenants_me_update", "PATCH", "/tenants/me"),
    ("tenants_create", "POST", "/tenants"),  # ADR-0032: an owner adds another brand
    ("brand_documents_upload", "POST", "/brand/documents"),
    ("brand_documents_list", "GET", "/brand/documents"),
    ("brand_documents_delete", "DELETE", "/brand/documents/{document_id}"),
    # SI1: the brand profile (76 + 2)
    ("brand_profile_get", "GET", "/brand-profile"),
    ("brand_profile_update", "PATCH", "/brand-profile"),
    ("products_create", "POST", "/products"),
    ("products_list", "GET", "/products"),
    ("products_get", "GET", "/products/{product_id}"),
    # SI1: the product edit (75 + 1)
    ("products_update", "PATCH", "/products/{product_id}"),
    ("products_recategorize", "POST", "/products/{product_id}/recategorize"),  # SI9
    ("products_bulk", "POST", "/products/bulk"),
    ("products_delete", "DELETE", "/products/{product_id}"),  # PD1
    ("products_archive", "POST", "/products/{product_id}/archive"),  # Chrome pass 2
    ("products_unarchive", "POST", "/products/{product_id}/unarchive"),  # Chrome pass 2
    ("products_bulk_delete", "POST", "/products/bulk-delete"),  # PD1
    ("imports_list", "GET", "/imports"),
    ("imports_get", "GET", "/imports/{import_id}"),
    ("imports_rows", "GET", "/imports/{import_id}/rows"),
    ("imports_rows_retry", "POST", "/imports/{import_id}/rows/retry"),
    ("listings_generate", "POST", "/listings/generate"),
    ("listings_validate", "POST", "/listings/validate"),
    ("listings_approve", "POST", "/listings/approve"),
    ("listings_publish", "POST", "/listings/publish"),
    ("listings_list", "GET", "/listings"),
    ("listings_get", "GET", "/listings/{listing_id}"),
    ("listings_preview", "GET", "/listings/{listing_id}/preview"),
    ("listings_requirements", "GET", "/listings/{listing_id}/requirements"),  # item 16 (+ 1)
    ("listings_status", "GET", "/listings/{listing_id}/status"),
    # S19: the audit history (44 + 1)
    ("listings_history", "GET", "/listings/{listing_id}/history"),
    ("listings_versions", "GET", "/listings/{listing_id}/versions"),  # item 17 (+ 1)
    ("listings_content_patch", "PATCH", "/listings/{listing_id}/content"),
    ("listings_regenerate", "POST", "/listings/{listing_id}/regenerate"),
    ("listings_retry_fields", "POST", "/listings/{listing_id}/publish/retry-fields"),
    ("listings_submissions", "GET", "/listings/{listing_id}/submissions"),
    ("listings_resolution", "GET", "/listings/{listing_id}/resolution"),
    ("listings_issue_history", "GET", "/listings/{listing_id}/issue-history"),
    ("listings_fixes_apply", "POST", "/listings/{listing_id}/fixes/apply"),  # client item 20
    ("listings_refresh_status", "POST", "/listings/{listing_id}/refresh-status"),
    ("marketplaces_connect", "POST", "/marketplaces/connect"),
    ("marketplaces_callback", "GET", "/marketplaces/{marketplace}/callback"),
    ("marketplaces_accounts", "GET", "/marketplaces/accounts"),
    # S15: the confirm and the revoke (38 + 2)
    ("marketplaces_connect_confirm", "POST", "/marketplaces/connect/confirm"),
    ("marketplaces_accounts_revoke", "POST", "/marketplaces/accounts/{account_id}/revoke"),
    ("images_upload_url", "POST", "/images/upload-url"),
    ("images_upload", "POST", "/images/upload"),
    ("images_report", "GET", "/images/{image_id}/report"),
    # SI1: the image delete (78 + 1)
    ("images_delete", "DELETE", "/images/{image_id}"),
    # V1.1 (client feedback item 7): move a saved photo to another view
    ("images_update", "PATCH", "/images/{image_id}"),
    ("image_candidates_create", "POST", "/products/{product_id}/image-candidates"),
    ("image_candidates_list", "GET", "/products/{product_id}/image-candidates"),
    ("image_candidates_accept", "POST", "/image-candidates/{candidate_id}/accept"),
    ("image_candidates_reject", "POST", "/image-candidates/{candidate_id}/reject"),
    ("rules_list", "GET", "/rules"),
    ("rules_dry_run", "POST", "/rules/dry-run"),
    ("jobs_get", "GET", "/jobs/{job_id}"),
    ("jobs_cancel", "POST", "/jobs/{job_id}/cancel"),
    # S19: the issue and task inboxes (45 + 3)
    ("issues_list", "GET", "/issues"),
    ("issues_dismiss", "POST", "/issues/{issue_id}/dismiss"),
    ("tasks_list", "GET", "/tasks"),
    # SI3: the fact-question answer (79 + 1)
    ("tasks_answer", "POST", "/tasks/{task_id}/answer"),
    ("tasks_close", "POST", "/tasks/{task_id}/close"),  # SI9
    ("analytics_get", "GET", "/analytics"),
    ("analytics_summary", "GET", "/analytics/summary"),
    # ADR-0019: self-serve sign-up and the platform admin's queue (50 + 5)
    ("signup_create", "POST", "/signup"),
    ("signup_status", "POST", "/signup/status"),
    ("signup_status_poll", "POST", "/signup/status/poll"),  # ADR-0019 amendment (+ 1)
    ("signup_status_reply", "POST", "/signup/status/reply"),  # client item 2 (+ 1)
    ("signup_google", "POST", "/signup/google"),
    ("admin_signup_requests_list", "GET", "/admin/signup-requests"),
    ("admin_signup_requests_approve", "POST", "/admin/signup-requests/{request_id}/approve"),
    ("admin_signup_requests_reject", "POST", "/admin/signup-requests/{request_id}/reject"),
    ("admin_signup_requests_ask", "POST", "/admin/signup-requests/{request_id}/ask"),  # (+ 1)
    # SI5: trial recovery (+ 3)
    ("admin_tenants_list", "GET", "/admin/tenants"),
    ("admin_tenants_activate", "POST", "/admin/tenants/{target_tenant_id}/activate"),
    ("admin_tenants_extend_trial", "POST", "/admin/tenants/{target_tenant_id}/extend-trial"),
    # SI10: the platform admin's AI credit card (95 + 2)
    ("admin_ai_credit_get", "GET", "/admin/ai-credit"),
    ("admin_ai_credit_resume", "POST", "/admin/ai-credit/resume"),
    # SI12: the size-chart read and the marketplace needs (100 + 2)
    ("size_chart_read_create", "POST", "/products/{product_id}/size-chart-read"),
    ("catalog_requirements_get", "GET", "/catalog/requirements"),
    # client feedback 11 Nov: the category picker, the suggestion before save, the SKU help
    ("catalog_categories_list", "GET", "/catalog/categories"),
    ("catalog_category_suggest", "POST", "/catalog/category-suggestions"),
    (
        "catalog_category_suggestion_get",
        "GET",
        "/catalog/category-suggestions/{suggestion_id}",
    ),
    # 3.1.0: the photo check before save
    ("catalog_photo_check_create", "POST", "/catalog/photo-checks"),
    ("catalog_photo_check_get", "GET", "/catalog/photo-checks/{check_id}"),
    ("skus_availability", "GET", "/skus/availability"),
    ("skus_availability_check", "POST", "/skus/availability-check"),  # item 3: the batch
    ("skus_suggest", "POST", "/skus/suggestion"),
    # SI14: the V1.1 assist
    ("products_category_suggest", "POST", "/products/{product_id}/category-suggestion"),
    # V1.1 (client input 8 Nov): the size run from the saved size chart
    ("products_size_run_create", "POST", "/products/{product_id}/size-run"),
    ("imports_column_map_create", "POST", "/imports/column-maps"),
    ("imports_column_map_get", "GET", "/imports/column-maps/{map_id}"),
    ("imports_column_map_confirm", "POST", "/imports/column-maps/{map_id}/confirm"),
    # V1.1 (client feedback item 9): keep a photo the photo match questioned
    ("images_photo_match_keep", "POST", "/images/{image_id}/photo-match/keep"),
    ("analytics_quality", "GET", "/analytics/quality"),
    ("admin_quality", "GET", "/admin/quality"),
    # client feedback 11 Nov 2026, item 6: the Home summary
    ("home_summary", "GET", "/home/summary"),
    # client feedback 11 Nov 2026, item 18: every brand of the caller
    ("home_brands", "GET", "/home/brands"),
    # G1 (prod bulk test, 15 Nov 2026): the grouped Inbox and one answer for many products
    ("inbox_groups_list", "GET", "/inbox/groups"),
    ("inbox_groups_answer", "POST", "/inbox/groups/answer"),
    # G2: photos from spreadsheet links (131 + 3)
    ("products_photo_links_retry", "POST", "/products/{product_id}/photo-links/retry"),
    ("imports_photo_links_retry", "POST", "/imports/{import_id}/photo-links/retry"),
    ("photo_links_dismiss", "DELETE", "/photo-links/{link_id}"),
    # v2-0 (136 + 7): the Listing Health ops, final shapes, 501 until their owner steps
    ("listing_health_scans_create", "POST", "/listing-health/scans"),
    ("listing_health_scans_list", "GET", "/listing-health/scans"),
    ("listing_health_scans_get", "GET", "/listing-health/scans/{scan_id}"),
    ("listing_health_scans_fix", "POST", "/listing-health/scans/{scan_id}/fix"),
    ("listing_health_snapshots_list", "GET", "/listing-health/snapshots"),
    ("listing_health_snapshots_adopt", "POST", "/listing-health/snapshots/{snapshot_id}/adopt"),
    ("listing_health_fixes_get", "GET", "/listing-health/fixes/{fix_id}"),
    ("listing_health_fixes_list", "GET", "/listing-health/fixes"),
    # Week 1 v1.1 (M5-02, 148 + 2): the fix history
    ("listing_health_fix_history", "GET", "/listing-health/fixes/{fix_id}/history"),
    (
        "listing_health_listing_fix_history",
        "GET",
        "/listing-health/listings/{listing_id}/fix-history",
    ),
    # v2-5 W2-C (157 + 1): bulk "fix selected"
    ("listing_health_fixes_create", "POST", "/listing-health/fixes"),
    # DOC 2.13: put back the text a sent fix replaced
    ("listing_health_fixes_rollback", "POST", "/listing-health/fixes/{fix_id}/rollback"),
    # v2-4 PR-3 (153 + 4): continuous monitoring, 3.x MINOR new paths
    ("monitoring_alerts_list", "GET", "/monitoring/alerts"),
    ("monitoring_alerts_get", "GET", "/monitoring/alerts/{alert_id}"),
    ("monitoring_alerts_acknowledge", "POST", "/monitoring/alerts/{alert_id}/acknowledge"),
    # V2 week 2 T48 (171 + 1)
    ("monitoring_listings_list", "GET", "/monitoring/listings"),
    ("monitoring_listing_timeline", "GET", "/monitoring/listings/{listing_id}/timeline"),
    ("monitoring_listing_sent", "GET", "/monitoring/listings/{listing_id}/sent"),
    # V2 week 2 T66
    ("monitoring_listing_sent_resend", "POST", "/monitoring/listings/{listing_id}/sent/resend"),
    ("monitoring_listing_sent_keep", "POST", "/monitoring/listings/{listing_id}/sent/keep"),
    # v2-2 (143 + 4): bulk listing
    ("imports_sheet_read", "POST", "/imports/sheet-read"),
    ("imports_draft", "POST", "/imports/{import_id}/draft"),
    ("listings_generate_batch", "POST", "/listings/generate/batch"),
    ("batches_get", "GET", "/batches/{batch_id}"),
    # Week 1 v1.1 item 5 (148 + 3): the partial-failure report and "retry failed only"
    ("batches_failed_items", "GET", "/batches/{batch_id}/failed-items"),
    ("batches_failed_items_csv", "GET", "/batches/{batch_id}/failed-items.csv"),
    ("batches_retry_failed", "POST", "/batches/{batch_id}/retry-failed"),
    # v2-6 Week 2 (154 + 2): keywords
    ("keywords_listing_get", "GET", "/keywords/listings/{listing_id}"),
    ("keywords_listing_apply", "POST", "/keywords/listings/{listing_id}/apply"),
    # W1 audit P0-3 (153 + 1): the staff snapshot refresh
    (
        "listing_health_listings_refresh_snapshot",
        "POST",
        "/listing-health/listings/{listing_id}/refresh-snapshot",
    ),
    # v2-1 Week 2 (160 + 1): the catalog import
    ("listing_health_catalog_imports_create", "POST", "/listing-health/catalog-imports"),
    # W3 SPEND-06 (162 + 1): the brand's AI spend view
    ("analytics_ai_spend", "GET", "/analytics/ai-spend"),
    # W3C-38 (163 + 1): the seller's words for a missing category
    ("catalog_category_requests_create", "POST", "/catalog/category-requests"),
    # W3CA-29 (164 + 2): competitors
    ("competitors_listing_get", "GET", "/competitors/listings/{listing_id}"),
    ("competitors_listing_refresh", "POST", "/competitors/listings/{listing_id}/refresh"),
    # V2 week 2 T15 (175 + 2): the same for a product with no listing
    ("competitors_product_get", "GET", "/competitors/products/{product_id}"),
    ("competitors_product_refresh", "POST", "/competitors/products/{product_id}/refresh"),
    # W4-P1 (166 + 3): profit (v2-6), 501 stubs until W4-P3
    ("profit_calculate", "POST", "/profit/calculate"),
    ("profit_fee_tables_list", "GET", "/profit/fee-tables"),
    ("profit_fee_tables_update", "PATCH", "/profit/fee-tables/{fee_table_id}"),
)

E = ErrorCode


def test_registry_equals_frozen_list() -> None:
    assert len(FROZEN) == len(OPS)
    assert tuple((op.op_id, op.method, op.path) for op in OPS.values()) == FROZEN
    assert all(key == op.op_id for key, op in OPS.items())
    assert not any("dead-letter" in op.path for op in OPS.values())


def test_paths_prefixless_and_unique() -> None:
    seen: set[tuple[str, str]] = set()
    for op in OPS.values():
        assert op.path.startswith("/"), op.op_id
        assert not op.path.startswith("/api"), op.op_id
        assert not op.path.endswith("/"), op.op_id
        assert (op.method, op.path) not in seen, op.op_id
        seen.add((op.method, op.path))


def _op(**changes: Any) -> Operation:
    base = Operation(
        op_id="x_op",
        method="GET",
        path="/x",
        status=200,
        response_model=None,
        group="x",
        summary="x",
        owner_step="S99",
        action=Action.TENANT_READ,
    )
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize(
    ("changes", "present", "absent"),
    [
        (
            {},
            {"success", "missing_auth", "invalid_token", "wrong_tenant"},
            {"validation", "wrong_role", "not_found", "conflict"},
        ),
        (
            {"public": True, "action": None, "roles": frozenset()},
            {"success"},
            {"missing_auth", "invalid_token", "wrong_tenant", "wrong_role"},
        ),
        ({"query": ("limit",)}, {"validation"}, set()),
        ({"has_body": True, "method": "POST"}, {"validation"}, set()),
        ({"path": "/x/{x_id}", "path_id": "x_id"}, {"validation", "not_found"}, set()),
        ({"has_body": True, "body_ids": ("images",)}, {"not_found"}, set()),
        ({"roles": frozenset({"owner"})}, {"wrong_role"}, set()),
        ({"idempotency": True}, {"conflict", "validation"}, set()),
        ({"if_match": True, "conflict_code": E.STALE_VERSION}, {"conflict", "validation"}, set()),
        ({"maker_checker": True}, {"maker_checker"}, set()),
        (
            {"path": "/x/{x_id}", "path_id": "x_id", "conflict_code": E.LISTING_BUSY},
            {"conflict", "not_found"},
            {"wrong_role"},
        ),
        (
            {"oauth_state": True, "public": True, "action": None, "roles": frozenset()},
            {"bad_state"},
            {"conflict"},
        ),
    ],
)
def test_case_rules(changes: dict[str, Any], present: set[str], absent: set[str]) -> None:
    got = cases(_op(**changes))
    assert present <= got
    assert not (absent & got)
    assert got <= set(CASES)


def test_maker_checker_and_bad_state_rows() -> None:
    assert "maker_checker" in cases(OPS["listings_approve"])
    assert "bad_state" in cases(OPS["marketplaces_callback"])
    assert [o.op_id for o in OPS.values() if "maker_checker" in cases(o)] == ["listings_approve"]
    assert [o.op_id for o in OPS.values() if "bad_state" in cases(o)] == [
        "marketplaces_callback",
        "marketplaces_connect_confirm",
    ]


def test_confirm_and_revoke_case_rows() -> None:
    """S15: the confirm is a mutating, authenticated consume of the pending handle (its 409s are
    the seller conflict and the uniform bad handle); the revoke is a path-id write with no key
    (naturally idempotent)."""
    assert cases(OPS["marketplaces_connect_confirm"]) == {
        "success",
        "validation",
        "missing_auth",
        "invalid_token",
        "wrong_tenant",
        "wrong_role",
        "conflict",
        "bad_state",
    }
    assert cases(OPS["marketplaces_accounts_revoke"]) == {
        "success",
        "validation",
        "missing_auth",
        "invalid_token",
        "wrong_tenant",
        "wrong_role",
        "not_found",
    }
    assert not OPS["marketplaces_accounts_revoke"].idempotency


def test_storage_key_body_fields_count_as_body_ids() -> None:
    assert "images" in OPS["products_create"].body_ids
    assert "storage_key" in OPS["images_upload"].body_ids
    for op_id in ("products_create", "images_upload"):
        assert {"not_found", "wrong_tenant"} <= cases(OPS[op_id])


D9_IDEMPOTENT = {
    "products_bulk",
    "imports_rows_retry",
    "listings_generate",
    "listings_approve",
    "listings_publish",
    "listings_regenerate",
    "listings_retry_fields",
    "jobs_cancel",
    "brand_documents_upload",
    "images_upload",
    "issues_dismiss",  # S19
    "listings_refresh_status",  # S21
    "tasks_answer",  # SI3
    "image_candidates_create",  # SI7
    "size_chart_read_create",  # SI12
    "products_category_suggest",  # SI14
    "imports_column_map_create",  # SI14
    "imports_column_map_confirm",  # SI14
    "products_size_run_create",  # V1.1
    "catalog_category_suggest",  # client feedback 11 Nov
    "catalog_photo_check_create",  # 3.1.0
    "catalog_category_requests_create",  # W3C-38
    "competitors_listing_refresh",  # W3CA-29
    "competitors_product_refresh",  # V2 week 2 T15
    "skus_suggest",  # client feedback 11 Nov
    "images_photo_match_keep",  # V1.1
    "image_candidates_accept",  # SI7
    "image_candidates_reject",  # SI7
    "tasks_close",  # SI9
    "products_bulk_delete",  # PD1
    "tenants_create",  # ADR-0032
    "inbox_groups_answer",  # G1
    "products_photo_links_retry",  # G2
    "imports_photo_links_retry",  # G2
    "listing_health_scans_create",  # v2-0 (v2-3 builds it)
    "listing_health_scans_fix",  # v2-0 (v2-5 builds it)
    "listing_health_snapshots_adopt",  # v2-0 (v2-5 builds it)
    "listing_health_fixes_create",  # v2-5 W2-C
    "listing_health_fixes_rollback",  # DOC 2.13
    "imports_draft",  # v2-2
    "listings_generate_batch",  # v2-2
    "keywords_listing_apply",  # v2-6
    "batches_retry_failed",  # Week 1 item 5
    "listing_health_listings_refresh_snapshot",  # W1 audit P0-3
    "listing_health_catalog_imports_create",  # v2-1 Week 2
    "monitoring_listing_sent_resend",  # V2 week 2 T66
    "monitoring_listing_sent_keep",
}


def test_idempotency_set_is_d9() -> None:
    assert {o.op_id for o in OPS.values() if o.idempotency} == D9_IDEMPOTENT
    assert {o.op_id for o in OPS.values() if o.if_match} == {
        "listings_content_patch",
        "tenants_me_update",
        "products_update",
        "brand_profile_update",
        "profit_fee_tables_update",  # W4-P1: If-Match is the table's etag (v2-6 B10)
    }


# S3's `test_roles_are_d10` is replaced by S10's `tests/unit/test_ops_roles.py`: the roles are
# derived from each op's action through the matrix (CODE-PLAN S10 C2a).


def test_public_and_action_go_together() -> None:
    with pytest.raises(ValueError, match="public or platform-admin op has no action"):
        _op(public=True)
    with pytest.raises(ValueError, match="public or platform-admin op has no action"):
        _op(action=None)
    with pytest.raises(ValueError, match="public or platform-admin op has no action"):
        _op(platform_admin=True)


def test_public_ops() -> None:
    assert {o.op_id for o in OPS.values() if o.public} == {
        "auth_login",
        "auth_refresh",
        "auth_logout",
        "marketplaces_callback",
        # ADR-0019
        "signup_create",
        "signup_status",
        "signup_status_poll",  # ADR-0019 amendment: the status handle is checked in the service
        "signup_status_reply",  # client item 2: the same handle, checked in the database
        # DPP-1: the challenge steps (the challenge is checked in the service)
        "auth_login_mfa",
        "auth_login_mfa_enroll",
        "auth_login_mfa_confirm",
        "auth_password_expired",
        # ADR-0020: Google sign-in (the handle and the binding are checked in the service)
        "auth_google_config",
        "auth_google_start",
        "auth_google_callback",
        "auth_google_complete",
        "auth_google_link",
        "signup_google",
        # SI5: the copied links (the token is checked in the service)
        "invites_lookup",
        "invites_accept",
        "auth_password_reset",
    }


# DPP-1: the public challenge routes answer 401 for a wrong code or burned challenge, and the
# MFA routes 501 under MFA_ENFORCEMENT=off
MFA_PUBLIC = {"auth_login_mfa", "auth_login_mfa_enroll", "auth_login_mfa_confirm"}
MFA_PUBLIC_401 = MFA_PUBLIC | {"auth_password_expired"}
MFA_501 = MFA_PUBLIC_401 | {
    "auth_mfa_totp_enroll",
    "auth_mfa_totp_confirm",
    "auth_mfa_recovery_codes",
    "auth_mfa_step_up",
}
STEP_UP = {
    "members_patch": "any",
    "marketplaces_connect": "any",
    "auth_mfa_recovery_codes": "any",
    "marketplaces_accounts_revoke": "otp",
    "auth_google_unlink": "any",  # ADR-0020
    "invites_create": "any",  # SI5
    "members_password_reset": "otp",  # SI5: a reset link needs a TOTP code
    "tenants_create": "any",  # ADR-0032
}
# ADR-0023: the step-up guards exactly the user's high-risk list; the admin's sign-up decisions
# dropped it (still platform-admin only) and the window is 30 minutes
NO_STEP_UP = {
    "admin_signup_requests_approve",
    "admin_signup_requests_reject",
    "admin_signup_requests_ask",  # client item 2: like reject, it creates nothing
}
# ADR-0031: the step-up for one field only (`owner_self_approval`), checked in the route, so the op
# carries no `step_up` and declares the two codes through `extra_codes`
FIELD_STEP_UP = {"tenants_me_update"}


def test_step_up_window_is_30_minutes() -> None:
    from app.services.sign_in_policy import STEP_UP_MAX_AGE_SECONDS

    assert STEP_UP_MAX_AGE_SECONDS == 1800
    for op_id in NO_STEP_UP:
        op = OPS[op_id]
        assert op.step_up is None and op.platform_admin, op_id
        assert op.error_codes[403] == (E.PERMISSION_DENIED,), op_id


def test_device_ops_need_no_step_up() -> None:
    for op_id in ("auth_devices_list", "auth_devices_remove", "auth_devices_sign_out_all"):
        op = OPS[op_id]
        assert op.step_up is None and op.action == Action.TENANT_READ, op_id
        assert 403 not in op.error_codes, op_id
    assert OPS["auth_devices_remove"].error_codes[404] == (E.NOT_FOUND,)


def test_step_up_marked_on_guarded_ops() -> None:
    assert {o.op_id: o.step_up for o in OPS.values() if o.step_up} == STEP_UP


def test_step_up_ops_declare_403_codes() -> None:
    for op_id in STEP_UP:
        codes = OPS[op_id].error_codes[403]
        assert codes[-2:] == (E.MFA_STEP_UP_REQUIRED, E.MFA_ENROLLMENT_REQUIRED), op_id
    for op_id in FIELD_STEP_UP:
        assert OPS[op_id].step_up is None, op_id
        codes = OPS[op_id].error_codes[403]
        assert codes == (E.PERMISSION_DENIED, E.MFA_STEP_UP_REQUIRED, E.MFA_ENROLLMENT_REQUIRED)
    for op in OPS.values():
        if op.op_id not in STEP_UP and op.op_id not in FIELD_STEP_UP:
            assert E.MFA_ENROLLMENT_REQUIRED not in op.error_codes.get(403, ()), op.op_id


# ADR-0020: the Google JSON steps (401 for a bad handle or the generic failure, 501 when off)
GOOGLE_JSON = {"auth_google_complete", "auth_google_link", "signup_google", "invites_accept"}


def test_google_ops_declare_their_codes() -> None:
    for op_id in GOOGLE_JSON:
        codes = OPS[op_id].error_codes
        assert codes[401] == (E.UNAUTHENTICATED, E.OAUTH_STATE_INVALID), op_id
        assert codes[501] == (E.NOT_IMPLEMENTED,), op_id
        assert codes[422] == (E.VALIDATION_FAILED,), op_id
    for op_id in ("auth_google_start", "auth_google_callback"):
        op = OPS[op_id]
        assert op.public and op.response_model is None and op.method == "GET", op_id
        assert 401 not in op.error_codes and 501 not in op.error_codes, op_id
    assert OPS["auth_google_start"].status == 302
    assert OPS["auth_google_callback"].status == 303
    unlink = OPS["auth_google_unlink"]
    assert unlink.status == 204 and unlink.step_up == "any" and not unlink.public
    assert unlink.error_codes[422] == (E.VALIDATION_FAILED,)


def test_mfa_ops_declare_401_422_501() -> None:
    for op_id in MFA_501:
        codes = OPS[op_id].error_codes
        assert codes[501] == (E.NOT_IMPLEMENTED,), op_id
        if OPS[op_id].has_input:
            assert codes[422][0] == E.VALIDATION_FAILED, op_id
        assert codes[401] == (E.UNAUTHENTICATED,), op_id
    for op_id in ("auth_mfa_totp_enroll", "auth_mfa_totp_confirm"):
        assert OPS[op_id].error_codes[403] == (E.MFA_STEP_UP_REQUIRED,), op_id
    assert 501 not in OPS["auth_security"].error_codes
    assert 501 not in OPS["auth_password_change"].error_codes


def test_public_challenge_ops_vs_bearer_totp_ops() -> None:
    for op_id in MFA_PUBLIC_401:
        assert OPS[op_id].public, op_id
    for op_id in ("auth_mfa_totp_enroll", "auth_mfa_totp_confirm", "auth_mfa_step_up"):
        assert not OPS[op_id].public and OPS[op_id].action == Action.TENANT_READ, op_id


def test_login_response_is_login_result() -> None:
    from app.api.v1.schemas.auth import LoginResult, TokenResponse

    assert OPS["auth_login"].response_model is LoginResult
    assert OPS["auth_login_mfa"].response_model is LoginResult
    assert OPS["auth_password_expired"].response_model is LoginResult
    assert OPS["auth_refresh"].response_model is TokenResponse
    assert OPS["auth_switch_tenant"].response_model is TokenResponse


def test_operation_count() -> None:
    # 102 through SI13; SI14 adds the category suggestion, three column-map ops and the two
    # quality reads; PD1 adds the product delete and its bulk form; V1.1 adds the size run;
    # the ADR-0019 amendment adds the sign-up status poll
    # FB6 (client feedback item 6) adds the Home summary; the client feedback of 11 Nov adds the
    # category list, the draft suggestion and its read, and the SKU check and suggestion
    # FB20 (client feedback item 20) adds the listing issue history
    # V1.1 adds the photo match keep
    # ADR-0032 adds the brand create
    # item 17 adds the listing versions read
    # client item 2 adds the admin's one question and the applicant's one reply
    # item 3 adds the batch SKU check (variants grid, bulk upload)
    # client item 7 adds the move of a saved photo to another view
    # FB18 (client feedback item 18) adds the cross-brand overview
    # item 16 adds the listing field requirements read
    # client item 20 adds the seller's apply of Kuinn's suggested fixes
    # Chrome pass 2 adds the product archive and unarchive
    # G1 adds the grouped Inbox read and the answer for many products; G2 the two sheet photo
    # retries and the link dismiss
    # v2-0 adds the seven Listing Health ops (final shapes; 501 until their owner steps)
    # v2-5 adds the fix list; v2-2 adds the XLSX sheet read, the two bulk drafts and the batch read
    # Week 1 v1.1 item 5 adds the failed-rows page, its CSV and "retry failed only"
    # Week 1 v1.1 item 4 adds the fix history (one fix, one listing)
    # W1 audit P0-3 adds the staff snapshot refresh; v2-6 (Week 2) the keyword read and the apply
    # v2-1 (Week 2) adds the catalog import
    # v2-4 PR-3 adds 4 monitoring ops; v2-5 W2-C the bulk fix
    # W3 SPEND-06 adds the brand's AI spend view; W3C-38 the category request
    # W3CA-29 adds the competitor read and refresh; W4-P1 the 3 profit stubs
    # v2-2 (bulk report from any device) adds the brand's imports
    # V2 week 2 T66 adds the two answers to a difference
    # V2 week 2 T15 adds the similar products of a product: the read and the refresh
    assert len(OPS) == 179


def test_error_codes_per_d2() -> None:
    conflict = {
        "products_create": (E.SKU_CONFLICT,),
        "products_update": (E.STALE_VERSION,),
        "brand_profile_update": (E.STALE_VERSION,),
        "profit_fee_tables_update": (E.STALE_VERSION,),  # W4-P1
        "listings_content_patch": (E.STALE_VERSION,),
        "tenants_me_update": (E.STALE_VERSION,),
        "jobs_cancel": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "imports_rows_retry": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        # v2-2: nothing left to draft, or the import's own job still live
        "imports_draft": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "listings_generate_batch": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        # Week 1 item 5: nothing to retry, or a batch from before per-row state
        "batches_retry_failed": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        # W1 audit P0-3: a listing that is not published, or has no snapshot to read again
        "listing_health_listings_refresh_snapshot": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.INVALID_STATUS_TRANSITION,
        ),
        "marketplaces_callback": (E.OAUTH_STATE_INVALID,),
        "marketplaces_connect_confirm": (E.MARKETPLACE_ACCOUNT_CONFLICT, E.OAUTH_STATE_INVALID),
        "members_patch": (E.LAST_OWNER_REQUIRED,),
        "listings_preview": (E.LISTING_BUSY,),
        "issues_dismiss": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "tasks_answer": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        # SI7: a candidate taken over by another job, or decided already
        "image_candidates_create": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "size_chart_read_create": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "image_candidates_accept": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "image_candidates_reject": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "tasks_close": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),  # SI9
        # V1.1: no question on the photo
        "images_photo_match_keep": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        # G2: no link to retry, or a link that is not failed or skipped
        "products_photo_links_retry": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "imports_photo_links_retry": (E.IDEMPOTENCY_KEY_REUSED, E.INVALID_STATUS_TRANSITION),
        "photo_links_dismiss": (E.INVALID_STATUS_TRANSITION,),
        "imports_column_map_confirm": (  # SI14: still mapping, or confirmed already
            E.IDEMPOTENCY_KEY_REUSED,
            E.INVALID_STATUS_TRANSITION,
        ),
        "products_recategorize": (E.INVALID_STATUS_TRANSITION, E.LISTING_BUSY),  # SI9
        # PD1: a listing sent to a marketplace, one generating, one being sent
        "products_delete": (
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_BUSY,
            E.SUBMISSION_IN_FLIGHT,
        ),
        # Chrome pass 2: archive refuses as delete does
        "products_archive": (
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_BUSY,
            E.SUBMISSION_IN_FLIGHT,
        ),
        # V1.1: a taken SKU, a listing the marketplace has seen, a generating listing
        "products_size_run_create": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.SKU_CONFLICT,
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_BUSY,
        ),
        # S21: the request-level refusals of a single-listing publish op (no job is enqueued)
        "listings_retry_fields": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.DUPLICATE_SUBMISSION_BLOCKED,
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_BUSY,
            E.SUBMISSION_ATTEMPTS_EXHAUSTED,
            E.AUTH_EXPIRED,
        ),
        "listings_refresh_status": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_BUSY,
        ),
        # client item 20: nothing open to apply, a paused or archived listing, or one at work
        "listings_fixes_apply": (E.INVALID_STATUS_TRANSITION, E.LISTING_BUSY),
        # ADR-0019: approving a rejected request, or rejecting an approved one
        "admin_signup_requests_approve": (E.INVALID_STATUS_TRANSITION,),
        "admin_signup_requests_reject": (E.INVALID_STATUS_TRANSITION,),
        # client item 2: a second, different question or reply, or either once decided
        "admin_signup_requests_ask": (E.INVALID_STATUS_TRANSITION,),
        "signup_status_reply": (E.INVALID_STATUS_TRANSITION,),
        # SI5: an accepted invite, an existing account or membership, an offboarded tenant
        "invites_revoke": (E.INVALID_STATUS_TRANSITION,),
        "invites_accept": (E.INVALID_STATUS_TRANSITION,),
        "invites_join": (E.INVALID_STATUS_TRANSITION,),
        "admin_tenants_activate": (E.INVALID_STATUS_TRANSITION,),
        "admin_tenants_extend_trial": (E.INVALID_STATUS_TRANSITION,),
        # v2-5: a fix needs a current scan of a Kuinn listing with no other open fix
        "listing_health_scans_fix": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.LISTING_NOT_IN_KUINN,
            E.LISTING_BUSY,
            E.LISTING_PAUSED,
            E.LISTING_ARCHIVED,
            E.INVALID_STATUS_TRANSITION,
            E.NOT_IMPLEMENTED,  # Week 1: no propose_fix in the installed pipeline
        ),
        # v2-5 W2-C: bulk is off whenever the single fix is (no propose_fix installed)
        "listing_health_fixes_create": (E.IDEMPOTENCY_KEY_REUSED, E.NOT_IMPLEMENTED),
        # DOC 2.13: as a fix, from a sent fix of a Kuinn listing
        "listing_health_fixes_rollback": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.LISTING_BUSY,
            E.LISTING_PAUSED,
            E.LISTING_ARCHIVED,
            E.INVALID_STATUS_TRANSITION,
            E.NOT_IMPLEMENTED,
        ),
        # v2-1 Week 2: an account that must reconnect
        "listing_health_catalog_imports_create": (E.IDEMPOTENCY_KEY_REUSED, E.AUTH_EXPIRED),
        # W3CA-29: no active Amazon account
        "competitors_listing_refresh": (E.IDEMPOTENCY_KEY_REUSED, E.AUTH_EXPIRED),
        "competitors_product_refresh": (E.IDEMPOTENCY_KEY_REUSED, E.AUTH_EXPIRED),  # T15
        # v2-5 W2-B: a newer different read of the SKU, or the SKU on another product
        "listing_health_snapshots_adopt": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.SKU_CONFLICT,
        ),
        # V2 week 2 T66: a difference that moved, and the refusals of an edit
        "monitoring_listing_sent_resend": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.LISTING_BUSY,
            E.LISTING_PAUSED,
            E.LISTING_ARCHIVED,
            E.INVALID_STATUS_TRANSITION,
        ),
        # V2 week 2 T66: a difference that moved, or that cannot be kept
        "monitoring_listing_sent_keep": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.INVALID_STATUS_TRANSITION,
            E.LISTING_ARCHIVED,
        ),
        # v2-6: an older keyword set or a moved listing, and the V1 edit refusals
        "keywords_listing_apply": (
            E.IDEMPOTENCY_KEY_REUSED,
            E.STALE_VERSION,
            E.LISTING_BUSY,
            E.LISTING_PAUSED,
            E.LISTING_ARCHIVED,
            E.INVALID_STATUS_TRANSITION,
        ),
    }
    # SI10: generate and regenerate also answer a daily cap (429) and the platform AI pause (503)
    ai_admission = {
        "listings_generate",
        "listings_regenerate",
        "size_chart_read_create",
        "products_category_suggest",  # SI14
        "catalog_category_suggest",  # client feedback 11 Nov
        "catalog_photo_check_create",  # 3.1.0: one paid photo check
        "listing_health_scans_create",  # v2-0: a paid judge call per scan (v2-3)
        "listing_health_scans_fix",  # v2-0: a paid propose_fix call (v2-5)
        "listing_health_fixes_create",  # v2-5 W2-C: a paid propose_fix call per item
        "listing_health_fixes_rollback",  # DOC 2.13: a paid re-score
        "imports_draft",  # v2-2: a bulk draft sends paid generations
        "listings_generate_batch",  # v2-2
        "batches_retry_failed",  # Week 1 item 5: a retry sends paid generations
        "listing_health_listings_refresh_snapshot",  # W1 audit P0-3: one scan, its judge call
    }
    for op in OPS.values():
        codes = op.error_codes
        c = cases(op)
        if op.op_id in ai_admission:
            assert codes[429] == (E.RATE_LIMITED, E.BUDGET_EXCEEDED), op.op_id
            assert codes[503] == (E.AI_CREDIT_EXHAUSTED, E.AI_PROVIDER_KEY_INVALID), op.op_id
        else:
            assert codes[429] == (E.RATE_LIMITED,)
        public_401 = {"auth_login", "auth_refresh", "signup_status"} | MFA_PUBLIC_401
        if op.op_id in GOOGLE_JSON:
            assert codes[401] == (E.UNAUTHENTICATED, E.OAUTH_STATE_INVALID), op.op_id
        elif "missing_auth" in c or op.op_id in public_401:
            assert codes[401] == (E.UNAUTHENTICATED,), op.op_id
        else:
            assert 401 not in codes, op.op_id
        field_step_up = op.op_id in FIELD_STEP_UP  # ADR-0031: one field's step-up
        step_up = (
            (E.MFA_STEP_UP_REQUIRED, E.MFA_ENROLLMENT_REQUIRED)
            if op.step_up or field_step_up
            else ()
        )
        if op.op_id == "listings_approve":
            assert codes[403] == (E.PERMISSION_DENIED, E.MAKER_CHECKER_VIOLATION)
        elif op.op_id in ("auth_mfa_totp_enroll", "auth_mfa_totp_confirm"):
            assert codes[403] == (E.MFA_STEP_UP_REQUIRED,), op.op_id
        elif "wrong_role" in c:
            assert codes[403] == (E.PERMISSION_DENIED, *step_up), op.op_id
        elif step_up:
            assert codes[403] == step_up, op.op_id
        elif op.op_id in {"auth_login", "auth_google_complete"}:  # SI10: a suspended brand
            assert codes[403] == (E.TENANT_SUSPENDED,), op.op_id
        else:
            assert 403 not in codes, op.op_id
        # ADR-0019: a platform row's unknown id is 404 too, but it is not tenant-owned, so the
        # op has no not_found/wrong_tenant case pair (an admin's tenant never narrows it)
        # ADR-0023: a trusted browser is the user's own, not tenant-owned (404 for another's)
        platform_404 = op.op_id in {
            "admin_signup_requests_approve",
            "admin_signup_requests_reject",
            "admin_signup_requests_ask",
            "auth_devices_remove",
            # SI5: a platform admin's unknown tenant, and the copied links' one generic refusal
            "admin_tenants_activate",
            "admin_tenants_extend_trial",
            "invites_lookup",
            "invites_accept",
            "invites_join",
            "auth_password_reset",
            # ADR-0019 amendment: an unknown, replaced or expired status handle
            "signup_status_poll",
            "signup_status_reply",
        }
        if "not_found" in c or platform_404:
            assert codes[404] == (E.NOT_FOUND,), op.op_id
        else:
            assert 404 not in codes, op.op_id
        if op.op_id in conflict:
            assert codes[409] == conflict[op.op_id], op.op_id
        elif op.idempotency:
            assert codes[409] == (E.IDEMPOTENCY_KEY_REUSED,), op.op_id
        else:
            assert 409 not in codes, op.op_id
        # The body cap is global (BodyLimitMiddleware), so 400 and 413 hold on every op
        # (audit GAP2-CONTRACT-DOCS-CONFORMANCE-5; it used to pin 413 to `has_body` ops only).
        assert codes[413] == (E.PAYLOAD_TOO_LARGE,), op.op_id
        assert codes[400] == (E.VALIDATION_FAILED,), op.op_id
        if "validation" in c or op.op_id == "auth_google_unlink":
            extra_422 = {
                "products_create": (E.UNKNOWN_FACT_KEY,),
                "products_update": (E.FACT_LEVEL_INVALID, E.UNKNOWN_FACT_KEY),  # SI1 D1b
                "products_bulk": (E.IMPORT_FAILED,),  # S13b: the file-level import report
                "tasks_answer": (E.FACT_LEVEL_INVALID, E.UNKNOWN_FACT_KEY),  # SI3 CP-D8
                "size_chart_read_create": (E.FACT_LEVEL_INVALID,),  # SI12: a variant
                "products_category_suggest": (E.FACT_LEVEL_INVALID,),  # SI14: a variant
                "imports_column_map_confirm": (E.IMPORT_FAILED,),  # SI14: required columns
                "listing_health_scans_create": (E.BATCH_TOO_LARGE,),  # v2-3: over 200 targets
                "listing_health_fixes_create": (E.BATCH_TOO_LARGE,),  # v2-5 W2-C: over 200 items
                # v2-5 W2-B: no single mapped category for the read's product type
                "listing_health_snapshots_adopt": (E.CATEGORY_NOT_MAPPED,),
                # V2 week 2 T15: a category with no Amazon type
                "competitors_product_refresh": (E.CATEGORY_NOT_MAPPED,),
                # V1.1: a variant; a colour style or a standalone holding a barcode
                "products_size_run_create": (E.FACT_LEVEL_INVALID, E.VARIATION_INVALID),
                "imports_sheet_read": (E.IMPORT_FAILED,),  # v2-2: the reader's file report
            }
            expected_422 = (E.VALIDATION_FAILED, *extra_422.get(op.op_id, ()))
            assert codes[422] == expected_422, op.op_id
        else:
            assert 422 not in codes, op.op_id


def test_owner_steps_known() -> None:
    allowed = {
        "S10", "S12", "S13", "S14b", "S15", "S16", "S17b", "S18", "S19", "S20", "S21", "S23",
        "ADR-0019", "DPP-1", "ADR-0020", "ADR-0023", "SI1", "SI3", "SI5", "SI7", "SI9", "SI10", "SI11",
        "SI12", "SI14", "PD1", "FB6", "FB18", "ADR-0032", "G1", "G2", "v2-1", "v2-2", "v2-3", "v2-4", "v2-5",
        "v2-6", "v2-7", "v2-8",
        "w1-bulk", "P0-3",
    }  # fmt: skip
    for op in OPS.values():
        assert op.owner_step in allowed, op.op_id


def test_wrong_role_and_403_follow_roles() -> None:
    base = OPS["rules_list"]  # every role holds tenant:read
    assert base.roles == ALL_ROLES
    assert "wrong_role" not in cases(base)
    assert 403 not in declared_responses(base)
    narrowed = dataclasses.replace(base, roles=frozenset({"owner"}))
    assert "wrong_role" in cases(narrowed)
    responses = declared_responses(narrowed)
    assert 403 in responses
    example = responses[403]["content"]["application/json"]["example"]
    assert example["error"]["type"] == E.PERMISSION_DENIED.value
    widened = dataclasses.replace(narrowed, roles=ALL_ROLES)
    assert "wrong_role" not in cases(widened)
    assert 403 not in declared_responses(widened)


def test_declared_responses_examples_use_first_code() -> None:
    for op in OPS.values():
        responses = declared_responses(op)
        assert "default" in responses
        for status, codes in op.error_codes.items():
            example = responses[status]["content"]["application/json"]["example"]
            assert example["error"]["type"] == codes[0].value
            assert example["error"]["status"] == status


def test_listings_preview_row() -> None:
    """S20: a read with its own 409 (LISTING_BUSY) and 501 (no adapter for the marketplace);
    every role reads, so wrong_role does not apply."""
    op = OPS["listings_preview"]
    assert op.method == "GET" and op.response_model is not None
    assert cases(op) == {
        "success",
        "validation",
        "missing_auth",
        "invalid_token",
        "wrong_tenant",
        "not_found",
        "conflict",
    }
    assert dict(op.error_codes) == {
        400: (E.VALIDATION_FAILED,),
        401: (E.UNAUTHENTICATED,),
        404: (E.NOT_FOUND,),
        409: (E.LISTING_BUSY,),
        413: (E.PAYLOAD_TOO_LARGE,),
        422: (E.VALIDATION_FAILED,),
        429: (E.RATE_LIMITED,),
        501: (E.NOT_IMPLEMENTED,),
    }
