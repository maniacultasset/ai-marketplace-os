"""One valid and one invalid request per frozen `/api/v1` operation (S3 T10 surface tests).

`valid_request(op)` passes every request-level check, so a stub answers 501. `invalid_request(op)`
breaks exactly one input, so FastAPI or a dependency answers 422.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from app.api.v1.examples import SUCCESS_EXAMPLES
from app.api.v1.surface import Operation

PREFIX = "/api/v1"
# v2-0 (M1-02): the Listing Health ops that still answer 501 NOT_IMPLEMENTED, whatever the flag,
# until their owner step builds them. Suites that treat a 5xx as a failure skip exactly these;
# each owner step removes its op here when it lands.
# v2-5 W2-B built the snapshot adopt, the last Listing Health one. W4-P1 added the 3 profit stubs
# (v2-6); W4-P3 built the list and the calculate, PROFIT-B5 builds the fee-table update.
V2_STUB_OPS: frozenset[str] = frozenset({"profit_fee_tables_update"})
_V2_PATH_IDS = ("scan_id", "snapshot_id", "fix_id", "fee_table_id")
BEARER = {"Authorization": "Bearer test"}
ID = str(uuid.UUID("0b1c2d3e-0000-4000-8000-00000000abcd"))
VERSION_ID = str(uuid.UUID("0b1c2d3e-0000-4000-8000-00000000abce"))
ETAG = f'"{VERSION_ID}"'
IDEMPOTENCY = {"Idempotency-Key": "test-key-0001"}
# DPP-1: meets the DPP 1.4.1 rules (12+ characters, four classes, no name or email part)
COMPLIANT_PASSWORD = "Brass-Lantern-Path-0123"

_LISTING_JSON = {
    k: v for k, v in SUCCESS_EXAMPLES["listings_get"]["content"].items() if k != "listing_id"
}

_JSON_BODIES: dict[str, dict[str, Any]] = {
    "auth_login": {"email": "owner@fabrica.example", "password": "pw"},
    "auth_refresh": {"refresh_token": "rt"},
    "auth_logout": {"refresh_token": "rt"},
    "auth_switch_tenant": {"target_tenant_id": ID},
    # DPP-1
    "auth_login_mfa": {"challenge_token": "ch", "code": "123456"},
    "auth_login_mfa_enroll": {"challenge_token": "ch"},
    "auth_login_mfa_confirm": {"challenge_token": "ch", "code": "123456"},
    "auth_password_expired": {"challenge_token": "ch", "new_password": COMPLIANT_PASSWORD},
    "auth_mfa_totp_enroll": {"current_password": "pw"},
    "auth_mfa_totp_confirm": {"code": "123456"},
    "auth_mfa_step_up": {"code": "123456"},
    "auth_password_change": {"current_password": "pw", "new_password": COMPLIANT_PASSWORD},
    "members_patch": {"role": "operator"},
    "tenants_me_update": {"tone": "Warm and plain."},
    # SI1
    "products_update": {"title": "Organic Cotton Kurta"},
    "tasks_answer": {"value": "maroon"},
    # SI7
    "image_candidates_create": {"kind": "fix", "source_image_id": ID},
    "tasks_close": {"resolution": "done"},  # SI9
    "imports_column_map_create": {"headers": ["seller_sku", "product_name", "category"]},  # SI14
    "imports_column_map_confirm": {"mappings": [{"position": 1, "key": "seller_sku"}]},  # SI14
    "products_recategorize": {"category": "ethnic_wear_kurta_sets"},  # SI9
    "products_bulk_delete": {"product_ids": [ID]},  # PD1
    "products_size_run_create": {"sizes": ["M"]},  # V1.1
    # client feedback 11 Nov
    "catalog_category_suggest": {"title": "Cotton kurta set with dupatta"},
    "catalog_photo_check_create": {  # 3.1.0
        "form_id": ID,
        "storage_key": f"{ID}/{ID}/images/{ID}",
        "title": "Slim jeans",
        "category": "jeans",
        "colour": "Blue",
    },
    # W3C-38: no product, so the request never needs a seeded product id
    "catalog_category_requests_create": {"words": "Nehru jackets"},
    "skus_suggest": {"brand_name": "Acme"},  # a category needs a current template
    "skus_availability_check": {"skus": ["ACME-KUR-0001"]},  # client feedback item 3
    "brand_profile_update": {"default_manufacturer": None},
    "products_create": {"sku": "FAB-1", "title": "Kurta"},
    "listings_generate": {"product_id": ID, "marketplace": "amazon"},
    "listings_validate": {"listing_id": ID},
    "listings_approve": {
        "items": [{"listing_id": ID, "listing_version_id": VERSION_ID, "decision": "approve"}]
    },
    "listings_publish": {"items": [{"listing_id": ID}]},
    "listings_content_patch": {"content": {"title": "T", "bullets": ["b"], "description": "d"}},
    "listings_regenerate": {"instructions": "Shorter title."},
    "marketplaces_connect": {"marketplace": "amazon"},
    "marketplaces_connect_confirm": {"pending": "p" * 43},
    # V1.1 (feedback 7): the seeded photo is a plain secondary, so this move changes nothing
    "images_update": {"slot": "secondary"},
    "images_upload_url": {
        "product_id": ID,
        "slot": "main",
        "content_type": "image/jpeg",
        "bytes": 1024,
    },
    "rules_dry_run": {"listing": _LISTING_JSON},
    # ADR-0019
    "signup_create": {
        "brand_name": "Kalakar Weaves",
        "owner_name": "Meera Iyer",
        "email": "founder@kalakar.example",
        "password": COMPLIANT_PASSWORD,
    },
    "signup_status": {"email": "founder@kalakar.example", "password": "pw"},
    "signup_status_poll": {"status_handle": "S" * 43},
    "admin_signup_requests_approve": {"trial_days": 14},
    "admin_signup_requests_reject": {"reason": "Could not verify the brand."},
    "admin_signup_requests_ask": {"question": "Which marketplaces do you sell on?"},
    "signup_status_reply": {"status_handle": "S" * 43, "reply": "Amazon India."},
    # ADR-0020
    "auth_google_complete": {"handle": "gh", "binding": "b" * 43},
    "auth_google_link": {"link_handle": "gl", "binding": "b" * 43, "password": "pw"},
    "signup_google": {
        "details_handle": "gd",
        "binding": "b" * 43,
        "brand_name": "Acme Naturals",
        "owner_name": "Asha Rao",
    },
    # SI5
    # an operator: an admin may invite it (reviewer and owner are owner-only, V1 hardening #12)
    "invites_create": {"email": "meera@fabrica.example", "role": "operator"},
    "invites_lookup": {"token": "T" * 43},
    "invites_accept": {"token": "T" * 43, "password": COMPLIANT_PASSWORD},
    "invites_join": {"token": "T" * 43},
    "auth_password_reset": {"token": "R" * 43, "new_password": COMPLIANT_PASSWORD},
    "admin_tenants_activate": {"reason": "Paid by bank transfer."},
    "admin_tenants_extend_trial": {"days": 30, "reason": "Pilot runs longer."},
    # ADR-0032
    "tenants_create": {"name": "Kalakar Home", "website": "https://kalakar.example"},
    # G1
    # v2-0: Listing Health (the fix body is optional, so it is not listed)
    "listing_health_scans_create": {"targets": [{"listing_id": ID}]},
    # v2-1 Week 2: the catalog import
    "listing_health_catalog_imports_create": {"marketplace_account_id": ID},
    # v2-6: keywords (the set and version are not the listing's: a 409/422 past validation)
    "keywords_listing_apply": {
        "keyword_set_id": ID,
        "based_on_version_id": VERSION_ID,
        "terms": ["summer shirt"],
    },
    "monitoring_listing_sent_resend": {
        "listing_version_id": VERSION_ID,
        "difference_ids": ["0" * 32],
    },
    "monitoring_listing_sent_keep": {"difference_ids": ["0" * 32]},  # V2 week 2 T66
    "listing_health_fixes_create": {"items": [{"scan_id": ID}]},  # v2-5 W2-C
    # W4-P1 (v2-6 profit): synthetic values that pass the provisional models, not real fees
    "profit_calculate": {
        "listing_id": ID,
        "price_paise": 49_950,
        "cost_paise": 20_000,
        "gst_bps": 500,
        "shipping_paise": 0,
        "packaging_paise": 0,
        "return_bps": 0,
        "ad_bps": 0,
    },
    "profit_fee_tables_update": {
        "rules": {
            "referral": [{"bps": 1}],
            "closing": [{"paise": 1}],
            "fixed_paise": 0,
            "gst_on_fees_bps": 0,
        }
    },
    # v2-2: bulk draft
    "imports_draft": {"marketplaces": ["amazon"]},
    "listings_generate_batch": {"product_ids": [ID], "marketplaces": ["amazon"]},
    "inbox_groups_answer": {
        "group": "t|missing_fact|facts.gender|503f4d45ede0",
        "task_ids": [ID],
        "value": "women",
    },
}
# Ops whose every body field is optional: `{}` is valid, so break a field instead.
_INVALID_JSON: dict[str, dict[str, Any]] = {
    "auth_mfa_totp_enroll": {"current_password": ""},
    "brand_profile_update": {"default_manufacturer": {"legal_name": ""}},
    "skus_suggest": {"category": "Bad-Slug"},  # client feedback 11 Nov
    "skus_availability_check": {"skus": ["has space"]},  # client feedback item 3
}
_FORM_OPS = {"brand_documents_upload", "products_bulk", "images_upload", "imports_sheet_read"}
_QUERY: dict[str, dict[str, str]] = {
    "marketplaces_callback": {"code": "auth-code", "state": "st_0123456789"},
    "analytics_get": {"from": "2026-09-01", "to": "2026-09-30"},
    "analytics_summary": {"from": "2026-09-01", "to": "2026-09-30"},
    "analytics_quality": {"from": "2026-09-01", "to": "2026-09-30"},  # SI14
    "admin_quality": {"from": "2026-09-01", "to": "2026-09-30"},  # SI14
    # W3 SPEND-06: the default range (the 7 days ending today); fixed dates would soon start 90 or
    # more days back, which the spend view refuses (422)
    "analytics_ai_spend": {},
    # ADR-0020
    "auth_google_start": {"b": "B" * 43},
    "auth_google_callback": {"code": "g-code", "state": "st_0123456789"},
    # SI12
    "catalog_requirements_get": {"category": "tshirts"},
    "skus_availability": {"sku": "ACME-KUR-0001"},  # client feedback 11 Nov
}


@dataclass
class Call:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, str] = field(default_factory=dict)
    json: Any = None
    files: dict[str, Any] | None = None
    data: dict[str, str] | None = None

    def send(self, client: Any, *, auth: bool = True) -> Any:
        headers = {**(BEARER if auth else {}), **self.headers}
        kwargs: dict[str, Any] = {"headers": headers, "params": self.params}
        if self.json is not None:
            kwargs["json"] = self.json
        if self.files is not None:
            kwargs["files"] = self.files
        if self.data is not None:
            kwargs["data"] = self.data
        return client.request(self.method, self.url, **kwargs)


def _path(op: Operation, value: str = ID) -> str:
    path = op.path
    if op.path_id:
        path = path.replace("{" + op.path_id + "}", value)
    # ADR-0019: a platform row's id, not a tenant-owned one (so no `path_id`); ADR-0023: a
    # trusted browser is the user's own, not the tenant's; SI5: a platform admin's target tenant
    # v2-0: the Listing Health ids name no stored row until their owner steps (no `path_id` yet)
    for name in ("request_id", "device_id", "target_tenant_id", *_V2_PATH_IDS):
        path = path.replace("{" + name + "}", value)
    return PREFIX + path.replace("{marketplace}", "amazon")


def valid_request(op: Operation) -> Call:
    call = Call(op.method, _path(op), params=dict(_QUERY.get(op.op_id, {})))
    if op.idempotency:
        call.headers.update(IDEMPOTENCY)
    if op.if_match:
        call.headers["If-Match"] = ETAG
    if op.op_id in _JSON_BODIES:
        call.json = _JSON_BODIES[op.op_id]
    elif op.op_id in _FORM_OPS:
        call.files = {"file": ("upload.bin", b"col1,col2\n1,2\n", "application/octet-stream")}
        if op.op_id == "images_upload":
            call.files = {"file": ("main.jpg", b"\xff\xd8\xff\xe0", "image/jpeg")}
            call.data = {"product_id": ID, "slot": "main"}
    return call


def invalid_request(op: Operation) -> Call:
    """Break one input. Raises when an op has no input (it then declares no 422)."""
    call = valid_request(op)
    if op.path_id or any(
        "{" + name + "}" in op.path
        for name in ("request_id", "device_id", "target_tenant_id", *_V2_PATH_IDS)
    ):
        call.url = _path(op, "not-a-uuid")
    elif op.op_id == "marketplaces_callback":
        call.params = {"code": "auth-code"}
    elif op.op_id == "auth_google_start":
        call.params = {"b": "too-short"}
    elif op.op_id == "auth_google_callback":
        call.params = {"state": "s" * 2049}
    elif op.op_id == "catalog_requirements_get":
        call.params = {"category": "Bad-Slug"}
    elif op.op_id == "skus_availability":
        call.params = {"sku": "has space"}
    elif op.op_id == "inbox_groups_list":
        call.params = {"view": "everything"}  # G1
    elif op.op_id in _QUERY:
        call.params = {**call.params, "from": "not-a-date"}
    elif op.op_id in _INVALID_JSON:
        call.json = _INVALID_JSON[op.op_id]
    elif op.op_id in _JSON_BODIES:
        call.json = {}
    elif op.op_id in _FORM_OPS:
        call.files = None
        call.data = {"unexpected": "x"} if op.op_id != "images_upload" else {"slot": "main"}
    elif "limit" in op.query:
        call.params = {"limit": "0"}
    else:
        raise AssertionError(f"{op.op_id}: no input to break")
    return call
