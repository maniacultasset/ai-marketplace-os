"""S26 T4 (AC 2, OWASP API3): broken object-property-level authorisation.

Mass assignment: every JSON body refuses a server-owned field (`tenant_id`, `status`, the
approver or creator, `id`) with 422 `VALIDATION_FAILED` and writes nothing, because every request
model forbids extra keys. Excessive exposure: no response schema and no read answer names a
secret-shaped key; the exemptions are the top-level `access_token` / `refresh_token` of
`TokenResponse` on login, refresh and switch-tenant, and the DPP-1 (ADR-0021) sign-in and MFA
answers listed op by op in `SECRET_KEYS_BY_OP`, each at its one declared place.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.api.v1.surface import OPS, Operation
from app.core.redaction import DENY_KEYS, DENY_SUFFIXES
from tests.api_requests import V2_STUB_OPS

from .conftest import World2, call_for, ids_of, send, tenant_fingerprint, walk

MASS_FIELDS = ("tenant_id", "status", "approved_by_user_id", "created_by_user_id", "id")
JSON_OPS = [
    op
    for op in OPS.values()
    if op.has_body
    and op.op_id
    not in {"brand_documents_upload", "products_bulk", "images_upload", "imports_sheet_read"}
]
EXTRA_DENIED = frozenset(
    {"token_enc", "password_hash", "refresh_token_hash", "payload_storage_key"}
)
# Personal data the product shows its own users by design: a member list and "who am I".
# ADR-0019: the platform admin's sign-up queue shows the applicant's email and phone.
PERSONAL_KEYS = frozenset({"email", "phone"})
PERSONAL_OPS = frozenset(
    {
        "auth_me",
        "members_list",
        "members_patch",
        "admin_signup_requests_list",
        "admin_signup_requests_approve",
        "admin_signup_requests_reject",
        "admin_signup_requests_ask",
        # ADR-0020: the person's own Google email, shown back to them (top level and in the
        # sign-up or link payload)
        "auth_google_complete",
        # SI5 (ADR-0029): the invited email, shown to the inviting team and to the link holder
        "invites_create",
        "invites_list",
        "invites_revoke",
        "invites_lookup",
        "invites_accept",
    }
)
# SI1 D2 and T5 (`PartyOut`): a manufacturer's GSTIN is the business's public tax
# registration (searchable on the GST portal, printed on every invoice), not personal data. The
# tenant's own users read it back on the brand profile and the product's `manufacturer`
# (`PartyOut`); the party's email and phone are never answered. `redaction.DENY_KEYS` keeps it
# out of logs and audit payloads all the same.
BUSINESS_KEYS = frozenset({"gstin"})
BUSINESS_OPS = frozenset(
    {
        "brand_profile_get",
        "brand_profile_update",
        "products_create",
        "products_get",
        "products_list",
        "products_update",
        # SI9: recategorize answers the same `ProductOut`
        "products_recategorize",
        # Chrome pass 2: archive and unarchive answer the same `ProductOut`
        "products_archive",
        "products_unarchive",
    }
)
TOKEN_KEYS = frozenset({"access_token", "refresh_token"})
# The rules dry-run body carries the seam's CanonicalListing (CANON.md:122: every seam model is a
# WireModel, `extra="ignore"`, so a newer peer's keys are dropped, never stored). The dry-run
# writes nothing, and its own request model forbids extra keys at the top level.
SEAM_MODELS = frozenset(
    # KeywordReason (2.1.0): the canonical listing's keyword reasons, a seam model like Claim
    {"CanonicalListing", "Claim", "ImageRef", "KeywordReason", "ListingContent", "ListingKeywords"}
)
TOKEN_OPS = frozenset(
    {
        "auth_login",
        "auth_refresh",
        "auth_switch_tenant",
        # DPP-1 (ADR-0021): a `LoginResult` with `status=signed_in` carries the pair at the top
        "auth_login_mfa",
        "auth_password_expired",
        # ADR-0020: the Google link step ends like a password login
        "auth_google_link",
    }
)
_TOP: dict[str, bool] = {"access_token": True, "refresh_token": True}
# ADR-0023: a `LoginResult` also hands out the browser's new trusted-browser token
_LOGIN_RESULT_TOP: dict[str, bool] = {**_TOP, "challenge_token": True, "device_token": True}
# The secret-bearing response keys each op answers by design, and whether at the top level of its
# success body (True) or only nested (False). Any other op, key or placement fails.
SECRET_KEYS_BY_OP: dict[str, dict[str, bool]] = {
    "auth_login": _LOGIN_RESULT_TOP,
    "auth_refresh": _TOP,
    "auth_switch_tenant": _TOP,
    # DPP-1 (ADR-0021): `LoginResult` hands out the sign-in challenge or the token pair
    "auth_login_mfa": _LOGIN_RESULT_TOP,
    "auth_password_expired": _LOGIN_RESULT_TOP,
    # DPP-1 (ADR-0021): the recovery codes are shown once at confirm, with the `LoginResult`
    # nested under `result` only (`test_api3_login_confirm_nests_only_login_result`)
    "auth_login_mfa_confirm": {
        "recovery_codes": True,
        "access_token": False,
        "refresh_token": False,
        "challenge_token": False,
        "device_token": False,
    },
    # DPP-1 (ADR-0021): the TOTP secret is shown once at enrolment, for the authenticator app
    "auth_login_mfa_enroll": {"otpauth_uri": True, "secret_b32": True},
    "auth_mfa_totp_enroll": {"otpauth_uri": True, "secret_b32": True},
    "auth_mfa_totp_confirm": {"recovery_codes": True},
    "auth_mfa_recovery_codes": {"recovery_codes": True},
    # DPP-1 (ADR-0021): a step-up answers a fresh access token only (the refresh token is kept)
    "auth_mfa_step_up": {"access_token": True},
    # ADR-0020: the Google step nests the `LoginResult` under `login` and hands out the single-use
    # sign-up or link handle; the link step answers a `LoginResult`
    "auth_google_complete": {
        "access_token": False,
        "refresh_token": False,
        "challenge_token": False,
        "device_token": False,
        "details_handle": False,
        "link_handle": False,
        # ADR-0019 amendment: the pending outcome's status handle, under `signup`
        "status_handle": False,
    },
    "auth_google_link": _LOGIN_RESULT_TOP,
    # ADR-0019 amendment: the applicant's read-only status handle, kept by their browser for
    # `signup_status_poll` (only its sha256 is stored)
    "signup_create": {"status_handle": True},
    "signup_status": {"status_handle": True},
    "signup_google": {"status_handle": True},
    # ADR-0020: a boolean (no password on a Google-only account), not a secret
    "auth_security": {"has_password": True},
    # SI7: the candidate list signs 10-minute previews (nested under `items`, never stored or
    # logged); the reject answer declares the same keys and sends them null (CP-D18)
    "image_candidates_list": {"preview_url": False, "source_preview_url": False},
    "image_candidates_reject": {"preview_url": True, "source_preview_url": True},
    # the "already applied" create answer signs the used candidate's image the same way
    "image_candidates_create": {"applied_preview_url": True},
    # SI5 (ADR-0029): the copied link is shown once, to the owner or admin who asked for it
    "invites_create": {"invite_url": True},
    "members_password_reset": {"reset_url": True},
    # saved photo views: 10-minute signed GETs of the tenant's own derived copies (never stored
    # or logged), the main photo's at the top of a product and each image's under `image_details`
    **{
        op: {"thumbnail_url": True, "view_url": False}
        for op in (
            "products_get",
            "products_create",
            "products_update",
            "products_recategorize",
            "products_archive",
            "products_unarchive",
        )
    },
    "products_list": {"thumbnail_url": False, "view_url": False},
}


def denied(key: str) -> bool:
    name = key.lower()
    return name in DENY_KEYS or name.endswith(DENY_SUFFIXES) or name in EXTRA_DENIED


def allowed_in(op_id: str, key: str, *, top_level: bool) -> bool:
    secret = SECRET_KEYS_BY_OP.get(op_id, {})
    if key in secret:
        return secret[key] is top_level
    if key in BUSINESS_KEYS and op_id in BUSINESS_OPS:
        return True
    return key in PERSONAL_KEYS and op_id in PERSONAL_OPS


async def _save_chart(api: httpx.AsyncClient, product_id: str, headers: dict[str, str]) -> None:
    auth = {k: v for k, v in headers.items() if k.lower() != "idempotency-key"}
    url = f"/api/v1/products/{product_id}"
    got = await api.get(url, headers=auth)
    assert got.status_code == 200, got.text[:300]
    chart = {"unit": "cm", "basis": "garment", "rows": [{"size": "M", "chest": 100}]}
    saved = await api.patch(
        url, json={"size_chart": chart}, headers={**auth, "If-Match": got.headers["ETag"]}
    )
    assert saved.status_code == 200, saved.text[:300]


@pytest.mark.parametrize("op", JSON_OPS, ids=ids_of(JSON_OPS))
async def test_api3_unknown_fields_422(
    api: httpx.AsyncClient, world2: World2, op: Operation
) -> None:
    from tests.support.rate_limits import reset_rate_limits

    conn = world2.base.conn
    acme = world2.side("acme").tenant_id
    headers = world2.caller_headers(op)
    if op.op_id == "auth_password_change":
        # DPP-1 (ADR-0021): the one-change-a-day minimum age is a 422 by design; the seeded
        # passwords are older than that here, so the valid call passes
        conn.execute("UPDATE users SET password_changed_at = now() - interval '2 days'")
    if op.op_id == "products_size_run_create":  # V1.1: the run needs a saved size chart
        await _save_chart(api, str(world2.side("acme").ids["product_id"]), headers)
    # the body without the extra key passes validation, so the 422 below is the extra key's
    base = await send(api, call_for(op, world2, "acme"), headers)
    assert base.status_code != 422, (op.op_id, base.text[:300])
    before = tenant_fingerprint(conn, acme)
    for name in MASS_FIELDS:
        reset_rate_limits(conn)
        call = call_for(op, world2, "acme")
        call.json = {**(call.json or {}), name: str(world2.side("bharat").tenant_id)}
        response = await send(api, call, headers)
        assert response.status_code == 422, (op.op_id, name, response.text)
        assert response.json()["error"]["type"] == "VALIDATION_FAILED", (op.op_id, name)
    assert tenant_fingerprint(conn, acme) == before, op.op_id


_SPEC: dict[str, Any] = {}


def openapi_spec() -> dict[str, Any]:
    """`create_app().openapi()`, built once per worker (the env is the CI block every time)."""
    if not _SPEC:
        from app.main import create_app

        _SPEC.update(create_app().openapi())
    return _SPEC


def _schemas(spec: dict[str, Any]) -> dict[str, Any]:
    return spec["components"]["schemas"]  # type: ignore[no-any-return]


def _refs(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            yield ref.rsplit("/", 1)[-1]
        for value in node.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


def _closure(spec: dict[str, Any], roots: Iterator[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        stack.extend(_refs(_schemas(spec)[name]))
    return seen


def _request_schemas(spec: dict[str, Any], content: str) -> set[str]:
    roots: list[str] = []
    for item in spec["paths"].values():
        for operation in item.values():
            body = (operation.get("requestBody") or {}).get("content", {}).get(content)
            if body:
                roots.extend(_refs(body["schema"]))
    return _closure(spec, iter(roots))


def test_api3_request_models_forbid_extra(auth_db: Any) -> None:
    """Every object schema a JSON body reaches (nested models included) is closed."""
    spec = openapi_spec()
    names = _request_schemas(spec, "application/json")
    assert names, "no JSON request bodies found"
    open_models = sorted(
        name
        for name in names
        if name not in SEAM_MODELS
        and _schemas(spec)[name].get("type") == "object"
        and _schemas(spec)[name].get("additionalProperties") is not False
        and "properties" in _schemas(spec)[name]
    )
    assert open_models == [], f"request models without extra='forbid': {open_models}"


def _response_keys(spec: dict[str, Any], op_id: str) -> Iterator[tuple[str, bool]]:
    """(property name, at the top level of the success body) for every schema `op_id`'s
    success response reaches."""
    for item in spec["paths"].values():
        for operation in item.values():
            if operation.get("operationId") != op_id:
                continue
            for status, response in operation["responses"].items():
                if not status.startswith("2"):
                    continue
                for media in (response.get("content") or {}).values():
                    top = list(_refs(media["schema"]))
                    for name in top:
                        for key in _schemas(spec)[name].get("properties", {}):
                            yield key, True
                    for name in _closure(spec, iter(top)) - set(top):
                        for key in _schemas(spec)[name].get("properties", {}):
                            yield key, False


@pytest.mark.parametrize("op", list(OPS.values()), ids=list(OPS))
def test_api3_no_response_schema_holds_denied_key(auth_db: Any, op: Operation) -> None:
    spec = openapi_spec()
    bad = sorted(
        key
        for key, top in _response_keys(spec, op.op_id)
        if denied(key) and not allowed_in(op.op_id, key, top_level=top)
    )
    assert bad == [], (op.op_id, bad)


# v2-0: a Listing Health stub answers 501 until its owner step (tests/api_requests.py)
READ_OPS = [
    op
    for op in OPS.values()
    if op.method == "GET" and not op.public and op.op_id not in V2_STUB_OPS
]


@pytest.mark.parametrize("op", READ_OPS, ids=ids_of(READ_OPS))
async def test_api3_no_response_holds_denied_key(
    api: httpx.AsyncClient, world2: World2, op: Operation
) -> None:
    """The answers themselves, walked recursively (a free-form JSON column included)."""
    response = await send(api, call_for(op, world2, "acme"), world2.caller_headers(op))
    assert response.status_code < 500, (op.op_id, response.text)
    if not response.headers.get("content-type", "").startswith("application/json"):
        return
    body = response.json()
    top = body.items() if isinstance(body, dict) else ()
    for key, inner in top:
        assert not denied(key) or allowed_in(op.op_id, key, top_level=True), (op.op_id, key)
        for nested, _ in walk(inner):
            assert not denied(nested) or allowed_in(op.op_id, nested, top_level=False), (
                op.op_id,
                nested,
            )
    if not isinstance(body, dict):
        for key, _ in walk(body):
            assert not denied(key) or allowed_in(op.op_id, key, top_level=False), (op.op_id, key)


async def test_api3_token_keys_only_top_level_on_auth_login_refresh(
    api: httpx.AsyncClient, world2: World2
) -> None:
    from tests.integration.auth_support import PASSWORD

    login = await api.post(
        "/api/v1/auth/login", json={"email": "owner@acme.test", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    refresh = await api.post(
        "/api/v1/auth/refresh", json={"refresh_token": login.json()["refresh_token"]}
    )
    assert refresh.status_code == 200, refresh.text
    for response in (login, refresh):
        body = response.json()
        assert set(body) >= TOKEN_KEYS
        nested = [key for value in body.values() for key, _ in walk(value)]
        assert not TOKEN_KEYS & set(nested), nested
    spec = openapi_spec()
    for op_id in OPS:
        keys = {key for key, _ in _response_keys(spec, op_id)}
        top = {key for key, at_top in _response_keys(spec, op_id) if at_top}
        if op_id in TOKEN_OPS:
            assert top >= TOKEN_KEYS, op_id
        else:
            # DPP-1 (ADR-0021): only the ops in SECRET_KEYS_BY_OP name a token key, as declared
            expected = {k for k in TOKEN_KEYS if k in SECRET_KEYS_BY_OP.get(op_id, {})}
            assert TOKEN_KEYS & keys == expected, op_id


def test_api3_secret_key_allow_list_matches_the_surface(auth_db: Any) -> None:
    """Every allow-listed op exists and answers each listed key at the listed place: a stale
    entry cannot quietly widen the exemption for a later op or field."""
    spec = openapi_spec()
    assert set(SECRET_KEYS_BY_OP) <= set(OPS)
    for op_id, allowed in SECRET_KEYS_BY_OP.items():
        found = {
            (k, top)
            for k, top in _response_keys(spec, op_id)
            if denied(k) and not (k in PERSONAL_KEYS and op_id in PERSONAL_OPS)
            # a GSTIN has its own allow list (`test_api3_business_key_allow_list_matches_the_surface`)
            and not (k in BUSINESS_KEYS and op_id in BUSINESS_OPS)
        }
        assert found == set(allowed.items()), op_id


def test_api3_business_key_allow_list_matches_the_surface(auth_db: Any) -> None:
    """Exactly the ops in `BUSINESS_OPS` answer a GSTIN, nested in a `PartyOut` and never at the
    top level, and `PartyOut` holds no email or phone: a stale entry cannot widen the exemption."""
    spec = openapi_spec()
    assert set(OPS) >= BUSINESS_OPS
    answering = {
        op_id for op_id in OPS if any(k in BUSINESS_KEYS for k, _ in _response_keys(spec, op_id))
    }
    assert answering == BUSINESS_OPS
    for op_id in BUSINESS_OPS:
        assert not any(k in BUSINESS_KEYS and top for k, top in _response_keys(spec, op_id)), op_id
    party = set(_schemas(spec)["PartyOut"]["properties"])
    assert "gstin" in party and not party & PERSONAL_KEYS, party


def test_api3_login_confirm_nests_only_login_result(auth_db: Any) -> None:
    """DPP-1 (ADR-0021): the confirm answer's nested token keys come from its `result`
    `LoginResult` alone."""
    spec = openapi_spec()
    confirm = _schemas(spec)["LoginConfirmOut"]
    assert set(confirm["properties"]) == {"recovery_codes", "result"}
    assert list(_refs(confirm["properties"]["result"])) == ["LoginResult"]
