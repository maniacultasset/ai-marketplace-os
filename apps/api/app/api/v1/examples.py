"""Success examples for every frozen operation (S3 AC12). Fixed ids and timestamps, so the export is
deterministic. They land in openapi.json, the FE reads them, and the local mock serves them
(`app_mock`). Each one validates against its op's response model (`test_examples_validate`)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from app.api.v1.health_stub import stub_scan

T0: Final = "2026-10-05T09:30:00Z"
T1: Final = "2026-10-05T09:31:00Z"
TENANT: Final = "0b1c2d3e-0000-4000-8000-000000000001"
USER: Final = "0b1c2d3e-0000-4000-8000-000000000002"
USER_2: Final = "0b1c2d3e-0000-4000-8000-000000000003"
PRODUCT_1: Final = "0b1c2d3e-0000-4000-8000-000000000101"
PRODUCT_2: Final = "0b1c2d3e-0000-4000-8000-000000000102"
PRODUCT_3: Final = "0b1c2d3e-0000-4000-8000-000000000103"
LISTING: Final = "0b1c2d3e-0000-4000-8000-000000000201"
VERSION: Final = "0b1c2d3e-0000-4000-8000-000000000202"
JOB: Final = "0b1c2d3e-0000-4000-8000-000000000301"
COLUMN_MAP: Final = "0b1c2d3e-0000-4000-8000-000000000451"
_QUALITY: Final[dict[str, Any]] = {
    "from": "2026-11-01",
    "to": "2026-11-09",
    "listings_generated": 12,
    "first_pass_rate": 0.6,
    "blocked_rate": 0.0833,
    "edit_rate": 0.3,
    "cost_per_listing_usd": 0.007,
    "by_marketplace": [
        {
            "marketplace": "amazon",
            "listings_generated": 12,
            "first_pass_rate": 0.6,
            "blocked_rate": 0.0833,
            "edit_rate": 0.3,
            "cost_usd": 0.084,
            "cost_per_listing_usd": 0.007,
        }
    ],
    "edited_fields": [{"path": "content.title", "count": 2}],
    "by_tenant": None,
    "scan_cost": None,
}
# W3 SPEND-11: the cost per listing-health scan on the platform quality read
_SCAN_COST_ROW: Final[dict[str, Any]] = {
    "scans": 0,
    "reused": 0,
    "failed": 0,
    "spend_usd": "0.000000",
    "per_scan_usd": None,
    "per_engine_scan_usd": None,
}
_SCAN_COST: Final[dict[str, Any]] = {
    "rows": [
        {
            "reason": "manual",
            "scans": 40,
            "reused": 8,
            "failed": 1,
            "spend_usd": "0.160000",
            "per_scan_usd": "0.004000",
            "per_engine_scan_usd": "0.005000",
        },
        {**_SCAN_COST_ROW, "reason": "bulk"},
        {**_SCAN_COST_ROW, "reason": "monitor"},
        {**_SCAN_COST_ROW, "reason": "fix_verify"},
    ],
    "gate": {
        "reason": "creation_gate",
        "scans": 12,
        "reused": 0,
        "failed": 0,
        "spend_usd": "0.048000",
        "per_scan_usd": "0.004000",
        "per_engine_scan_usd": "0.004000",
    },
    "total": {
        "reason": None,
        "scans": 40,
        "reused": 8,
        "failed": 1,
        "spend_usd": "0.160000",
        "per_scan_usd": "0.004000",
        "per_engine_scan_usd": "0.005000",
    },
}
# W3 SPEND-06: the brand's own AI spend. brand = drafting only, scans = the scan day against the
# brand's own scan cap, total = brand + scans; every breakdown sums to the days (1.400000). The caps
# are invented: neither equals a settings default
_AI_SPEND: Final[dict[str, Any]] = {
    "from": "2026-10-04",
    "to": "2026-10-05",
    "day": "2026-10-05",
    "resets_at": "2026-10-06T00:00:00Z",
    "brand": {
        "spent_usd": "0.420000",
        "reserved_usd": "0.050000",
        "used_usd": "0.470000",
        "cap_usd": "1.800000",
        "remaining_usd": "1.330000",
        "reached": False,
    },
    "scans": {
        "spent_usd": None,
        "reserved_usd": None,
        "used_usd": "0.030000",
        "cap_usd": "0.400000",
        "remaining_usd": "0.370000",
        "reached": False,
    },
    "total": {"used_usd": "0.500000"},
    "scan_enabled": True,
    "next_generation": "allowed",
    "days": [
        {"day": "2026-10-04", "drafting_spent_usd": "0.910000", "scan_spent_usd": "0.040000"},
        {"day": "2026-10-05", "drafting_spent_usd": "0.420000", "scan_spent_usd": "0.030000"},
    ],
    "by_agent": [
        {
            "agent_name": "content",
            "drafting_spent_usd": "1.330000",
            "scan_spent_usd": "0.000000",
            "calls": 30,
        },
        {
            "agent_name": "health",
            "drafting_spent_usd": "0.000000",
            "scan_spent_usd": "0.070000",
            "calls": 9,
        },
    ],
    "by_feature": [
        {"feature": "creation", "spent_usd": "1.330000", "calls": 30},
        {"feature": "health_scan", "spent_usd": "0.070000", "calls": 9},
    ],
    "by_marketplace": [{"marketplace": "amazon", "spent_usd": "1.400000", "calls": 39}],
    "by_sku": {
        "rows": [
            {"sku": "KUR-001", "spent_usd": "0.900000", "calls": 20},
            {"sku": None, "spent_usd": "0.500000", "calls": 19},
        ],
        "other": None,
    },
}
_COLUMN_MAP: Final[dict[str, Any]] = {
    "id": COLUMN_MAP,
    "status": "ready",
    "mappings": [
        {
            "position": 1,
            "header_shown": "item sku",
            "key": "seller_sku",
            "method": "alias",
            "confidence": 1.0,
            "needs_review": False,
        },
        {
            "position": 2,
            "header_shown": "product_name",
            "key": "product_name",
            "method": "exact",
            "confidence": 1.0,
            "needs_review": False,
        },
        {
            "position": 3,
            "header_shown": "category",
            "key": "category",
            "method": "exact",
            "confidence": 1.0,
            "needs_review": False,
        },
        {
            "position": 4,
            "header_shown": "column 4",
            "key": None,
            "method": "none",
            "confidence": 0.0,
            "needs_review": True,
        },
    ],
    "needs_review_count": 1,
    "created_at": "2026-11-09T09:30:00Z",
}
IMPORT: Final = "0b1c2d3e-0000-4000-8000-000000000401"
IMAGE: Final = "0b1c2d3e-0000-4000-8000-000000000501"
PHOTO_LINK: Final = "0b1c2d3e-0000-4000-8000-000000000511"
PHOTO_LINK_2: Final = "0b1c2d3e-0000-4000-8000-000000000512"
ACCOUNT: Final = "0b1c2d3e-0000-4000-8000-000000000601"
RULE: Final = "0b1c2d3e-0000-4000-8000-000000000701"
BATCH: Final = "0b1c2d3e-0000-4000-8000-000000000801"
REQUEST_ID: Final = "req-example-0001"
ETAG_EXAMPLE: Final = '"5f0c7c1e-8d2b-5a4e-9b6f-3c2d1e0f9a8b"'
DOCUMENT: Final = "0b1c2d3e-0000-4000-8000-000000000901"
CALLBACK_LOCATION: Final = "/marketplaces/connected?pending=pnd_8f3a2c1e9b7d4f60a1c2"
# ADR-0020: Google sign-in's two redirects (no real client id, state or handle)
GOOGLE_AUTHORIZE_EXAMPLE: Final = (
    "https://accounts.google.com/o/oauth2/v2/auth?client_id=example.apps.googleusercontent.com"
    "&redirect_uri=https%3A%2F%2Fkuinn.in%2Fapi%2Fv1%2Fauth%2Fgoogle%2Fcallback"
    "&response_type=code&scope=openid+email+profile&state=st_example&nonce=nn_example"
    "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM&code_challenge_method=S256"
    "&prompt=select_account"
)
GOOGLE_CALLBACK_LOCATION: Final = "https://kuinn.in/auth/google?handle=gh_example_opaque_value"
ISSUE: Final = "0b1c2d3e-0000-4000-8000-000000001001"
TASK: Final = "0b1c2d3e-0000-4000-8000-000000001101"
CANDIDATE: Final = "0b1c2d3e-0000-4000-8000-000000001201"
AUDIT_EVENT: Final = "0b1c2d3e-0000-4000-8000-000000001201"
SUBMISSION: Final = "0b1c2d3e-0000-4000-8000-000000001301"
LISTING_ITEM: Final = "0b1c2d3e-0000-4000-8000-000000001401"
SIGNUP: Final = "0b1c2d3e-0000-4000-8000-000000001501"
APPLICANT: Final = "0b1c2d3e-0000-4000-8000-000000001502"
INVITE: Final = "0b1c2d3e-0000-4000-8000-000000001601"
REPAIR: Final = "0b1c2d3e-0000-4000-8000-000000001701"
ISSUE_2: Final = "0b1c2d3e-0000-4000-8000-000000001002"
T_INVITE_END: Final = "2026-10-12T09:30:00Z"
# V2 (v2-0 M1-02): Listing Health
SCAN: Final = "0b1c2d3e-0000-4000-8000-000000001801"
FIX: Final = "0b1c2d3e-0000-4000-8000-000000001802"
SNAPSHOT: Final = "0b1c2d3e-0000-4000-8000-000000001803"
# 3.0.0 (owner, 10 Dec): a thin scan reads `insufficient_data`; a scan's fresh read is `scan_refresh`
THIN_SCAN: Final = "0b1c2d3e-0000-4000-8000-000000001804"
REFRESHED_SNAPSHOT: Final = "0b1c2d3e-0000-4000-8000-000000001805"
ROLLBACK_FIX: Final = "0b1c2d3e-0000-4000-8000-000000001807"
_SCAN: Final[dict[str, Any]] = stub_scan(SCAN)
_SCAN_SUMMARY: Final[dict[str, Any]] = {
    k: v for k, v in _SCAN.items() if k not in ("report", "error_code")
}
_FIX: Final[dict[str, Any]] = {
    "id": FIX,
    "listing_id": LISTING,
    "state": "proposed",
    "before_version_id": VERSION,
    "after_version_id": None,
    "before_scan_id": SCAN,
    "after_scan_id": None,
    "verify_scan_id": None,
    "before_score": "78.8",
    "after_score": None,
    "verify_score": None,
    "changed_paths": ["content.title"],
    "job_id": JOB,
    "proposed_at": T0,
    "approved_at": None,
    "published_at": None,
    "verified_at": None,
    "rollback_of": None,
    "rolled_back_by": None,
}
_FIX_DETAIL: Final[dict[str, Any]] = {
    **_FIX,
    "state": "validated",
    "after_version_id": "0b1c2d3e-0000-4000-8000-000000001806",
    "changes": [
        {
            "path": "content.title",
            "before": "Women's Cotton Kurta",
            "after": "Women's Straight Fit Cotton Kurta",
        }
    ],
}
_FIX_EVENT: Final[dict[str, Any]] = {
    "fix_id": FIX,
    "listing_id": LISTING,
    "from_state": None,
    "to_state": None,
    "round": None,
    "prior_status": None,
    "prior_status_reason": None,
    "prior_approved_version_id": None,
    "issue_keys": [],
    "target_fields": [],
    "version_id": None,
    "passed": None,
    "checks": [],
    "changed_paths": [],
    "reason_code": None,
    "note": None,
    "cost_usd": "0",
    "actor_user_id": None,
    "job_run_id": JOB,
    "rollback_of": None,
    "created_at": T0,
}
_FIX_HISTORY: Final[dict[str, Any]] = {
    "listing_id": LISTING,
    "fix_id": FIX,
    "events": [
        {
            **_FIX_EVENT,
            "id": "0b1c2d3e-0000-4000-8000-000000001911",
            "seq": 1,
            "kind": "state",
            "to_state": "proposed",
            "actor_user_id": USER,
        },
        {
            **_FIX_EVENT,
            "id": "0b1c2d3e-0000-4000-8000-000000001912",
            "seq": 2,
            "kind": "request",
            "prior_status": "published",
            "prior_approved_version_id": VERSION,
            "issue_keys": ["t03:title_missing_fit"],
            "target_fields": ["content.title"],
            "actor_user_id": USER,
        },
        {
            **_FIX_EVENT,
            "id": "0b1c2d3e-0000-4000-8000-000000001913",
            "seq": 3,
            "kind": "validation",
            "round": 1,
            "passed": False,
            "checks": [
                {"check": "deterministic", "outcome": "passed", "reasons": []},
                {
                    "check": "marketplace",
                    "outcome": "not_validated",
                    "reasons": ["The marketplace did not test this fix."],
                },
                {
                    "check": "rescore",
                    "outcome": "failed",
                    "reasons": [
                        "The fix did not solve this: Include the straight fit in the title."
                    ],
                },
                {"check": "regression", "outcome": "not_run", "reasons": []},
            ],
            "cost_usd": "0.0021",
        },
    ],
    "truncated": False,
}
_PAGE_END: Final = {"next_cursor": None, "has_more": False, "limit": 50}
# v2-4 PR-3: a monitor alert (a content drift a member acknowledged) and a listing's timeline
_ALERT: Final[dict[str, Any]] = {
    "id": "0b1c2d3e-0000-4000-8000-0000000000c1",
    "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c2",
    "marketplace": "amazon",
    "source": "monitor",
    "error_code": "CONTENT_DRIFT",
    "severity": "warning",
    "field_path": "content.title",
    "seller_sku": "KURTA-RED-M",
    "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
    "occurrences": 1,
    "first_seen_at": "2026-12-23T21:00:05Z",
    "last_seen_at": "2026-12-23T21:00:05Z",
    "status": "open",
    "lifecycle": "acknowledged",
    "reraised": False,
    "acknowledged_at": "2026-12-24T04:10:00Z",
    "acknowledged_by": "0b1c2d3e-0000-4000-8000-0000000000c3",
    "resolution": None,
    "resolved_at": None,
    "kind": "changed",
    "changes": None,
    "changes_cut": None,
    "created_at": "2026-12-23T21:00:05Z",
}
# V2 week 2 T50: the answer of one alert also holds what changed, the list never does
_ONE_ALERT: Final[dict[str, Any]] = {
    **_ALERT,
    "changes": [
        {
            "field": "content.title",
            "label": "Title",
            "kind": "text",
            "before": {
                "state": "known",
                "texts": ["Cotton straight kurta for women"],
                "cut": False,
                "read_at": "2026-12-21T18:40:00Z",
            },
            "after": {
                "state": "known",
                "texts": ["Straight kurta"],
                "cut": False,
                "read_at": "2026-12-23T18:42:11Z",
            },
        }
    ],
    "changes_cut": False,
}
# V2 week 2 T48: the three answers of a live listing
_LIVE_LISTINGS: Final[list[dict[str, Any]]] = [
    {
        "listing_id": f"0b1c2d3e-0000-4000-8000-0000000000{n}2",
        "product_id": f"0b1c2d3e-0000-4000-8000-0000000000{n}1",
        "product_title": "Cotton straight kurta",
        "marketplace": "amazon",
        "answer": {"answer": word, "reason": reason, "kind": kind, "last_read_at": read_at},
    }
    for n, word, reason, kind, read_at in (
        ("c", "needs_you", _ALERT["message"], _ALERT["kind"], "2026-12-24T04:00:00Z"),
        ("d", "good", None, None, "2026-12-24T03:30:00Z"),
        ("e", "not_read_since", None, None, "2026-12-20T21:00:00Z"),
    )
]
_DIFFERENCE: Final = "5f2c9f0d3b7e4a61b8c4d2e6f7a90132"
_SENT: Final[dict[str, Any]] = {
    "listing_version_id": "0b1c2d3e-0000-4000-8000-0000000000c1",
    "resend": {"state": "none", "listing_version_id": None},
    "state": "compared",
    "sent_at": "2026-12-20T18:40:00Z",
    "read_at": "2026-12-24T04:00:00Z",
    "alert_after": "2026-12-23T18:40:00Z",
    "unsent_edits": False,
    "items": [
        {
            "seller_sku": "KURTA-RED-M",
            "read_at": "2026-12-24T04:00:00Z",
            "fields": [
                {
                    "field": field,
                    "label": label,
                    "kind": "text",
                    "result": result,
                    "sent": {
                        "state": "known",
                        "texts": [sent],
                        "cut": False,
                        "read_at": "2026-12-20T18:40:00Z",
                    },
                    "amazon": {
                        "state": "known" if amazon else "none",
                        "texts": amazon,
                        "cut": False,
                        "read_at": "2026-12-24T04:00:00Z",
                    },
                    "difference_id": None if result == "same" else _DIFFERENCE,
                    "can_resend": result != "same",
                    "can_keep": result != "same",
                    "kept_at": None,
                }
                for field, label, result, sent, amazon in (
                    (
                        "content.title",
                        "Title",
                        "same",
                        "Cotton straight kurta for women",
                        ["Cotton straight kurta for women"],
                    ),
                    ("attributes.fabric_type", "Fabric", "missing_on_amazon", "100% Cotton", []),
                )
            ],
            "cut": False,
        }
    ],
}
_TIMELINE: Final[dict[str, Any]] = {
    "data": [
        {
            "kind": "content_drift",
            "severity": "high",
            "occurred_at": "2026-12-23T18:42:11Z",
            "marketplace_account_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
            "seller_sku": "KURTA-RED-M",
            "snapshot_id": "0b1c2d3e-0000-4000-8000-0000000000c5",
            "scan_id": None,
            "detail": {"paths": ["title"]},
        },
        {
            "kind": "price_change",
            "severity": "low",
            "occurred_at": "2026-12-22T18:40:02Z",
            "marketplace_account_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
            "seller_sku": "KURTA-RED-M",
            "snapshot_id": "0b1c2d3e-0000-4000-8000-0000000000c6",
            "scan_id": None,
            "detail": {"from": "899.00", "to": "799.00"},
        },
    ],
    "page": {"next_cursor": None, "has_more": False, "limit": 50},
}

_MEMBERSHIPS: Final = [{"tenant_id": TENANT, "tenant_name": "Fabrica", "role": "owner"}]
_TOKENS: Final = {
    "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
    "refresh_token": "rt_example_opaque_value",
    "token_type": "bearer",
    "expires_in": 1800,
    "memberships": _MEMBERSHIPS,
}

_SIGNED_IN: Final = {
    "status": "signed_in",
    **_TOKENS,
    "challenge_token": None,
    "challenge_expires_in": None,
    "mfa_grace_until": None,
}
_RECOVERY_CODES: Final = [f"{a}{a}{a}{a}-efgh-ijkl-mnop-qrst-uvwx-yz" for a in "abcdefghjk"]

_MEMBER: Final = {
    "user_id": USER,
    "email": "owner@fabrica.example",
    "display_name": "Asha",
    "role": "owner",
    "is_active": True,
}


def _product(pid: str, sku: str, title: str) -> dict[str, Any]:
    return {
        "id": pid,
        "sku": sku,
        "title": title,
        "status": "draft",
        "category": "ethnic_wear_kurta_sets",
        "attributes": {"color": "indigo", "material": "organic cotton", "size": "M"},
        "images": [f"t/{TENANT}/img/{pid}/main.jpg"],
        "parent_product_id": None,
        "created_at": T0,
        "updated_at": T0,
    }


_BRAND_PROFILE: Final = {
    "default_manufacturer": {
        "id": PRODUCT_1,
        "legal_name": "Fabindia Apparel Pvt Ltd",
        "address_line1": "12 MG Road",
        "address_line2": None,
        "city": "Bengaluru",
        "state_code": "KA",
        "postal_code": "560001",
        "country_code": "IN",
        "gstin": "29ABCDE1234F1Z5",
        "inherited": False,
    },
    "default_marketer": None,
    "default_packer": None,
    "default_importer": None,
    "website_url": "https://fabindia.example",
    "brand_description": "Hand-block printed cotton wear from Jaipur.",
    "brand_voice": {
        "audience": "Women 25 to 40 who buy for daily office wear",
        "price_segment": "mid",
        "positioning": "Everyday handloom, made to last",
        "differentiators": ["Hand-block printed", "Pre-washed cotton"],
        "words_to_use": ["breathable", "easy care"],
        "words_to_avoid": ["cheap", "best ever"],
        "claim_limits": ["No organic claims"],
        "example_copy": "Soft cotton that keeps its shape wash after wash.",
    },
    "updated_at": T0,
}


# SI5 (ADR-0029): an invite, and a tenant in the platform admin's list.
_INVITE: Final = {
    "id": INVITE,
    "email": "meera@fabrica.example",
    "role": "reviewer",
    "status": "pending",
    "invited_by_user_id": USER,
    "expires_at": T_INVITE_END,
    "created_at": T0,
    "accepted_at": None,
    "revoked_at": None,
}
_TENANT_ADMIN: Final = {
    "id": TENANT,
    "name": "Fabrica",
    "slug": "fabrica",
    "status": "suspended",
    "trial_ends_at": "2026-10-04T09:30:00Z",
    "created_at": "2026-09-20T09:30:00Z",
}


def _page(data: list[Any], limit: int = 50) -> dict[str, Any]:
    return {"data": data, "page": {"next_cursor": None, "has_more": False, "limit": limit}}


# W4-P1: a brand's fee tables. The rules below only show the shape (1 bps, 1 paise): they are not
# a real fee or rate, and Kuinn seeds none.
_FEE_TABLE_NOT_SET: Final = {
    "id": "0b1c2d3e-0000-4000-8000-000000000a01",
    "marketplace": "amazon",
    "category": "ethnic_wear_kurta_sets",
    "source": "not_set",
    "version": 0,
    "etag": "0b1c2d3e-0000-4000-8000-000000000a02",
    "rules": None,
}
_FEE_TABLE_SET: Final = {
    **_FEE_TABLE_NOT_SET,
    "source": "seller",
    "version": 1,
    "etag": "0b1c2d3e-0000-4000-8000-000000000a03",
    "rules": {
        "referral": [{"up_to_paise": 100, "bps": 1}, {"up_to_paise": None, "bps": 1}],
        "closing": [{"up_to_paise": None, "paise": 1}],
        "fixed_paise": 1,
        "gst_on_fees_bps": 1,
    },
}
# V2 week 2 T14: where the example facts of a similar product come from
_FROM_CATALOG: Final = {"source": "amazon_catalog", "at": "2026-12-18T09:30:00Z"}
_FROM_PRICE_READ: Final = {"source": "amazon_price", "at": "2026-12-18T09:30:00Z"}
_FROM_OWN_OFFER: Final = {"source": "amazon_listing", "at": "2026-12-18T04:00:00Z"}
_JOB_ACCEPTED: Final = {
    "job_id": JOB,
    "listing_id": None,
    "status": "queued",
    "estimated_duration_seconds": 30,
    "poll_url": f"/api/v1/jobs/{JOB}",
    "waiting_for_slot": False,
}
_JOB_ENVELOPE: Final = {
    "schema_version": "2.0.0",
    "job_id": JOB,
    "kind": "listing_generate",
    "status": "running",
    "stage": "content_agent",
    "progress_pct": 40,
    "attempt": 1,
    "max_attempts": 3,
    "listing_id": LISTING,
    "result_url": None,
    "error": None,
    "request_id": REQUEST_ID,
    "queued_at": T0,
    "started_at": T1,
    "finished_at": None,
    "waiting_for_slot": False,
}
_ACCOUNT: Final = {
    "id": ACCOUNT,
    "marketplace": "amazon",
    "seller_id": "A1EXAMPLESELLER",
    "region": "India",
    "marketplace_id": "A21TJRUUN4KGV",
    "status": "active",
    "needs_reconnect_since": None,
    "expires_at": None,
    "created_at": T0,
}

_LISTING: Final = {
    "id": LISTING,
    "product_id": PRODUCT_1,
    "marketplace": "amazon",
    "status": "needs_review",
    "status_reason": None,
    "marketplace_state": "not_submitted",
    "category": "ethnic_wear_kurta_sets",
    "current_version_id": VERSION,
    "approved_version_id": None,
    "live_url": None,
    "status_changed_at": T1,
    "created_at": T0,
    "updated_at": T1,
}
_AUDIT_EVENT: Final = {
    "id": AUDIT_EVENT,
    "action": "listing.approved",
    "actor_type": "user",
    "actor_user_id": USER_2,
    "entity_type": "listing",
    "entity_id": LISTING,
    "before": {"status": "needs_review"},
    "after": {"status": "approved"},
    "reason": None,
    "request_id": REQUEST_ID,
    "job_id": None,
    "occurred_at": T1,
    "actor_name": "Priya Sharma",
}
# item 17: version 1, written by Kuinn for USER, approved by USER_2
_LISTING_VERSION: Final = {
    "id": VERSION,
    "version": 1,
    "origin": "generation",
    "written_by": "kuinn",
    "created_at": T0,
    "generated_by": {"user_id": USER, "name": "Ravi Kumar"},
    "edited_by": None,
    "approved_by": {"user_id": USER_2, "name": "Priya Sharma"},
    "approved_at": T1,
    "self_approved": False,
}
_SUBMISSION: Final = {
    "id": SUBMISSION,
    "listing_version_id": VERSION,
    "attempt": 1,
    "operation": "create",
    "field_paths": None,
    "outcome": "accepted",
    "error_code": None,
    "retry_justification": None,
    "requested_by_user_id": USER,
    "items": [
        {
            "listing_item_id": LISTING_ITEM,
            "seller_sku": "KURTA-001",
            "marketplace_state": "processing",
            "fields": [
                {"field": "content.description", "status": "succeeded", "error": None},
                {"field": "content.title", "status": "succeeded", "error": None},
            ],
        }
    ],
    "error": None,
    "sent_at": T0,
    "responded_at": T1,
    "resolved_at": None,
    "created_at": T0,
}
_ISSUE: Final = {
    "id": ISSUE,
    "listing_id": LISTING,
    "marketplace": "amazon",
    "listing_item_id": None,
    "listing_version_id": VERSION,
    "source": "rules_engine",
    "field_path": "content.title",
    "error_code": "VALUE_NOT_ALLOWED",
    "error_class": "content_error",
    "retry_class": "user_action",
    "severity": "warning",
    "auto_fixable": False,
    "fix_action": None,
    "marketplace_code": None,
    "raw_message": None,
    "message": "The title uses a word the brand avoids.",
    "plain_message": None,
    "suggestion": "Remove the word.",
    "value_submitted": None,
    "occurrences": 1,
    "first_seen_at": T0,
    "last_seen_at": T0,
    "status": "open",
    "resolution": None,
    "action_taken": None,
    "resolved_at": None,
    "resolved_by_user_id": None,
    "human_task_id": None,
    "recurrence_of_id": None,
    "kind": "wrong_value",
    "created_at": T0,
    "updated_at": T0,
}
_TASK: Final[dict[str, Any]] = {
    "id": TASK,
    "kind": "reconnect_account",
    "product_id": None,
    "colourway_id": None,
    "target_path": "account.oauth",
    "marketplace_account_id": ACCOUNT,
    "image_id": None,
    "question": "Reconnect the Amazon account.",
    "reason": "The marketplace refused the stored token.",
    "expected_answer": {"kind": "reconnect"},
    "suggestions": [],
    "status": "open",
    "answered_by_user_id": None,
    "answered_at": None,
    "resume_from": "publish",
    "applied_at": None,
    "resume_batch_id": None,
    "cancelled_reason": None,
    "created_at": T0,
    "updated_at": T0,
}
# SI3: a photo colour question, answered and applied.
_FACT_TASK: Final[dict[str, Any]] = {
    **_TASK,
    "kind": "missing_fact",
    "product_id": PRODUCT_1,
    "target_path": "facts.attributes.color",
    "marketplace_account_id": None,
    "image_id": IMAGE,
    "question": "What is the colour of this product?",
    "reason": "The photos suggest maroon, but not clearly enough to use it.",
    "expected_answer": {"kind": "enum", "allowed_values": ["maroon", "red"]},
    "suggestions": [
        {"value": "maroon", "label": "maroon", "source": "ai", "evidence_ref": f"image:{IMAGE}"}
    ],
    "status": "applied",
    "answered_by_user_id": USER,
    "answered_at": T1,
    "resume_from": "generate",
    "applied_at": T1,
    "updated_at": T1,
}
_PHOTO_FACT: Final = {
    "key": "neckline",
    "value": "v-neck",
    "confidence": 0.95,
    "image_id": IMAGE,
    "confirmed": False,
    "confirmed_at": None,
}
_CONTENT: Final = {
    "schema_version": "2.0.0",
    "listing_id": LISTING,
    "product_id": PRODUCT_1,
    "marketplace": "amazon",
    "category": "ethnic_wear_kurta_sets",
    "status": "needs_review",
    "version": 1,
    "locale": "en-IN",
    "content": {
        "title": "Fabrica Organic Cotton Kurta Set for Women | Indigo",
        "bullets": ["100% organic cotton, GOTS certified", "Machine washable at 30 degrees C"],
        "description": "A relaxed organic cotton kurta set in indigo.",
    },
    "keywords": {"search_terms": ["organic cotton kurta"], "hidden_terms": ["indigo kurta"]},
    "attributes": {"color": "indigo", "material": "organic cotton", "size": "M"},
    "images": [{"image_id": IMAGE, "slot": "main", "position": 0}],
    "confidence_score": 0.91,
    "generated_by_agent_run_id": None,
    "created_at": T0,
}


def _report(passed: bool) -> dict[str, Any]:
    errors = (
        []
        if passed
        else [
            {
                "field": "content.title",
                "error_code": "FIELD_TOO_LONG",
                "severity": "error",
                "message": "Title is 221 chars; Amazon limit is 200",
                "suggestion": "Shorten to <= 200 chars",
                "source": "rules_engine",
                "retryable": True,
                "marketplace": "amazon",
                "retry_class": "ai_correct",
                "error_class": "content_error",
            }
        ]
    )
    return {
        "schema_version": "2.0.0",
        "status": "passed" if passed else "failed",
        "error_code": None if passed else "VALIDATION_FAILED",
        "retryable": not passed,
        "attempts_used": 1,
        "max_attempts": 3,
        "errors": errors,
        "request_id": REQUEST_ID,
        "listing_id": LISTING,
    }


def _validation_result(passed: bool) -> dict[str, Any]:
    return {
        "schema_version": "2.0.0",
        "validation_run_id": None,
        "tenant_id": TENANT,
        "listing_id": LISTING,
        "listing_version_id": VERSION,
        "marketplace": "amazon",
        "source": "rules_engine",
        "passed": passed,
        "attempt": 1,
        "rules_version": 3,
        "duration_ms": 12,
        "report": _report(passed),
        "created_at": T1,
    }


_VALIDATION_FAILED_SUMMARY: Final = {
    "schema_version": "2.0.0",
    "listing_id": LISTING,
    "listing_version_id": VERSION,
    "passed": False,
    "stages": [_validation_result(False)],
    "blocking_count": 1,
    "warning_count": 0,
    "request_id": REQUEST_ID,
}
_BATCH_ITEMS: Final = [
    {
        "listing_id": LISTING,
        "http_status": 200,
        "listing_status": "approved",
        "job_id": None,
        "error": None,
    }
]
_SUMMARY_COUNTS: Final = {
    "listings_generated": 120,
    "approvals": 82,
    "rejections": 18,
    "validation_first_pass_passed": 108,
    "validation_first_pass_total": 120,
    "publish_succeeded": 77,
    "publish_failed": 3,
}
_SUMMARY: Final = {
    "from": "2026-09-01",
    "to": "2026-09-30",
    "listings_generated": 120,
    "approval_rate": 0.82,
    "validation_pass_rate": 0.9,
    "publish_success_rate": 0.9625,
    "counts": _SUMMARY_COUNTS,
    "by_marketplace": [
        {
            "marketplace": "amazon",
            "listings_generated": 120,
            "approval_rate": 0.82,
            "validation_pass_rate": 0.9,
            "publish_success_rate": 0.9625,
            "counts": _SUMMARY_COUNTS,
        }
    ],
}

_SIGNUP_REQUEST: Final = {
    "id": SIGNUP,
    "user_id": APPLICANT,
    "email": "founder@kalakar.example",
    "brand_name": "Kalakar Weaves",
    "owner_name": "Meera Iyer",
    "phone": "+91 98765 43210",
    "website": "https://kalakar.example",
    "status": "pending",
    "reason": None,
    "tenant_id": None,
    "created_at": T0,
    "decided_at": None,
    "verified_via": None,
    "question": None,
    "asked_at": None,
    "reply": None,
    "replied_at": None,
}
# client item 2: the admin's one question and the applicant's one reply
_SIGNUP_QUESTION: Final = "Which marketplaces do you sell on today, and under which store name?"
_SIGNUP_REPLY: Final = "Amazon India as Kalakar Weaves, and our own website."
_MFA_REQUIRED: Final = {
    "status": "mfa_required",
    "access_token": None,
    "refresh_token": None,
    "token_type": None,
    "expires_in": None,
    "memberships": None,
    "challenge_token": "ch_example_opaque_value",
    "challenge_expires_in": 300,
    "mfa_grace_until": None,
}
# ADR-0019 amendment (11 Nov 2026): an example status handle (43 base64url characters)
SIGNUP_STATUS_HANDLE: Final = "sh_ExampleOnly_0123456789abcdefghijklmnopqr"
_GOOGLE_SIGNUP_STATUS: Final = {
    "request_id": SIGNUP,
    "brand_name": "Acme Naturals",
    "status": "pending",
    "reason": None,
    "tenant_id": None,
    "created_at": T0,
    "decided_at": None,
    "status_handle": SIGNUP_STATUS_HANDLE,
}

# SI10: the platform admin's AI credit card
# feedback item 10: the tshirts templates' requirement levels (`GET /catalog/requirements`)
_TSHIRT_LEVELS_FLIPKART: Final = {
    "color": "required",
    "country_of_origin": "optional",
    "fabric_type": "required",
    "fiber_composition": "optional",
    "fit": "recommended",
    "manufacturer": "optional",
    "neckline": "recommended",
    "number_of_pieces": "optional",
    "pattern": "recommended",
    "size": "optional",
    "sleeve_length": "recommended",
}
_TSHIRT_LEVELS_AMAZON: Final = {**_TSHIRT_LEVELS_FLIPKART, "product_weight": "optional"}

_AI_CREDIT: Final[dict[str, Any]] = {
    "state": "paused",
    "paused_reason": "credit_exhausted",
    "paused_at": T1,
    "limit_usd": "10.000000",
    "usage_usd": "9.600000",
    "remaining_usd": "0.400000",
    "floor_usd": "0.500000",
    "checked_at": T1,
    "today_spend_usd": "0.420000",
    "daily_cap_usd": "3.000000",
}


# SI7: a ready white-background candidate of the main image (the signed previews are examples)
_CANDIDATE: Final = {
    "id": CANDIDATE,
    "kind": "white_background",
    "source_image_id": IMAGE,
    "colourway_id": None,
    "status": "ready",
    "failure_reason": None,
    "width": 1200,
    "height": 1200,
    "fidelity": {
        "mask_iou": 0.97,
        "colour_distance": 0.02,
        "agreement": 0.99,
        "hole_share": 0.0,
    },
    "model": "google/gemini-2.5-flash-image",
    "prompt_version": "image_edit/white_bg/v1",
    "cost_usd": "0.039000",
    "preview_url": "https://storage.example/candidate.jpg?X-Goog-Signature=example",
    "source_preview_url": "https://storage.example/clean.jpg?X-Goog-Signature=example",
    "accepted_image_id": None,
    "created_at": T0,
}

# G1: 34 products drafted at once asked for the manufacturer 34 times, and 12 for the gender.
_MANUFACTURER_TASK: Final[dict[str, Any]] = {
    **_FACT_TASK,
    "product_id": PRODUCT_1,
    "target_path": "facts.manufacturer",
    "image_id": None,
    "question": "Add the manufacturer. Set it once for the brand in Settings > Compliance, "
    "or on this product.",
    "reason": "Amazon needs the manufacturer's name and address for this product.",
    "expected_answer": {"kind": "text", "max_length": 256},
    "suggestions": [],
    "status": "open",
    "answered_by_user_id": None,
    "answered_at": None,
    "applied_at": None,
    "updated_at": T0,
    "blocking": True,
}
_GENDER_SPEC: Final = {"kind": "enum", "allowed_values": ["women", "men", "unisex"]}
_GENDER_TASK: Final[dict[str, Any]] = {
    **_MANUFACTURER_TASK,
    "id": "0b1c2d3e-0000-4000-8000-000000001102",
    "product_id": PRODUCT_2,
    "target_path": "facts.gender",
    "question": "Add the gender on the product.",
    "reason": "Amazon needs the gender for this category.",
    "expected_answer": _GENDER_SPEC,
}
_INBOX_GROUPS: Final[dict[str, Any]] = {
    "enabled": True,
    "as_of": T1,
    "view": "all",
    "total_items": 46,
    "groups": [
        {
            "key": "t|missing_fact|facts.manufacturer|cae91fb30742",
            "item_kind": "task",
            "scope": "brand",
            "count": 34,
            "products": 34,
            "listings": 68,
            "blocking": True,
            "at": T0,
            "field": "manufacturer",
            "task_kind": "missing_fact",
            "error_code": None,
            "marketplace": None,
            "answer": {"kind": "text", "max_length": 256},
            "categories": ["kurta_sets"],
            "brand_value_set": False,
            "sample_task": _MANUFACTURER_TASK,
            "sample_issue": None,
            "members": [
                {
                    "task_id": TASK,
                    "issue_id": None,
                    "product_id": PRODUCT_1,
                    "sku": "KTEST-001",
                    "title": "Hand Block Print Kurta Set",
                    "listing_ids": [LISTING],
                    "has_value": False,
                    "at": T0,
                }
            ],
            "members_more": False,
        },
        {
            "key": "t|missing_fact|facts.gender|503f4d45ede0",
            "item_kind": "task",
            "scope": "product_fact",
            "count": 12,
            "products": 12,
            "listings": 24,
            "blocking": True,
            "at": T0,
            "field": "gender",
            "task_kind": "missing_fact",
            "error_code": None,
            "marketplace": None,
            "answer": _GENDER_SPEC,
            "categories": ["kurta_sets"],
            "brand_value_set": False,
            "sample_task": _GENDER_TASK,
            "sample_issue": None,
            "members": [
                {
                    "task_id": "0b1c2d3e-0000-4000-8000-000000001102",
                    "issue_id": None,
                    "product_id": PRODUCT_2,
                    "sku": "KTEST-002",
                    "title": "Cotton Straight Kurta",
                    "listing_ids": [LISTING],
                    "has_value": False,
                    "at": T0,
                },
                {
                    "task_id": "0b1c2d3e-0000-4000-8000-000000001103",
                    "issue_id": None,
                    "product_id": PRODUCT_3,
                    "sku": "KTEST-003",
                    "title": "Printed A-Line Kurta",
                    "listing_ids": [],
                    "has_value": True,
                    "at": T0,
                },
            ],
            "members_more": False,
        },
    ],
    "more": False,
}
_INBOX_ANSWER: Final[dict[str, Any]] = {
    "applied": [{"task_id": "0b1c2d3e-0000-4000-8000-000000001102", "product_id": PRODUCT_2}],
    "skipped": [
        {
            "task_id": "0b1c2d3e-0000-4000-8000-000000001103",
            "product_id": PRODUCT_3,
            "reason": "has_value",
        }
    ],
    "listings": [
        {
            "listing_id": LISTING,
            "product_id": PRODUCT_2,
            "marketplace": "amazon",
            "status": "blocked",
            "redraft": True,
            "redraft_blocked": None,
            "open_questions": None,
            "sections": ["bullets", "description", "keywords", "attributes"],
        },
        {
            "listing_id": "0b1c2d3e-0000-4000-8000-000000001201",
            "product_id": PRODUCT_2,
            "marketplace": "flipkart",
            "status": "needs_review",
            "redraft": False,
            "redraft_blocked": "other_questions_open",
            "open_questions": 2,
            "sections": ["bullets", "description", "keywords", "attributes"],
        },
    ],
}
_BRAND_PROFILE_UPDATED: Final[dict[str, Any]] = {
    **_BRAND_PROFILE,
    "affected_listings": [
        {
            "listing_id": LISTING,
            "product_id": PRODUCT_2,
            "marketplace": "amazon",
            "status": "blocked",
            "redraft": True,
            "redraft_blocked": None,
            "open_questions": None,
            "sections": ["attributes"],
        },
        {
            "listing_id": "0b1c2d3e-0000-4000-8000-000000001202",
            "product_id": PRODUCT_3,
            "marketplace": "amazon",
            "status": "created",
            "redraft": False,
            "redraft_blocked": "not_written",
            "open_questions": None,
            "sections": ["attributes"],
        },
    ],
}

# v2-2: a bulk draft's 202 (the batch, its driver job and the two poll URLs)
_DRAFT_ACCEPTED: Final = {
    "batch_id": "0b1c2d3e-0000-4000-8000-0000000000b1",
    "job_id": "0b1c2d3e-0000-4000-8000-0000000000b2",
    "item_count": 200,
    "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-0000000000b2",
    "batch_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1",
}

_BATCH_URL: Final = _DRAFT_ACCEPTED["batch_url"]
_RETRY_JOB: Final = "0b1c2d3e-0000-4000-8000-0000000000b4"


# v2-6 (Week 2): one stored keyword set, Kuinn-inferred terms with their source and no volumes
def _kw_term(term: str, source: str, relevance: str, **extra: Any) -> dict[str, Any]:
    return {
        "term": term,
        "source": source,
        "volume": None,
        "trend": None,
        "provider": None,
        "fetched_at": None,
        "relevance": relevance,
        "placements": [],
        "covered": False,
        **extra,
    }


_KEYWORD_SET: Final = {
    "id": "0b1c2d3e-0000-4000-8000-0000000000c2",
    "scan_id": "0b1c2d3e-0000-4000-8000-0000000000c3",
    "engine_version": "health-1.0",
    "created_at": "2026-12-09T09:00:00Z",
    "clusters": [
        {
            "kind": "primary",
            "terms": [
                _kw_term("linen shirt", "facts", "high", placements=["title"], covered=True),
                _kw_term("summer shirt", "keyword_writer", "medium"),
            ],
        },
        {
            "kind": "wrong_intent",
            "terms": [_kw_term("linen fabric roll", "category_seed", "wrong")],
        },
    ],
    "coverage": [{"kind": "primary", "covered_in": ["title"]}],
    "stale": False,
}


SUCCESS_EXAMPLES: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "auth_login": {
            "status": "mfa_required",
            "access_token": None,
            "refresh_token": None,
            "token_type": None,
            "expires_in": None,
            "memberships": None,
            "challenge_token": "ch_example_opaque_value",
            "challenge_expires_in": 300,
            "mfa_grace_until": None,
            "device_trust_days": 30,
        },
        "auth_login_mfa": {
            **_SIGNED_IN,
            "device_token": "example_device_token_43_base64url_chars_000",
            "device_expires_at": "2026-11-04T09:30:00Z",
        },
        "auth_login_mfa_enroll": {
            "otpauth_uri": "otpauth://totp/Kuinn:owner%40fabrica.example?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Kuinn&algorithm=SHA1&digits=6&period=30",
            "secret_b32": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        },
        "auth_login_mfa_confirm": {"recovery_codes": _RECOVERY_CODES, "result": _SIGNED_IN},
        "auth_password_expired": _SIGNED_IN,
        "auth_mfa_totp_enroll": {
            "otpauth_uri": "otpauth://totp/Kuinn:owner%40fabrica.example?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Kuinn&algorithm=SHA1&digits=6&period=30",
            "secret_b32": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        },
        "auth_mfa_totp_confirm": {"recovery_codes": _RECOVERY_CODES},
        "auth_security": {
            "mfa_enrolled": True,
            "recovery_codes_left": 8,
            "enforcement": "all",
            "mfa_grace_until": None,
            "password_changed_at": T0,
            "password_expires_at": "2027-10-05T09:30:00Z",
            "has_password": True,
            "google_linked": False,
        },
        "auth_mfa_recovery_codes": {"recovery_codes": _RECOVERY_CODES},
        "auth_mfa_step_up": {
            "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
            "token_type": "bearer",
            "expires_in": 1800,
        },
        "auth_password_change": None,
        "auth_password_reset": None,
        "auth_google_config": {"enabled": True},
        "auth_google_start": None,
        "auth_google_callback": None,
        "auth_google_complete": {
            "outcome": "needs_details",
            "email": "asha@acmenaturals.example",
            "login": None,
            "signup": None,
            "details": {
                "email": "asha@acmenaturals.example",
                "email_verified": True,
                "owner_name": "Asha Rao",
                "given_name": "Asha",
                "family_name": "Rao",
                "suggested_brand_name": "Acmenaturals",
                "details_handle": "gd_example_opaque_value",
                "details_expires_in": 900,
            },
            "link": None,
        },
        "auth_google_link": _MFA_REQUIRED,
        "auth_google_unlink": None,
        "auth_refresh": _TOKENS,
        "auth_logout": None,
        "auth_me": {
            "user_id": USER,
            "email": "owner@fabrica.example",
            "display_name": "Asha",
            "tenant_id": TENANT,
            "role": "owner",
            "memberships": _MEMBERSHIPS,
            "is_platform_admin": False,
        },
        "auth_switch_tenant": _TOKENS,
        "auth_devices_list": {
            "devices": [
                {
                    "id": "7b0c5f8e-2d1a-4c3b-9e8f-0a1b2c3d4e5f",
                    "label": "Chrome on macOS",
                    "created_at": T0,
                    "last_used_at": "2026-10-12T08:15:00Z",
                    "expires_at": "2026-11-04T09:30:00Z",
                    "current": True,
                }
            ]
        },
        "auth_devices_remove": None,
        "auth_devices_sign_out_all": None,
        "members_list": _page(
            [
                _MEMBER,
                {
                    **_MEMBER,
                    "user_id": USER_2,
                    "email": "ravi@fabrica.example",
                    "display_name": "Ravi",
                    "role": "reviewer",
                },
            ]
        ),
        "members_patch": {
            **_MEMBER,
            "user_id": USER_2,
            "email": "ravi@fabrica.example",
            "display_name": "Ravi",
            "role": "operator",
        },
        "members_password_reset": {
            "reset_url": "https://kuinn.in/reset-password#token=" + "R" * 43,
            "expires_at": "2026-10-06T09:30:00Z",
        },
        "invites_create": {
            "invite": _INVITE,
            "invite_url": "https://kuinn.in/invite#token=" + "T" * 43,
        },
        "invites_list": _page([_INVITE]),
        "invites_revoke": {**_INVITE, "status": "revoked", "revoked_at": T1},
        "invites_lookup": {
            "tenant_name": "Fabrica",
            "role": "reviewer",
            "email": "meera@fabrica.example",
            "expires_at": T_INVITE_END,
            "account": "new",
        },
        "invites_accept": {"email": "meera@fabrica.example", "tenant_name": "Fabrica"},
        "invites_join": {"tenant_id": TENANT, "role": "reviewer"},
        "tenants_me": {
            "id": TENANT,
            "name": "Fabrica",
            "slug": "fabrica",
            "tone": "Warm, plain and factual.",
            "guidelines": ["Never claim 'best'."],
            "glossary": {"kurta set": "kurta and palazzo"},
            "status": "active",
            "auto_fix_enabled": True,
        },
        "tenants_me_update": {
            "id": TENANT,
            "name": "Fabrica",
            "slug": "fabrica",
            "tone": "Warm, plain and factual.",
            "guidelines": ["Never claim 'best'.", "Name the fabric first."],
            "glossary": {"kurta outfit": "kurta set"},
            "status": "active",
        },
        "brand_documents_upload": _JOB_ACCEPTED,
        "brand_documents_list": _page(
            [
                {
                    "id": DOCUMENT,
                    "filename": "brand-voice.md",
                    "status": "ready",
                    "chunk_count": 42,
                    "error": None,
                    "created_at": T0,
                }
            ]
        ),
        "brand_documents_delete": None,
        "products_create": _product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
        "products_list": _page(
            [
                _product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
                _product(PRODUCT_2, "FAB-KURTA-002", "Handloom Cotton Kurta"),
            ]
        ),
        "products_get": {
            **_product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
            "brand_name": "Fabindia",
            "brand_name_inherited": True,
            "gender": "women",
            "variant_attributes": {},
            "photo_facts": [_PHOTO_FACT],
            "photo_read": {"status": "read", "at": T1, "written": 1, "asked": 0},
        },
        "brand_profile_get": _BRAND_PROFILE,
        "brand_profile_update": _BRAND_PROFILE_UPDATED,
        "products_update": {
            **_product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
            "style_number": "KS-24",
            "brand_name": "Fabindia",
            "brand_name_inherited": False,
            "gender": "women",
            "variant_attributes": {},
            "mrp": "1499.00",
            "selling_price": "1299.00",
            "currency": "INR",
            "photo_facts": [{**_PHOTO_FACT, "confirmed": True, "confirmed_at": T1}],
            "product_identifier": {"type": "ean", "value": "4006381333931"},
            "identifier_exemption": False,
        },
        "products_recategorize": {
            **_product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
            "category": "ethnic_wear_kurta_sets",
        },
        "products_delete": None,
        "products_archive": {
            **_product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
            "archived_at": T1,
        },
        "products_unarchive": _product(PRODUCT_1, "FAB-KURTA-001", "Organic Cotton Kurta Set"),
        "products_bulk_delete": {
            "items": [
                {"product_id": PRODUCT_1, "http_status": 204, "error": None},
                {
                    "product_id": PRODUCT_2,
                    "http_status": 409,
                    "error": {
                        "status": "failed",
                        "error_code": "INVALID_STATUS_TRANSITION",
                        "retryable": False,
                        "errors": [
                            {
                                "field": "request",
                                "error_code": "INVALID_STATUS_TRANSITION",
                                "message": (
                                    "A listing of this product was sent to a marketplace, so "
                                    "it cannot be deleted here."
                                ),
                                "source": "system",
                                "retryable": False,
                            }
                        ],
                    },
                },
            ]
        },
        "products_bulk": {
            "import_id": IMPORT,
            "job_id": JOB,
            "status": "queued",
            "poll_url": f"/api/v1/imports/{IMPORT}",
        },
        "imports_list": _page(
            [
                {
                    "import_id": IMPORT,
                    "job_id": JOB,
                    "filename": "kurtas-december.csv",
                    "status": "partial",
                    "total_rows": 3,
                    "imported": 2,
                    "failed": 1,
                    "draft_batch_id": BATCH,
                    "created_at": T0,
                    "finished_at": T1,
                }
            ]
        ),
        "imports_get": {
            "schema_version": "2.0.0",
            "import_id": IMPORT,
            "total_rows": 3,
            "imported": 2,
            "failed": 1,
            "rows": [],
            "error": None,
            "photos": {"total": 2, "waiting": 0, "saved": 1, "failed": 1},
            "draft_batch_id": BATCH,
        },
        "imports_rows": _page(
            [
                {
                    "row_number": 3,
                    "sku": "FAB-KURTA-003",
                    "status": "failed",
                    "product_id": None,
                    "errors": [
                        {
                            "field": "file.row",
                            "error_code": "REQUIRED_FIELD_MISSING",
                            "severity": "error",
                            "message": "title is required",
                            "source": "schema",
                            "retryable": False,
                        }
                    ],
                },
                {  # G2: a row whose two photo links were read: one saved, one refused
                    "row_number": 2,
                    "sku": "FAB-KURTA-002",
                    "status": "imported",
                    "product_id": PRODUCT_1,
                    "errors": [],
                    "photos": [
                        {
                            "link_id": PHOTO_LINK,
                            "position": 1,
                            "column": "main_image",
                            "status": "saved",
                            "view": "front",
                            "image_id": IMAGE,
                            "colourway_id": None,
                            "problem": None,
                            "http_status": None,
                            "message": None,
                            "retryable": False,
                        },
                        {
                            "link_id": PHOTO_LINK_2,
                            "position": 2,
                            "column": "additional_images",
                            "status": "failed",
                            "view": None,
                            "image_id": None,
                            "colourway_id": None,
                            "problem": "not_found",
                            "http_status": 404,
                            "message": "The link returned 404. Check the link is right and public.",
                            "retryable": True,
                        },
                    ],
                },
            ]
        ),
        "imports_rows_retry": _JOB_ACCEPTED,
        # G2: photos from spreadsheet links
        "products_photo_links_retry": _JOB_ACCEPTED,
        "imports_photo_links_retry": {"queued": 3, "products": 2},
        "photo_links_dismiss": None,
        "listings_generate": {**_JOB_ACCEPTED, "listing_id": LISTING},
        "listings_validate": _VALIDATION_FAILED_SUMMARY,
        "listings_approve": {"batch_id": BATCH, "items": _BATCH_ITEMS},
        "listings_publish": {
            "batch_id": BATCH,
            "items": [
                {
                    **_BATCH_ITEMS[0],
                    "http_status": 202,
                    "listing_status": "publishing",
                    "job_id": JOB,
                }
            ],
            "poll_url": f"/api/v1/jobs/{JOB}",
        },
        "listings_list": _page(
            [
                _LISTING,
                {
                    **_LISTING,
                    "id": "0b1c2d3e-0000-4000-8000-000000000203",
                    "product_id": PRODUCT_2,
                    "status": "published",
                    "marketplace_state": "inactive",
                    "approved_version_id": VERSION,
                    "live_url": "https://www.amazon.in/dp/B0EXAMPLE1",
                    "external_id": "B0EXAMPLE1",
                    "latest_health": {
                        "scan_id": SCAN,
                        "score": "74.50",
                        "band": "needs_work",
                        "coverage": "0.88",
                        "confidence": "high",
                        "finished_at": T1,
                    },
                },
            ]
        ),
        "listings_get": {**_LISTING, "content": _CONTENT, "validation": _VALIDATION_FAILED_SUMMARY},
        "listings_preview": {
            "schema_version": "2.0.0",
            "listing_id": LISTING,
            "version": 1,
            "marketplace": "amazon",
            "product_type": "SHIRT",
            "items": [
                {
                    "product_id": PRODUCT_1,
                    "seller_sku": "KURTA-001",
                    "item_role": "standalone",
                    "payload": {
                        "productType": "SHIRT",
                        "requirements": "LISTING_PRODUCT_ONLY",
                        "attributes": {
                            "item_name": [
                                {
                                    "value": "Indigo Organic Cotton Kurta",
                                    "language_tag": "en_IN",
                                    "marketplace_id": "A21TJRUUN4KGV",
                                }
                            ],
                            "main_product_image_locator": [
                                {
                                    "media_location": f"image:{IMAGE}",
                                    "marketplace_id": "A21TJRUUN4KGV",
                                }
                            ],
                        },
                    },
                }
            ],
            "report": {**_report(True), "request_id": None},
        },
        "listings_requirements": {
            "listing_id": LISTING,
            "marketplace": "amazon",
            "category": "ethnic_wear_kurta_sets",
            "rules_version": 3,
            "has_template": True,
            "fields": [
                {
                    "path": "content.title",
                    "max_chars": 200,
                    "min_chars": 5,
                    "banned_terms": ["best", "guaranteed", "free shipping"],
                    "banned_count": 3,
                    "rules": [],
                },
                {"path": "content.bullets", "max_items": 5},
                {"path": "content.bullets[*]", "max_chars": 500},
                {"path": "content.description", "max_chars": 2000},
                {"path": "keywords.hidden_terms", "max_bytes": 250},
                {
                    "path": "*",
                    "banned_terms": ["best seller", "#1"],
                    "banned_count": 2,
                    "rules": [
                        "No links, web addresses, emails or phone numbers.",
                        "Claims like “organic”, “gots”, “certified” need the certification "
                        "attribute on the product.",
                    ],
                },
            ],
            "attributes": [
                {
                    "key": "color",
                    "level": "required",
                    "value_type": "text",
                    "held_by_variants": True,
                },
                {
                    "key": "fabric_type",
                    "level": "required",
                    "value_type": "enum",
                    "allowed_values": ["Cotton", "Silk", "Rayon"],
                    "allowed_count": 3,
                },
                {"key": "neck_style", "level": "recommended", "value_type": "text"},
            ],
        },
        "listings_status": {
            "listing_id": LISTING,
            "status": "needs_review",
            "status_reason": None,
            "marketplace_state": "not_submitted",
            "status_changed_at": T1,
            "answer": None,  # not live yet
        },
        "listings_content_patch": {**_LISTING, "content": _CONTENT, "validation": None},
        "listings_regenerate": {**_JOB_ACCEPTED, "listing_id": LISTING},
        "listings_retry_fields": {**_JOB_ACCEPTED, "listing_id": LISTING},
        "listings_submissions": _page([_SUBMISSION]),
        "listings_resolution": {
            "state": "needs_you",
            "cycles_used": 1,
            "max_cycles": 3,
            "remote_check": {"version_id": VERSION, "status": "issues", "at": T1},
            "attempts": [
                {
                    "kind": "precheck",
                    "number": 0,
                    "version": 1,
                    "at": T1,
                    "actor": "system",
                    "outcome": "issues",
                    "failed": [
                        {
                            "field": "attributes.color",
                            "message": "The value for 'color' is not one of the allowed values.",
                            "lane": "seller",
                            "cause": "seller_fact",
                            "marketplace_code": "90220",
                        }
                    ],
                    "changed": [],
                }
            ],
            "next_step": {
                "kind": "answer",
                "task_ids": [TASK],
                "text": "Answer the open question so Kuinn can fix the listing.",
            },
        },
        "listings_issue_history": {
            "marketplace": "amazon",
            "counts": {"fixed": 1, "fixing": 0, "needs_you": 1, "marketplace": 0, "staff": 0},
            "issues": [
                {
                    "id": ISSUE_2,
                    "field": "attributes.fabric_type",
                    "error_code": "PATTERN_MISMATCH",
                    "group": "content_data",
                    "handler": "you",
                    "lane": "seller",
                    "status": "open",
                    "marketplace_code": "18280",
                    "marketplace_message": "fabric_type must include a percentage.",
                    "cause": "Amazon needs a percentage for each fabric in the material detail.",
                    "action": "Write the fabric detail the way Amazon's message shows (for example "
                    "60% cotton, 40% polyester), then send the listing again.",
                    "value_submitted": "cotton",
                    "occurrences": 1,
                    "first_seen_at": T1,
                    "last_seen_at": T1,
                    "resolved_at": None,
                },
                {
                    "id": ISSUE,
                    "field": "attributes.color",
                    "error_code": "VALUE_NOT_ALLOWED",
                    "group": "content_data",
                    "handler": "kuinn",
                    "lane": "auto_repair",
                    "status": "resolved",
                    "marketplace_code": "90244",
                    "marketplace_message": "The value for 'color' is not one of the allowed "
                    "values.",
                    "cause": "Amazon accepts only values from its own list for this detail, and "
                    "the value sent is not on it.",
                    "action": "Pick a value from Amazon's list for that detail, then send the "
                    "listing again.",
                    "value_submitted": "navy blue",
                    "occurrences": 1,
                    "first_seen_at": T1,
                    "last_seen_at": T1,
                    "resolved_at": T1,
                },
            ],
            "fixes": [
                {
                    "id": REPAIR,
                    "issue_id": ISSUE,
                    "kind": "repair",
                    "field": "attributes.color",
                    "rule": "enum_fold",
                    "before": "navy blue",
                    "after": "Navy Blue",
                    "reason": "The marketplace accepts only values from its own list, so Kuinn "
                    "sent the matching value from that list.",
                    "outcome": "accepted",
                    "at": T1,
                }
            ],
            "attempts": [
                {
                    "kind": "submission",
                    "number": 1,
                    "version": 1,
                    "at": T1,
                    "actor": "user",
                    "outcome": "rejected",
                    "issue_ids": [ISSUE, ISSUE_2],
                    "fix_ids": [REPAIR],
                }
            ],
        },
        "listings_fixes_apply": {"released": 1, "job_id": JOB},
        "listings_refresh_status": {**_JOB_ACCEPTED, "listing_id": LISTING},
        "marketplaces_connect": {
            "authorize_url": "https://sellercentral.amazon.in/apps/authorize/consent?state=st_ex"
        },
        "marketplaces_callback": {"location": CALLBACK_LOCATION},
        "marketplaces_connect_confirm": _ACCOUNT,
        "marketplaces_accounts_revoke": {
            **_ACCOUNT,
            "status": "revoked",
            "needs_reconnect_since": None,
            "expires_at": None,
        },
        "marketplaces_accounts": _page([_ACCOUNT]),
        "images_upload_url": {
            "upload_url": "http://localhost:9000/marketplace-images/t/example?X-Amz-Signature=ex",
            "storage_key": f"t/{TENANT}/img/{PRODUCT_1}/main.jpg",
            "expires_at": T1,
            "headers": {"Content-Type": "image/jpeg"},
            "product_id": PRODUCT_1,
        },
        "images_delete": None,
        "images_update": {  # V1.1 (client feedback item 7): an extra photo marked as the Back
            "image_id": IMAGE,
            "slot": "secondary",
            "role": "back",
            "compliance_status": "passed",
            "job_id": None,
            "swapped": None,
        },
        "images_photo_match_keep": {  # V1.1 (client feedback item 9)
            "image_id": IMAGE,
            "photo_match": {
                "status": "mismatch",
                "colour": "Green",
                "product_match": 0.93,
                "colour_match": 0.08,
                "seen_colour": "red",
                "reason": "Same kurta design, but the photo shows a red kurta.",
                "question": "Is this photo the Green Cotton Kurta?",
                "checked_at": T1,
                "kept": True,
                "kept_at": T1,
                "kept_by_user_id": USER,
            },
        },
        "image_candidates_create": {
            "candidate_id": CANDIDATE,
            "status": "queued",
            "job_id": JOB,
            "poll_url": f"/api/v1/jobs/{JOB}",
            "accepted_image_id": None,
            "applied_preview_url": None,
        },
        "image_candidates_list": {"items": [_CANDIDATE]},
        "image_candidates_accept": {
            "image_id": IMAGE,
            "job_id": JOB,
            "status": "queued",
            "poll_url": f"/api/v1/jobs/{JOB}",
        },
        "image_candidates_reject": {
            **_CANDIDATE,
            "status": "rejected",
            "preview_url": None,
            "source_preview_url": None,
        },
        "images_upload": {
            "image_id": IMAGE,
            "job_id": JOB,
            "status": "queued",
            "poll_url": f"/api/v1/jobs/{JOB}",
        },
        "images_report": {
            "image_id": IMAGE,
            "compliance_status": "passed",
            "reports": {
                "amazon": {
                    "schema_version": "2.0.0",
                    "image_id": IMAGE,
                    "marketplace": "amazon",
                    "slot": "main",
                    "pass": True,
                    "checks": [{"check": "resolution", "method": "deterministic", "passed": True}],
                    "issues": [],
                    "confidence": None,
                    "model_used": None,
                    "agent_run_id": None,
                    "processed_at": T1,
                },
                "flipkart": None,
            },
        },
        "rules_list": _page(
            [
                {
                    "id": RULE,
                    "marketplace": "amazon",
                    "category": None,
                    "field": "content.title",
                    "rule_type": "max_length",
                    "severity": "error",
                    "version": 1,
                    "enabled": True,
                    "scope": "platform",
                }
            ]
        ),
        "rules_dry_run": _validation_result(False),
        "jobs_get": _JOB_ENVELOPE,
        "jobs_cancel": {**_JOB_ENVELOPE, "status": "cancelled", "stage": None, "finished_at": T1},
        "listings_history": _page([_AUDIT_EVENT]),
        "listings_versions": _page([_LISTING_VERSION]),
        "issues_list": _page([_ISSUE]),
        "issues_dismiss": {
            **_ISSUE,
            "status": "dismissed",
            "resolution": "accepted_warning",
            "resolved_at": T1,
            "resolved_by_user_id": USER_2,
            "updated_at": T1,
        },
        "tasks_list": _page([_TASK]),
        "tasks_answer": _FACT_TASK,
        "tasks_close": {
            **_TASK,
            "kind": "marketplace_error_review",
            "target_path": "account.listing_error",
            "question": "Review the error Amazon reported for this listing.",
            "status": "applied",
            "answered_by_user_id": USER,
            "answered_at": T1,
            "applied_at": T1,
            "resolution": "done",
            "updated_at": T1,
        },
        "analytics_get": _SUMMARY,
        "analytics_summary": _SUMMARY,
        "signup_create": {
            "request_id": SIGNUP,
            "status": "pending",
            "status_handle": SIGNUP_STATUS_HANDLE,
        },
        "signup_status": {
            "request_id": SIGNUP,
            "brand_name": "Kalakar Weaves",
            "status": "pending",
            "reason": None,
            "tenant_id": None,
            "created_at": T0,
            "decided_at": None,
            "status_handle": SIGNUP_STATUS_HANDLE,
        },
        "signup_status_poll": {
            "status": "pending",
            "brand_name": "Kalakar Weaves",
            "requested_at": T0,
            "decided_at": None,
            "reason": None,
            "question": _SIGNUP_QUESTION,
            "asked_at": T1,
            "reply": None,
            "replied_at": None,
        },
        "signup_status_reply": {
            "status": "pending",
            "brand_name": "Kalakar Weaves",
            "requested_at": T0,
            "decided_at": None,
            "reason": None,
            "question": _SIGNUP_QUESTION,
            "asked_at": T1,
            "reply": _SIGNUP_REPLY,
            "replied_at": T1,
        },
        "signup_google": _GOOGLE_SIGNUP_STATUS,
        "admin_signup_requests_list": _page([_SIGNUP_REQUEST]),
        "admin_signup_requests_approve": {
            **_SIGNUP_REQUEST,
            "status": "approved",
            "tenant_id": TENANT,
            "decided_at": T1,
        },
        "tenants_create": {
            "id": "0b1c2d3e-0000-4000-8000-000000000002",
            "name": "Kalakar Home",
            "slug": "kalakar-home",
            "status": "trial",
            "trial_ends_at": "2026-11-04T09:31:00Z",
            "role": "owner",
        },
        "admin_tenants_list": _page([_TENANT_ADMIN]),
        "admin_tenants_activate": {**_TENANT_ADMIN, "status": "active"},
        "admin_tenants_extend_trial": {
            **_TENANT_ADMIN,
            "status": "trial",
            "trial_ends_at": "2026-11-04T09:31:00Z",
        },
        "admin_signup_requests_reject": {
            **_SIGNUP_REQUEST,
            "status": "rejected",
            "reason": "We could not verify the brand; write to support with your GSTIN.",
            "decided_at": T1,
        },
        "admin_signup_requests_ask": {
            **_SIGNUP_REQUEST,
            "question": _SIGNUP_QUESTION,
            "asked_at": T1,
        },
        "admin_ai_credit_get": _AI_CREDIT,
        "products_category_suggest": {"product_id": PRODUCT_1, "status": "queued", "job_id": JOB},
        "analytics_quality": _QUALITY,
        "admin_quality": {
            **_QUALITY,
            "by_tenant": [
                {
                    "tenant_id": TENANT,
                    "listings_generated": 12,
                    "first_pass_rate": 0.6,
                    "blocked_rate": 0.0833,
                    "edit_rate": 0.3,
                    "cost_usd": 0.084,
                }
            ],
            "scan_cost": _SCAN_COST,
        },
        "imports_column_map_create": _COLUMN_MAP,
        "imports_column_map_get": _COLUMN_MAP,
        "imports_column_map_confirm": {
            **_COLUMN_MAP,
            "status": "confirmed",
            "mappings": [
                {**entry, "key": entry["key"] or "color_name", "needs_review": False}
                for entry in _COLUMN_MAP["mappings"]
            ],
            "needs_review_count": 0,
        },
        "products_size_run_create": {
            "product_id": PRODUCT_1,
            "variation_theme": "size",
            "size_run": ["s", "m"],
            "created": [
                {"id": PRODUCT_2, "sku": "KURTA-001-S", "size": "S"},
                {"id": PRODUCT_3, "sku": "KURTA-001-M", "size": "M"},
            ],
        },
        "size_chart_read_create": {
            "image_id": IMAGE,
            "status": "queued",
            "job_id": JOB,
            "poll_url": f"/api/v1/jobs/{JOB}",
        },
        "catalog_categories_list": {
            "items": [
                {
                    "category": "ethnic_wear_kurta_sets",
                    "label": "Kurta sets",
                    "enabled": True,
                    "group": "ethnic",
                    "marketplaces": [
                        {
                            "marketplace": "amazon",
                            "product_type": "KURTA",
                            "product_type_name": "Kurta",
                            "external_category_id": None,
                            "template_version": 3,
                        },
                        {
                            "marketplace": "flipkart",
                            "product_type": "kurta",
                            "product_type_name": "Kurta",
                            "external_category_id": None,
                            "template_version": 3,
                        },
                    ],
                }
            ],
            "suggest_enabled": True,
        },
        "catalog_category_suggest": {
            "suggestion_id": JOB,
            "status": "queued",
            "candidates": [],
        },
        "catalog_category_suggestion_get": {
            "suggestion_id": JOB,
            "status": "suggested",
            "candidates": [
                {
                    "category": "ethnic_wear_kurta_sets",
                    "label": "Kurta sets",
                    "confidence": 0.92,
                    "rationale": "The name says kurta with palazzo and dupatta.",
                    "unsure": False,
                }
            ],
        },
        "catalog_photo_check_create": {  # 3.1.0: the photo check before save
            "check_id": JOB,
            "status": "queued",
            "photo_match": None,
        },
        "catalog_photo_check_get": {
            "check_id": JOB,
            "status": "checked",
            "photo_match": {
                "status": "mismatch",
                "colour": "Green",
                "product_match": 0.93,
                "colour_match": 0.08,
                "seen_colour": "red",
                "reason": "Same kurta design, but the photo shows a red kurta.",
                "question": "Is this photo the Green Cotton Kurta?",
                "checked_at": T1,
                "kept": False,
                "kept_at": None,
                "kept_by_user_id": None,
            },
        },
        "skus_availability": {
            "sku": "ACME-KUR-0007",
            "available": False,
            "product_id": PRODUCT_1,
            "title": "Cotton kurta set",
            "is_variant": False,
            "deleted": False,
            "family_role": None,
        },
        "skus_availability_check": {
            "checked": 6,
            "taken": [
                {
                    "sku": "ACME-KUR-0007-RED-M",
                    "available": False,
                    "product_id": PRODUCT_1,
                    "title": "Cotton kurta set",
                    "is_variant": True,
                    "deleted": False,
                    "family_role": "variant",
                }
            ],
        },
        "skus_suggest": {"sku": "ACME-KUR-0008"},
        "catalog_requirements_get": {
            "category": "tshirts",
            "amazon": [
                "brand_name",
                "color",
                "country_of_origin",
                "fabric_type",
                "gender",
                "identifier",
                "manufacturer",
                "mrp",
                "selling_price",
            ],
            "flipkart": [
                "color",
                "country_of_origin",
                "fabric_type",
                "hsn_code",
                "manufacturer",
                "mrp",
                "package_dimensions",
                "package_weight",
                "selling_price",
            ],
            "levels": {"amazon": _TSHIRT_LEVELS_AMAZON, "flipkart": _TSHIRT_LEVELS_FLIPKART},
            "size_profile": {
                "size_system": "alpha",
                "sizes": ["XS", "S", "M", "L", "XL", "XXL", "3XL"],
                "measures": ["chest", "waist", "hip", "length"],
            },
        },
        "home_brands": {
            "as_of": T1,
            "brands": [
                {
                    "tenant_id": TENANT,
                    "name": "Bharat Threads",
                    "role": "owner",
                    "current": True,
                    "products": 12,
                    "listings": {
                        "total": 9,
                        "live": 3,
                        "partly_live": 0,
                        "live_products": 2,
                        "in_progress": 1,
                        "problem": 2,
                        "ready_to_approve": 1,
                        "ready_to_publish": 1,
                        "draft": 1,
                        "inactive": 0,
                    },
                    "needs_you": 3,
                },
                {
                    "tenant_id": "0b1c2d3e-0000-4000-8000-000000000099",
                    "name": "Kuinn Kids",
                    "role": "reviewer",
                    "current": False,
                    "products": 4,
                    "listings": {
                        "total": 4,
                        "live": 1,
                        "partly_live": 1,
                        "live_products": 2,
                        "in_progress": 0,
                        "problem": 0,
                        "ready_to_approve": 2,
                        "ready_to_publish": 0,
                        "draft": 0,
                        "inactive": 0,
                    },
                    "needs_you": 2,
                },
            ],
            "more": False,
        },
        "home_summary": {
            "as_of": T1,
            "listings": {
                "total": 9,
                "live": 3,
                "partly_live": 0,
                "live_products": 2,
                "in_progress": 1,
                "problem": 2,
                "ready_to_approve": 1,
                "ready_to_publish": 1,
                "draft": 1,
                "inactive": 0,
            },
            "by_marketplace": [
                {
                    "marketplace": "amazon",
                    "listings": 6,
                    "live": 2,
                    "partly_live": 0,
                    "in_progress": 1,
                    "problem": 1,
                    "ready_to_approve": 1,
                    "ready_to_publish": 1,
                },
                {
                    "marketplace": "flipkart",
                    "listings": 3,
                    "live": 1,
                    "partly_live": 0,
                    "in_progress": 0,
                    "problem": 1,
                    "ready_to_approve": 0,
                    "ready_to_publish": 0,
                },
            ],
            "needs_you": {
                "total": 3,
                "blocked": 1,
                "blocked_without_issue": 0,
                "questions": 1,
                "ready_to_approve": 1,
                "own_work": 0,
                "ready_to_publish": 0,
                "publishing_paused": 1,
                "waiting_on_account": 0,
                "improve": 2,
            },
            "inbox": {
                "open_items": 4,
                "questions": 3,
                "blocking_questions": 1,
                "issues": 2,
                "issues_without_question": 1,
            },
            "needs_you_items": [
                {
                    "kind": "blocked",
                    "action": "fix",
                    "product_id": PRODUCT_1,
                    "product_sku": "KURTA-001",
                    "product_title": "Hand Block Print Kurta Set",
                    "marketplace": "amazon",
                    "listing_id": LISTING,
                    "issue_id": ISSUE,
                    "issue": "The title is longer than Amazon allows.",
                    "issue_count": 1,
                    "at": T1,
                },
                {
                    "kind": "question",
                    "action": "answer",
                    "product_id": PRODUCT_1,
                    "product_sku": "KURTA-001",
                    "product_title": "Hand Block Print Kurta Set",
                    "task_id": TASK,
                    "issue": "What is the fabric?",
                    "at": T1,
                },
            ],
            "activity": [
                {
                    "kind": "write",
                    "state": "completed",
                    "text": "Wrote the Amazon listing for Hand Block Print Kurta Set",
                    "product_id": PRODUCT_1,
                    "product_title": "Hand Block Print Kurta Set",
                    "listing_id": LISTING,
                    "marketplace": "amazon",
                    "at": T1,
                },
            ],
            "marketplaces": [
                {
                    "marketplace": "amazon",
                    "enabled": True,
                    "account": "connected",
                    "publishing_enabled": False,
                    "next_step": "fix",
                },
                {
                    "marketplace": "flipkart",
                    "enabled": False,
                    "account": "not_connected",
                    "publishing_enabled": True,
                    "next_step": "connect",
                },
            ],
            "products": 7,
        },
        # V2 (v2-0 M1-02): Listing Health; scans_get is the fixture report it answers today
        "listing_health_scans_create": {
            "data": [
                {
                    **_SCAN_SUMMARY,
                    "status": "queued",
                    "score": None,
                    "band": None,
                    "coverage": None,
                    "confidence": None,
                    "checks_version": None,
                    "engine_version": None,
                    "created_at": T0,
                    "finished_at": None,
                }
            ]
        },
        "listing_health_listings_refresh_snapshot": {
            **_SCAN_SUMMARY,
            "status": "queued",
            "reason": "manual",
            "score": None,
            "band": None,
            "coverage": None,
            "confidence": None,
            "checks_version": None,
            "engine_version": None,
            "created_at": T0,
            "finished_at": None,
        },
        "listing_health_scans_list": {
            "data": [
                _SCAN_SUMMARY,
                {
                    **_SCAN_SUMMARY,
                    "id": THIN_SCAN,
                    "score": None,
                    "band": "insufficient_data",
                    "coverage": "0.1",
                    "confidence": "low",
                    "hard_gates": [],
                },
            ],
            "page": _PAGE_END,
        },
        "listing_health_scans_get": _SCAN,
        "listing_health_scans_fix": {
            "fix": _FIX,
            "asks": [
                {"issue_key": "k01:main_keyword_bullets", "check_ids": ["K01"], "task_id": TASK}
            ],
            "skipped": [{"issue_key": "a03:material_value", "reason": "below_threshold"}],
        },
        "listing_health_snapshots_list": {
            "data": [
                {
                    "id": SNAPSHOT,
                    "marketplace_account_id": ACCOUNT,
                    "marketplace": "amazon",
                    "seller_sku": "FAB-KUR-001",
                    "asin": "B0CXYZ1234",
                    "listing_id": None,
                    "in_kuinn": False,
                    "origin": "catalog_import",
                    "product_type": "KURTA",
                    "statuses": ["BUYABLE", "DISCOVERABLE"],
                    "suppressed": False,
                    "suppressed_signal": None,
                    "title": "Fabrica Organic Cotton Kurta Set for Women",
                    "price": {"amount": "1499.00", "currency": "INR"},
                    "content_digest": "5d41402abc4b2a76b9719d911017c592" * 2,
                    "fetched_at": T0,
                },
                {
                    "id": REFRESHED_SNAPSHOT,
                    "marketplace_account_id": ACCOUNT,
                    "marketplace": "amazon",
                    "seller_sku": "FAB-KUR-002",
                    "asin": "B0CXYZ5678",
                    "listing_id": LISTING,
                    "in_kuinn": True,
                    "origin": "scan_refresh",
                    "product_type": "KURTA",
                    "statuses": ["BUYABLE", "DISCOVERABLE"],
                    "suppressed": False,
                    "suppressed_signal": None,
                    "title": "Fabrica Linen Kurta for Women",
                    "price": {"amount": "1299.00", "currency": "INR"},
                    "content_digest": "7d793037a0760186574b0282f2f435e7" * 2,
                    "fetched_at": T0,
                },
            ],
            "page": _PAGE_END,
        },
        # v2-1 Week 2: the catalog import's job
        "listing_health_catalog_imports_create": _JOB_ACCEPTED,
        "listing_health_snapshots_adopt": {
            "product_id": PRODUCT_1,
            "listing_id": LISTING,
            "listing_version_id": VERSION,
            "created": True,
        },
        "listing_health_fixes_get": _FIX_DETAIL,
        "listing_health_fixes_list": {"data": [_FIX], "page": _PAGE_END},
        # v2-6 (Week 2): keywords
        "keywords_listing_get": {
            "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c1",
            "keyword_set": _KEYWORD_SET,
            "scanned_without_keywords": False,
            "search_terms_space": {"used_bytes": 236, "limit_bytes": 250},
        },
        "keywords_listing_apply": {
            "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c1",
            "version_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
            "added": ["summer shirt"],
            "skipped": [
                {"term": "linen shirt", "reason": "already_present"},
                {"term": "linen fabric roll", "reason": "low_relevance"},
            ],
        },
        "listing_health_fix_history": _FIX_HISTORY,
        "listing_health_listing_fix_history": _FIX_HISTORY,
        # v2-4 PR-3: continuous monitoring
        "monitoring_alerts_list": {"data": [_ALERT], "page": _PAGE_END},
        "monitoring_alerts_get": _ONE_ALERT,
        "monitoring_alerts_acknowledge": _ONE_ALERT,
        "monitoring_listings_list": {"data": _LIVE_LISTINGS, "page": _PAGE_END},
        "monitoring_listing_timeline": _TIMELINE,
        "monitoring_listing_sent": _SENT,
        "monitoring_listing_sent_resend": {
            "listing_id": LISTING,
            "listing_version_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
            "status": "needs_review",
            "fields": [
                {
                    "seller_sku": "KURTA-RED-M",
                    "field": "attributes.fabric_type",
                    "label": "Fabric",
                    "difference_id": _DIFFERENCE,
                }
            ],
            "price_sent": False,
            "note": (
                "Nothing is sent yet. Once a reviewer or an owner has approved it and it is"
                " published, only these fields go out, as you last sent them. The price is not"
                " sent."
            ),
        },
        "monitoring_listing_sent_keep": {
            "listing_id": LISTING,
            "difference_ids": [_DIFFERENCE],
            "alerts_closed": 1,
            "note": (
                "Your own text in Kuinn is not changed. When you publish the whole listing again,"
                " your text goes out and replaces what the marketplace shows."
            ),
        },
        # v2-5 W2-C: bulk "fix selected", one answer per item in request order
        "listing_health_fixes_rollback": {
            "fix": {**_FIX, "id": ROLLBACK_FIX, "rollback_of": FIX},
            "asks": [],
            "skipped": [],
        },
        "listing_health_fixes_create": {
            "data": [
                {"scan_id": SCAN, "fix_id": FIX, "job_id": JOB, "error_code": None},
                {
                    "scan_id": "0b1c2d3e-0000-4000-8000-000000001803",
                    "fix_id": None,
                    "job_id": None,
                    "error_code": "LISTING_BUSY",
                },
            ]
        },
        # v2-2: bulk listing
        "imports_draft": _DRAFT_ACCEPTED,
        "listings_generate_batch": {**_DRAFT_ACCEPTED, "item_count": 2},
        "batches_get": {
            "batch_id": _DRAFT_ACCEPTED["batch_id"],
            "kind": "generate",
            "item_count": 200,
            "import_id": "0b1c2d3e-0000-4000-8000-0000000000b3",
            "counts_by_state": {
                "waiting": 80,
                "queued": 4,
                "running": 4,
                "succeeded": 110,
                "partial": 0,
                "failed": 2,
                "cancelled": 0,
                "dead_letter": 0,
            },
            "driver": {
                "job_id": _DRAFT_ACCEPTED["job_id"],
                "status": "succeeded",
                "sent": 200,
                "skipped": {"not_draftable": 3},
                "not_sent": 0,
                "stopped_reason": None,
            },
            "items": {
                "counts": {
                    "queued": 0,
                    "drafting": 0,
                    "drafted": 177,
                    "failed": 20,
                    "skipped": 3,
                },
                "needs_attention": 20,
                "drafted_blocked": 33,
                "outcome": "partial",
                "cost_usd": "0.912000",
                "cost_usd_per_drafted": "0.005153",
                "failed_items_url": f"{_BATCH_URL}/failed-items",
                "failed_items_csv_url": f"{_BATCH_URL}/failed-items.csv",
                "retry_url": f"{_BATCH_URL}/retry-failed",
            },
            "created_at": "2026-12-05T09:00:00Z",
        },
        # Week 1 v1.1 item 5: the partial-failure report and "retry failed only"
        "batches_failed_items": {
            "data": [
                {
                    "item_id": "0b1c2d3e-0000-4000-8000-0000000000c7",
                    "position": 7,
                    "product_id": "0b1c2d3e-0000-4000-8000-0000000000a7",
                    "sku": "KURTA-07",
                    "marketplace": "amazon",
                    "listing_id": "0b1c2d3e-0000-4000-8000-0000000000d7",
                    "error_code": "GENERATION_FAILED",
                    "retryable": False,
                    "reason": "Kuinn could not write a listing from this product's data.",
                    "next_step": "Check the product's facts and photos, then retry it.",
                    "attempts": 1,
                    "cost_usd": "0.004100",
                    "finished_at": "2026-12-05T09:04:00Z",
                },
                {
                    "item_id": "0b1c2d3e-0000-4000-8000-0000000000c9",
                    "position": 9,
                    "product_id": "0b1c2d3e-0000-4000-8000-0000000000a9",
                    "sku": "KURTA-09",
                    "marketplace": "amazon",
                    "listing_id": "0b1c2d3e-0000-4000-8000-0000000000d9",
                    "error_code": "MODEL_UNAVAILABLE",
                    "retryable": True,
                    "reason": "The AI service was busy or down on every try.",
                    "next_step": "Retry it; the problem was temporary.",
                    "attempts": 4,
                    "cost_usd": "0.000000",
                    "finished_at": "2026-12-05T09:31:00Z",
                },
            ],
            "page": _PAGE_END,
        },
        "batches_failed_items_csv": None,
        "batches_retry_failed": {
            **_DRAFT_ACCEPTED,
            "job_id": _RETRY_JOB,
            "item_count": 20,
            "poll_url": f"/api/v1/jobs/{_RETRY_JOB}",
        },
        "imports_sheet_read": {
            "sheets": ["Products", "Sizes"],
            "sheet": "Products",
            "csv": "seller_sku,product_name,category\r\nKUR-001,Cotton Kurta,kurta\r\n",
        },
        "inbox_groups_list": _INBOX_GROUPS,
        "inbox_groups_answer": _INBOX_ANSWER,
        "admin_ai_credit_resume": {
            **_AI_CREDIT,
            "state": "ok",
            "paused_reason": None,
            "paused_at": None,
            "remaining_usd": "6.000000",
            "usage_usd": "4.000000",
        },
        # W3 SPEND-06: the brand's own AI spend
        "analytics_ai_spend": _AI_SPEND,
        # W3C-38 (v2-7 P4): a saved category request for the product being added
        "catalog_category_requests_create": {
            "id": "7d1b3c52-6a0e-4f43-9c5b-1f2e3d4c5b6a",
            "words": "Nehru jackets",
            "product_id": "3f0c2a8e-5b7d-4e1f-8a9c-0d1e2f3a4b5c",
            "created_at": "2026-12-14T10:00:00Z",
            "updated_at": "2026-12-14T10:00:00Z",
        },
        # W3CA-29 (v2-6): a listing's latest comparable set (example prices, as Amazon gives them)
        "competitors_listing_get": {
            "listing_id": "5b2d7c1e-3f4a-4b6c-8d9e-0a1b2c3d4e5f",
            "comparables": {
                "id": "9c8b7a6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d",
                "fetched_at": "2026-12-18T09:30:00Z",
                "anchor_asin": "B0OWNKURTA",
                "query": ["cotton kurta"],
                "own": {
                    "asin": "B0OWNKURTA",
                    "title": "Acme cotton kurta",
                    "brand": "Acme",
                    "product_type": "KURTA",
                    "price": {"amount": "899.00", "currency": "INR"},
                    "attributes": [],
                    "cannot_measure": [],
                    "facts_source": _FROM_CATALOG,
                    "price_source": _FROM_OWN_OFFER,
                },
                "items": [
                    {
                        "asin": "B0KURTA001",
                        "title": "Printed cotton kurta",
                        "brand": "Other Brand",
                        "product_type": "KURTA",
                        "sales_rank": 120,
                        "price": {"amount": "799.00", "currency": "INR"},
                        "attributes": [],
                        "cannot_measure": [],
                        "facts_source": _FROM_CATALOG,
                        "price_source": _FROM_PRICE_READ,
                    },
                    {
                        "asin": "B0KURTA002",
                        "title": "Straight cotton kurta",
                        "product_type": "KURTA",
                        "sales_rank": 340,
                        "price": {"amount": "999.00", "currency": "INR"},
                        "attributes": [],
                        "cannot_measure": [],
                        "facts_source": _FROM_CATALOG,
                        "price_source": _FROM_PRICE_READ,
                    },
                ],
                "pricing": "ok",
                "partial": False,
                "price_range": {
                    "min": {"amount": "799.00", "currency": "INR"},
                    "median": {"amount": "799.00", "currency": "INR"},
                    "max": {"amount": "999.00", "currency": "INR"},
                },
                "price_position": {
                    "min": {"amount": "799.00", "currency": "INR"},
                    "median": {"amount": "799.00", "currency": "INR"},
                    "max": {"amount": "999.00", "currency": "INR"},
                    "own": "within",
                    "own_price": {"amount": "899.00", "currency": "INR"},
                    "own_source": _FROM_OWN_OFFER,
                },
                "cannot_measure": ["reviews", "ratings"],
            },
            "cannot_measure": [],
            "last_refresh": {
                "job_id": "4e1a9c7b-2d3f-4a5b-8c6d-7e8f9a0b1c2d",
                "status": "succeeded",
                "stopped": None,
                "finished_at": "2026-12-18T09:30:00Z",
            },
        },
        "competitors_listing_refresh": _JOB_ACCEPTED,
        # V2 week 2 T15: a product with no listing
        "competitors_product_get": {
            "product_id": "3f0c2a8e-5b7d-4e1f-8a9c-0d1e2f3a4b5c",
            "comparables": {
                "id": "2a4c6e80-1b3d-4f5a-9c7e-8d0f1a2b3c4d",
                "fetched_at": "2026-12-18T09:30:00Z",
                "anchor_asin": None,
                "query": ["men oversized cotton t-shirts", "men black t-shirts"],
                "own": None,
                "items": [
                    {
                        "asin": "B0SHIRT001",
                        "title": "Men's oversized cotton T-shirt",
                        "brand": "Other Brand",
                        "product_type": "SHIRT",
                        "sales_rank": 210,
                        "price": {"amount": "499.00", "currency": "INR"},
                        "attributes": [],
                        "cannot_measure": [],
                        "facts_source": _FROM_CATALOG,
                        "price_source": _FROM_PRICE_READ,
                    },
                    {
                        "asin": "B0SHIRT002",
                        "title": "Men's black T-shirt",
                        "product_type": "SHIRT",
                        "sales_rank": 95,
                        "price": {"amount": "649.00", "currency": "INR"},
                        "attributes": [],
                        "cannot_measure": [],
                        "facts_source": _FROM_CATALOG,
                        "price_source": _FROM_PRICE_READ,
                    },
                    {
                        "asin": "B0SHIRT003",
                        "title": "Men's heavy cotton T-shirt",
                        "product_type": "SHIRT",
                        "sales_rank": 430,
                        "price": {"amount": "899.00", "currency": "INR"},
                        "attributes": [],
                        "cannot_measure": [],
                        "facts_source": _FROM_CATALOG,
                        "price_source": _FROM_PRICE_READ,
                    },
                ],
                "pricing": "ok",
                "partial": False,
                "price_range": {
                    "min": {"amount": "499.00", "currency": "INR"},
                    "median": {"amount": "649.00", "currency": "INR"},
                    "max": {"amount": "899.00", "currency": "INR"},
                },
                "price_position": {
                    "min": {"amount": "499.00", "currency": "INR"},
                    "median": {"amount": "649.00", "currency": "INR"},
                    "max": {"amount": "899.00", "currency": "INR"},
                    "own": "within",
                    "own_price": {"amount": "699.00", "currency": "INR"},
                    "own_source": {"source": "kuinn", "at": "2026-12-18T09:00:00Z"},
                },
                "cannot_measure": ["reviews", "ratings"],
            },
            "cannot_measure": [],
            "last_refresh": {
                "job_id": "6c2e8a4d-9b1f-4d3c-a5e7-0f1b2c3d4e5f",
                "status": "succeeded",
                "stopped": None,
                "finished_at": "2026-12-18T09:30:00Z",
            },
        },
        "competitors_product_refresh": _JOB_ACCEPTED,
        # W4-P1 (v2-6 profit, provisional): no fee table entered, so every fee reads unknown
        "profit_calculate": {"fee_source": "none", "reasons": [], "warnings": ["fees_not_set"]},
        "profit_fee_tables_list": {"data": [_FEE_TABLE_NOT_SET]},
        "profit_fee_tables_update": _FEE_TABLE_SET,
    }
)
