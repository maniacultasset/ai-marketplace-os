"""ADR-0019: self-serve sign-up with platform-admin approval, without a database.

The request models (mass assignment, validators), the slug derivation, the decision table, the
registry rows and their policy, the platform-admin dependency, the service flows over fake
repositories, the `user make-admin` arguments and the 0010 revision's shape. The database half
(RLS, the trigger, the HTTP flows) is in tests/integration/test_signup_api.py and
tests/tenant_isolation/test_signup_isolation.py.
"""

from __future__ import annotations

import importlib.util
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.api.errors import install_error_handlers
from app.api.v1.schemas.auth import MeOut
from app.api.v1.schemas.signup import (
    SignupApprove,
    SignupCreate,
    SignupReject,
    SignupStatusRequest,
)
from app.api.v1.surface import NO_ROLES, OPS, cases, declared_responses
from app.core.errors import ConflictError, NotFoundError
from app.core.rbac import PLATFORM_ADMIN, Action, Principal, route_policy
from app.repositories.identity import AuthState, SignupPollRow, SignupRow, SlugTakenError, UserRow
from app.services import signup as svc
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from pydantic import ValidationError

TENANT_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
GOOD: dict[str, Any] = {
    "brand_name": "Kalakar Weaves",
    "owner_name": "Meera Iyer",
    "email": "Founder@Kalakar.Example",
    "password": "Brass-Lantern-Path-0123",
}


# ---- request models ----


def test_signup_minimal_body_valid_and_email_lowered() -> None:
    body = SignupCreate.model_validate(GOOD)
    assert body.email == "founder@kalakar.example"
    assert body.phone is None and body.website is None
    assert body.password.get_secret_value() == "Brass-Lantern-Path-0123"


def test_signup_optional_fields_valid() -> None:
    body = SignupCreate.model_validate(
        {**GOOD, "phone": "+91 98765 43210", "website": "https://kalakar.example/shop"}
    )
    assert body.phone == "+91 98765 43210"
    assert body.website == "https://kalakar.example/shop"


@pytest.mark.parametrize(
    "field_name", ["is_platform_admin", "status", "tenant_id", "role", "decided_by_user_id"]
)
def test_signup_mass_assignment_refused(field_name: str) -> None:
    with pytest.raises(ValidationError):
        SignupCreate.model_validate({**GOOD, field_name: True})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("brand_name", ""),
        ("brand_name", "   "),
        ("brand_name", "x" * 201),
        ("brand_name", "bad\x00name"),
        ("owner_name", ""),
        ("email", "no-at-sign"),
        ("email", "a@b@c.test"),
        ("email", "o" + chr(0xFEFF) + "@kalakar.example"),
        ("email", "x" * 250 + "@k.example"),
        ("password", "short-pass"),
        ("password", "x" * 1025),
        ("phone", "12"),
        ("phone", "call me maybe"),
        ("website", "ftp://kalakar.example"),
        ("website", "https://localhost"),
        ("website", "javascript:alert(1)"),
    ],
)
def test_signup_invalid_field_422(key: str, value: str) -> None:
    with pytest.raises(ValidationError):
        SignupCreate.model_validate({**GOOD, key: value})


@pytest.mark.parametrize("missing", ["brand_name", "owner_name", "email", "password"])
def test_signup_required_fields(missing: str) -> None:
    with pytest.raises(ValidationError):
        SignupCreate.model_validate({k: v for k, v in GOOD.items() if k != missing})


def test_status_request_shape() -> None:
    SignupStatusRequest.model_validate({"email": "a@b.example", "password": "x"})
    with pytest.raises(ValidationError):
        SignupStatusRequest.model_validate({"email": "a@b.example", "password": ""})


@pytest.mark.parametrize("days", [0, 366, 1.5, "x"])
def test_approve_trial_days_bounds(days: Any) -> None:
    with pytest.raises(ValidationError):
        SignupApprove.model_validate({"trial_days": days})


def test_approve_body_optional_fields() -> None:
    assert SignupApprove.model_validate({}).trial_days is None
    assert SignupApprove.model_validate({"trial_days": 30}).trial_days == 30
    with pytest.raises(ValidationError):
        SignupApprove.model_validate({"tenant_id": str(uuid.uuid4())})


@pytest.mark.parametrize("reason", ["", "  ", "x" * 1001, "a\x00b"])
def test_reject_reason_bounds(reason: str) -> None:
    with pytest.raises(ValidationError):
        SignupReject.model_validate({"reason": reason})


def test_me_out_platform_admin_defaults_false() -> None:
    me = MeOut.model_validate(
        {
            "user_id": str(uuid.uuid4()),
            "email": "a@b.example",
            "tenant_id": str(uuid.uuid4()),
            "role": "owner",
            "memberships": [],
        }
    )
    assert me.is_platform_admin is False


# ---- slugs ----


@pytest.mark.parametrize(
    ("brand", "slug"),
    [
        ("Kalakar Weaves", "kalakar-weaves"),
        ("  Café  Déjà Vu!! ", "cafe-deja-vu"),
        ("ACME & Sons (India) Pvt. Ltd.", "acme-sons-india-pvt-ltd"),
        ("--a--", "brand"),
        ("गुलमोहर", "brand"),
        ("Z", "brand"),
        ("x" * 80, "x" * 32),
        ("abcdefghij abcdefghij abcdefghij-xyz", "abcdefghij-abcdefghij-abcdefghij"),
    ],
)
def test_slug_base(brand: str, slug: str) -> None:
    assert svc.slug_base(brand) == slug
    assert TENANT_SLUG.fullmatch(slug)


def test_slug_base_never_ends_with_hyphen() -> None:
    assert svc.slug_base("a" * 31 + " b") == "a" * 31


def test_slug_candidates_suffixes_fit_the_check() -> None:
    tokens = iter(["0a1b", "ffff"])
    got = list(svc.slug_candidates("x" * 80, attempts=3, token=lambda: next(tokens)))
    assert got == ["x" * 32, "x" * 32 + "-0a1b", "x" * 32 + "-ffff"]
    assert all(TENANT_SLUG.fullmatch(s) for s in got)
    assert len(list(svc.slug_candidates("Kalakar"))) == svc.SLUG_ATTEMPTS


# ---- the decision table ----


@pytest.mark.parametrize(
    ("status", "decision", "outcome"),
    [
        ("pending", "approve", "apply"),
        ("pending", "reject", "apply"),
        ("approved", "approve", "same"),
        ("rejected", "reject", "same"),
        ("approved", "reject", "conflict"),
        ("rejected", "approve", "conflict"),
    ],
)
def test_decision_outcome(status: str, decision: Any, outcome: str) -> None:
    assert svc.decision_outcome(status, decision) == outcome


# ---- the registry ----

SIGNUP_OPS = ("signup_create", "signup_status", "signup_status_poll", "signup_status_reply")
ADMIN_OPS = (
    "admin_signup_requests_list",
    "admin_signup_requests_approve",
    "admin_signup_requests_reject",
    "admin_signup_requests_ask",
)


@pytest.mark.parametrize("op_id", SIGNUP_OPS)
def test_signup_ops_public(op_id: str) -> None:
    op = OPS[op_id]
    assert op.public and op.action is None and op.policy == "public"
    # client item 2: only the one reply can cross a state (409 for a second, different one)
    extra = {"conflict"} if op_id == "signup_status_reply" else set()
    assert cases(op) == {"success", "validation", *extra}


def test_signup_status_declares_401() -> None:
    assert 401 in declared_responses(OPS["signup_status"])
    assert 401 not in declared_responses(OPS["signup_create"])


@pytest.mark.parametrize("op_id", ADMIN_OPS)
def test_admin_ops_platform_admin_only(op_id: str) -> None:
    op = OPS[op_id]
    assert op.platform_admin and op.action is None and not op.public
    assert op.roles == NO_ROLES
    assert op.policy == PLATFORM_ADMIN
    assert {"missing_auth", "invalid_token", "wrong_role", "wrong_tenant"} <= cases(op)
    responses = declared_responses(op)
    assert responses[403]["content"]["application/json"]["example"]["error"]["type"] == (
        ErrorCode.PERMISSION_DENIED.value
    )


@pytest.mark.parametrize("op_id", ADMIN_OPS[1:])
def test_admin_decisions_declare_404_and_409(op_id: str) -> None:
    codes = OPS[op_id].error_codes
    assert codes[404] == (ErrorCode.NOT_FOUND,)
    assert codes[409] == (ErrorCode.INVALID_STATUS_TRANSITION,)


def test_no_new_error_codes() -> None:
    # MINOR only (docs/RULES.md §11): the flow reuses existing codes.
    used = {c for op_id in (*SIGNUP_OPS, *ADMIN_OPS) for cs in OPS[op_id].error_codes.values()
            for c in cs}  # fmt: skip
    assert {c.value for c in used} <= {
        "VALIDATION_FAILED", "PAYLOAD_TOO_LARGE", "UNAUTHENTICATED", "PERMISSION_DENIED",
        "NOT_FOUND", "INVALID_STATUS_TRANSITION", "RATE_LIMITED",
        # DPP-1 (2.0.0): approve and reject need a TOTP step-up under MFA_ENFORCEMENT=all
        "MFA_STEP_UP_REQUIRED", "MFA_ENROLLMENT_REQUIRED",
    }  # fmt: skip


def test_operation_rejects_public_and_platform_admin() -> None:
    with pytest.raises(ValueError, match="not both"):
        replace(OPS["signup_create"], platform_admin=True)
    with pytest.raises(ValueError, match="no action"):
        replace(OPS["admin_signup_requests_list"], action=Action.TENANT_READ)


def test_admin_routes_carry_platform_policy(v1_app: FastAPI) -> None:
    from fastapi.routing import iter_route_contexts

    found = {
        c.operation_id: route_policy(c)
        for c in iter_route_contexts(list(v1_app.routes))
        if getattr(c, "operation_id", None) in (*ADMIN_OPS, *SIGNUP_OPS)
    }
    assert found == {
        **dict.fromkeys(ADMIN_OPS, PLATFORM_ADMIN),
        **dict.fromkeys(SIGNUP_OPS, "public"),
    }


# ---- the platform-admin dependency ----


def _principal() -> Principal:
    return Principal(uuid.uuid4(), uuid.uuid4(), "owner", "owner@acme.test", "jti-1")


def _admin_app(monkeypatch: pytest.MonkeyPatch, *, admin: bool) -> TestClient:
    from app.api.v1 import deps
    from app.services import signup as signup_service

    async def fake_flag(_: Principal) -> bool:
        return admin

    monkeypatch.setattr(signup_service, "is_platform_admin", fake_flag)
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/x", dependencies=[deps.require_platform_admin()])
    async def x() -> dict[str, str]:
        return {"ok": "yes"}

    principal = _principal()
    app.dependency_overrides[deps.get_current_principal] = lambda: principal
    return TestClient(app, raise_server_exceptions=False)


def test_platform_admin_dependency_lets_admin_through(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _admin_app(monkeypatch, admin=True).get("/x").json() == {"ok": "yes"}


def test_platform_admin_dependency_refuses_owner_403(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _admin_app(monkeypatch, admin=False).get("/x")
    assert response.status_code == 403
    assert response.json()["error"]["type"] == ErrorCode.PERMISSION_DENIED.value


def test_platform_admin_dependency_needs_a_principal() -> None:
    from app.api.v1 import deps

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/x", dependencies=[deps.require_platform_admin()])
    async def x() -> dict[str, str]:  # pragma: no cover - never reached
        return {}

    assert TestClient(app).get("/x").status_code == 401


def test_require_platform_admin_is_cached_and_marked() -> None:
    from app.api.v1 import deps

    dep = deps.require_platform_admin()
    assert dep is deps.require_platform_admin()
    app = FastAPI()

    @app.get("/x", dependencies=[dep])
    async def x() -> None:  # pragma: no cover
        return None

    route = next(r for r in app.routes if getattr(r, "path", "") == "/x")
    assert route_policy(route) == PLATFORM_ADMIN
    _ = Depends  # the marker is a Depends like require()'s


# ---- the service over fakes ----


NOW = datetime(2026, 10, 11, 9, 0, tzinfo=UTC)


def _row(**changes: Any) -> SignupRow:
    base = SignupRow(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        email="founder@kalakar.example",
        brand_name="Kalakar Weaves",
        owner_name="Meera Iyer",
        phone=None,
        website=None,
        status="pending",
        reason=None,
        created_tenant_id=None,
        decided_at=None,
        created_at=NOW,
    )
    return replace(base, **changes)


@dataclass
class World:
    users: dict[str, UserRow] = field(default_factory=dict)
    inserted_users: list[dict[str, Any]] = field(default_factory=list)
    requests: dict[uuid.UUID, SignupRow] = field(default_factory=dict)
    gucs: list[dict[str, Any]] = field(default_factory=list)
    audits: list[dict[str, Any]] = field(default_factory=list)
    tenants: list[dict[str, Any]] = field(default_factory=list)
    taken: set[str] = field(default_factory=set)
    race: bool = False
    email_race: bool = False
    locked: bool = False
    failures: list[uuid.UUID] = field(default_factory=list)
    handles: dict[uuid.UUID, bytes] = field(default_factory=dict)
    lookups: int = 0
    email_locks: list[str] = field(default_factory=list)
    email_busy: bool = False


def _install(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    @asynccontextmanager
    async def session() -> AsyncIterator[object]:
        yield object()

    async def set_gucs(_: object, **kw: Any) -> None:
        world.gucs.append(kw)

    class Users:
        def __init__(self, _: object) -> None:
            pass

        async def lock_login_email(self, email: str) -> bool:
            world.email_locks.append(email)
            return not world.email_busy

        async def by_email(self, email: str) -> UserRow | None:
            world.lookups += 1
            return world.users.get(email)

        async def begin_auth_attempt(self, _: uuid.UUID) -> AuthState:
            locked_until = NOW.replace(year=2099) if world.locked else None
            return AuthState(0, locked_until)

        async def note_auth_failure(self, user_id: uuid.UUID) -> bool:
            world.failures.append(user_id)
            return False

        async def insert_signup_user(self, **kw: Any) -> bool:
            if world.email_race:  # a concurrent first sign-up took the email
                return False
            world.inserted_users.append(kw)
            return True

        async def is_platform_admin(self, _: uuid.UUID) -> bool:
            return True

    class Requests:
        def __init__(self, _: object) -> None:
            pass

        async def latest_for(self, user_id: uuid.UUID, *, pending_only: bool = False) -> Any:
            rows = [
                r
                for r in world.requests.values()
                if r.user_id == user_id and (not pending_only or r.status == "pending")
            ]
            return max(rows, key=lambda r: r.created_at) if rows else None

        async def insert_pending(self, *, user_id: uuid.UUID, **kw: Any) -> uuid.UUID | None:
            if world.race:
                world.race = False
                raced = _row(user_id=user_id)
                world.requests[raced.id] = raced
                return None
            row = _row(user_id=user_id, **kw)
            world.requests[row.id] = row
            return row.id

        async def lock(self, request_id: uuid.UUID) -> SignupRow | None:
            return world.requests.get(request_id)

        async def set_status_handle(self, request_id: uuid.UUID, digest: bytes) -> bool:
            # the definer's rule: only the caller's own pending request
            row = world.requests.get(request_id)
            caller = next((g["user_id"] for g in reversed(world.gucs) if "user_id" in g), None)
            if row is None or row.status != "pending" or row.user_id != caller:
                return False
            world.handles[request_id] = digest
            return True

        async def by_status_handle(self, digest: bytes) -> Any:
            for request_id, stored in world.handles.items():
                if stored == digest:
                    r = world.requests[request_id]
                    return SignupPollRow(
                        r.status, r.brand_name, r.created_at, r.decided_at, r.reason,
                        r.info_question, r.info_asked_at, r.info_reply, r.info_replied_at,
                    )  # fmt: skip
            return None

        async def handle_user_id(self, digest: bytes) -> uuid.UUID | None:
            for request_id, stored in world.handles.items():
                if stored == digest:
                    return world.requests[request_id].user_id
            return None

        async def ask(self, request_id: uuid.UUID, *, question: str) -> None:
            row = world.requests[request_id]
            assert row.status == "pending" and row.info_question is None
            world.requests[request_id] = replace(row, info_question=question, info_asked_at=NOW)

        async def reply_info(self, digest: bytes, text: str) -> str:
            # the 0033 definer's rule, over the fake rows
            request_id = next((k for k, v in world.handles.items() if v == digest), None)
            if request_id is None:
                return "not_found"
            row = world.requests[request_id]
            if row.status != "pending" or row.info_question is None:
                return "conflict"
            if row.info_reply is not None:
                return "same" if row.info_reply == text else "conflict"
            world.requests[request_id] = replace(row, info_reply=text, info_replied_at=NOW)
            return "replied"

        async def create_tenant(self, **kw: Any) -> None:
            if kw["slug"] in world.taken:
                raise SlugTakenError("slug taken")
            world.tenants.append(kw)

        async def decide(self, request_id: uuid.UUID, **kw: Any) -> None:
            row = world.requests[request_id]
            world.requests[request_id] = replace(
                row,
                status=kw["status"],
                reason=kw["reason"],
                created_tenant_id=kw["created_tenant_id"],
                decided_at=NOW,
            )

    class Audit:
        def __init__(self, _: object) -> None:
            pass

        async def write(self, **kw: Any) -> None:
            world.audits.append(kw)

    monkeypatch.setattr(svc, "identity_session", session)
    monkeypatch.setattr(svc, "set_gucs", set_gucs)
    monkeypatch.setattr(svc, "UserRepository", Users)
    monkeypatch.setattr(svc, "SignupRepository", Requests)
    monkeypatch.setattr(svc, "AuditRepository", Audit)
    monkeypatch.setattr("app.services.auth_events.AuditRepository", Audit)
    monkeypatch.setattr(svc, "hash_password", lambda p: f"hash:{p}")
    monkeypatch.setattr(svc, "verify_password", lambda p, h: h == f"hash:{p}")


async def _signup(**changes: Any) -> svc.SignupAccepted:
    kwargs: dict[str, Any] = {
        "email": "founder@kalakar.example",
        "password": "Brass-Lantern-Path-0123",
        "brand_name": "Kalakar Weaves",
        "owner_name": "Meera Iyer",
        "phone": None,
        "website": None,
        "ip": "203.0.113.7",
    }
    return await svc.signup(**{**kwargs, **changes})


def _user(world: World, *, active: bool = True) -> UserRow:
    user = UserRow(
        uuid.uuid4(), "founder@kalakar.example", "hash:Brass-Lantern-Path-0123", active, None
    )
    world.users[user.email] = user
    return user


async def test_signup_new_email_creates_user_and_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    accepted = await _signup()
    assert accepted.status == "pending"
    [made] = world.inserted_users
    assert made["email"] == "founder@kalakar.example"
    assert made["password_hash"] == "hash:Brass-Lantern-Path-0123"
    assert made["display_name"] == "Meera Iyer"
    assert "is_platform_admin" not in made
    assert world.requests[accepted.request_id].user_id == made["user_id"]
    assert world.gucs[0] == {"login_email": "founder@kalakar.example"}
    assert world.gucs[1] == {"user_id": made["user_id"]}
    [audit] = world.audits
    assert audit["action"] == "signup.requested" and audit["tenant_id"] is None
    assert audit["actor_type"] == "system" and audit["entity_id"] == made["user_id"]


async def test_signup_new_email_race_answers_a_blank_202(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(email_race=True)
    _install(monkeypatch, world)
    accepted = await _signup()
    assert accepted.status == "pending"
    assert not world.requests and not world.audits


async def test_signup_existing_email_wrong_password_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    _user(world)
    accepted = await _signup(password="Not-the-Password-0123")
    assert accepted.status == "pending"
    assert accepted.request_id not in world.requests
    assert not world.requests and not world.inserted_users and not world.audits


async def test_signup_inactive_user_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    _user(world, active=False)
    await _signup()
    assert not world.requests and not world.audits


async def test_signup_existing_user_right_password_new_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    user = _user(world)
    accepted = await _signup()
    [pending] = world.requests.values()
    assert pending.user_id == user.id and accepted.request_id not in world.requests
    assert not world.inserted_users


async def test_signup_while_pending_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    # DPP-1: one pending row, but every answer for an existing email is a fresh random id
    world = World()
    _install(monkeypatch, world)
    user = _user(world)
    first = await _signup()
    second = await _signup(brand_name="Another Name")
    assert first.request_id != second.request_id
    assert len(world.requests) == 1 and len(world.audits) == 1
    [pending] = world.requests.values()
    assert pending.user_id == user.id
    assert first.request_id not in world.requests and second.request_id not in world.requests


async def test_signup_after_rejection_opens_a_new_request(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    user = _user(world)
    old = _row(user_id=user.id, status="rejected", reason="no", decided_at=NOW)
    world.requests[old.id] = old
    accepted = await _signup()
    assert accepted.request_id != old.id and accepted.request_id not in world.requests
    pending = [r for r in world.requests.values() if r.status == "pending"]
    assert len(pending) == 1 and pending[0].user_id == user.id


async def test_signup_pending_race_answers_the_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    # DPP-1: the race still leaves one pending row; the answer is a fresh id, not the winner's
    world = World(race=True)
    _install(monkeypatch, world)
    _user(world)
    accepted = await _signup()
    [pending] = world.requests.values()
    assert pending.status == "pending" and accepted.request_id != pending.id
    assert not world.audits


async def test_policy_runs_before_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.password_policy import PolicyError

    world = World()
    _install(monkeypatch, world)
    _user(world)
    for weak in ("short-1A", "all-lower-case-0123", "Meera-Iyer-0123!", "Founder-Pass-0123"):
        with pytest.raises(PolicyError):
            await _signup(password=weak)
    assert world.lookups == 0 and not world.failures and not world.requests


async def test_signup_existing_email_response_independent_of_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    user = _user(world)
    right = await _signup()
    wrong = await _signup(password="Wrong-but-Valid-0123")
    world.locked = True
    locked = await _signup()
    answers = {right.request_id, wrong.request_id, locked.request_id}
    assert len(answers) == 3
    assert not answers & set(world.requests)
    [pending] = world.requests.values()
    assert pending.user_id == user.id
    assert world.failures == [user.id]  # only the wrong password counted


async def test_signup_status_refusals_none(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    assert await svc.signup_status("nobody@x.example", "whatever-pass") is None
    user = _user(world)
    assert await svc.signup_status(user.email, "wrong-password!!") is None
    assert world.failures == [user.id]
    assert await svc.signup_status(user.email, "Brass-Lantern-Path-0123") is None  # no request
    row = _row(user_id=user.id)
    world.requests[row.id] = row
    read = await svc.signup_status(user.email, "Brass-Lantern-Path-0123")
    assert read is not None and read.row == row
    assert read.status_handle is not None and world.handles[row.id] == svc.status_handle_hash(
        read.status_handle
    )
    world.locked = True
    assert await svc.signup_status(user.email, "Brass-Lantern-Path-0123") is None


def _admin() -> Principal:
    return Principal(uuid.uuid4(), uuid.uuid4(), "owner", "ops@platform.test", "jti")


async def test_approve_creates_trial_tenant_and_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    admin = _admin()
    out = await svc.approve(admin, row.id, trial_days=None)
    [tenant] = world.tenants
    assert tenant["name"] == "Kalakar Weaves" and tenant["slug"] == "kalakar-weaves"
    assert tenant["trial_days"] == svc.DEFAULT_TRIAL_DAYS == 30  # ADR-0029
    assert tenant["owner_id"] == row.user_id and tenant["staff_email"] == admin.email
    assert out.status == "approved" and out.created_tenant_id == tenant["tenant_id"]
    assert {"tenant_id": tenant["tenant_id"]} in world.gucs
    [audit] = world.audits
    assert audit["action"] == "signup.approved" and audit["actor_type"] == "staff"
    assert audit["actor_email"] == admin.email and audit["tenant_id"] == tenant["tenant_id"]


async def test_approve_retries_a_taken_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(taken={"kalakar-weaves"})
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    await svc.approve(_admin(), row.id, trial_days=30)
    [tenant] = world.tenants
    assert re.fullmatch(r"kalakar-weaves-[0-9a-f]{4}", tenant["slug"])
    assert tenant["trial_days"] == 30


async def test_approve_twice_answers_the_same_row(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    first = await svc.approve(_admin(), row.id, trial_days=None)
    second = await svc.approve(_admin(), row.id, trial_days=None)
    assert second == first
    assert len(world.tenants) == 1 and len(world.audits) == 1


async def test_approve_rejected_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row(status="rejected", reason="no", decided_at=NOW)
    world.requests[row.id] = row
    with pytest.raises(ConflictError) as info:
        await svc.approve(_admin(), row.id, trial_days=None)
    assert info.value.code is ErrorCode.INVALID_STATUS_TRANSITION
    assert not world.tenants


async def test_decisions_unknown_id_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, World())
    with pytest.raises(NotFoundError):
        await svc.approve(_admin(), uuid.uuid4(), trial_days=None)
    with pytest.raises(NotFoundError):
        await svc.reject(_admin(), uuid.uuid4(), reason="x")


async def test_reject_stores_reason_and_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    admin = _admin()
    out = await svc.reject(admin, row.id, reason="Could not verify the brand.")
    assert out.status == "rejected" and out.reason == "Could not verify the brand."
    assert out.created_tenant_id is None and not world.tenants
    [audit] = world.audits
    assert audit["action"] == "signup.rejected" and audit["tenant_id"] is None
    assert audit["entity_id"] == row.user_id and audit["reason"] == out.reason
    again = await svc.reject(admin, row.id, reason="another reason")
    assert again.reason == "Could not verify the brand." and len(world.audits) == 1


async def test_reject_approved_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row(status="approved", created_tenant_id=uuid.uuid4(), decided_at=NOW)
    world.requests[row.id] = row
    with pytest.raises(ConflictError):
        await svc.reject(_admin(), row.id, reason="late")


# ---- `user make-admin` ----


def test_cli_make_admin_args() -> None:
    from app.cli import build_parser

    args = build_parser().parse_args(
        ["user", "make-admin", "--email", " Ops@Platform.Test ", "--staff-email", "s@ops.test"]
    )
    assert (args.group, args.command, args.email) == ("user", "make-admin", "ops@platform.test")


@pytest.mark.parametrize(
    "argv",
    [
        ["user", "make-admin", "--email", "no-at-sign", "--staff-email", "s@ops.test"],
        ["user", "make-admin", "--email", "a@b.test"],
        ["user", "make-admin", "--staff-email", "s@ops.test"],
    ],
)
def test_cli_make_admin_bad_args_exit_2(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from app.cli import main

    with pytest.raises(SystemExit) as info:
        main(argv)
    capsys.readouterr()
    assert info.value.code == 2


# ---- revision 0010 ----


def _revision() -> Any:
    path = VERSIONS / "0010_signup_requests.py"
    spec = importlib.util.spec_from_file_location("rev_0010", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0010_chain_and_shape() -> None:
    rev = _revision()
    assert rev.revision == "0010_signup_requests"
    assert rev.down_revision == "0009_analytics_trace"
    ddl = "\n".join((*rev.USERS_UP, *rev.TABLE_UP))
    assert "is_platform_admin boolean NOT NULL DEFAULT false" in ddl
    assert (
        "uq_signup_requests_pending ON public.signup_requests (user_id) WHERE status = 'pending'"
        in ddl
    )
    assert "tenant_id uuid" not in ddl.split("CREATE TABLE public.signup_requests")[1].replace(
        "created_tenant_id uuid", ""
    )
    assert "SECURITY DEFINER" in ddl and "REVOKE ALL ON FUNCTION" in ddl
    assert "REVOKE DELETE, TRUNCATE ON public.signup_requests FROM app_rw" in ddl
    names = [name for _, name, _ in rev.POLICIES]
    assert names == [
        "sr_self_select", "sr_self_insert", "sr_admin", "t_platform", "t_migrator",
        "users_platform_admin",
    ]  # fmt: skip
    readable = rev.SIGNUP_READABLE
    assert "phone" not in readable and "owner_name" not in readable


def test_0021_is_the_single_head() -> None:
    parents = set()
    revisions = set()
    for path in VERSIONS.glob("0*.py"):
        text = path.read_text("utf-8")
        revisions.add(re.search(r'^revision: str = "([^"]+)"', text, re.M).group(1))  # type: ignore[union-attr]
        down = re.search(r'^down_revision: .*= "([^"]+)"', text, re.M)
        if down:
            parents.add(down.group(1))
    # DPP-1 sits on top of 0010, the account purge on top of DPP-1, Google sign-in on top of it,
    # the trusted browsers (ADR-0023) on top of Google sign-in, the PTD table (DW2) on top of them,
    # the image public copies (SI1) on top of the PTD table, team access (SI5) on top of them, the
    # image candidates (SI7) on top of team access, status truth (SI9) on top of that, the `baby`
    # audience (SI8) on top of that, the AI credit state (SI10) on top of those, autonomous
    # resolution (SI11) on top of the AI credit state, the photo role (SI12) on top of it, then
    # the budget indexes (V1 hardening #10), the invitee email flag (#12), and the brief-gap
    # proposals (SI13) on top of that (re-chained from 0023 at the 2026-11-09 merge), and the
    # V1.1 assist tables (SI14) on top of them, the photo read on upload (V1.1) on top, and the
    # sign-up status handle (0031) and the owner self-approval setting (ADR-0031) on top of that,
    # then the wave B/C train: the brand voice (0033), the SKU counters (0034), the variant photo
    # match (0035) and the section locks (0036), then the wave A2 train: the sign-up's one
    # question and reply (0037, client item 2), then the auto-fix setting (0038, client item 20),
    # then the product archive (0039, Chrome pass 2), then the sheet photo links (0040, G2),
    # then the category suggestion flags (0041, client feedback 17 Nov), then the V2
    # listing-health foundation (0042, Week 1 M1-03), then the bulk draft (0045, v2-2), then the
    # Week 1 v1.1 schema (0046), the owner-approved 3.0.0 values (0049, 10 Dec), then the
    # Week 2 schema (0047, the reserved name, chained on 0049), then the Week 3 category requests
    # (0048, the reserved name, chained on 0047), then the Week 3 comparables (0050, the reserved
    # name, chained on 0048), then a rejected fix puts its listing back (0052, chained on 0050),
    # then the Week 4 fee tables (0051, the reserved name, re-parented onto 0052, which shipped
    # first), then the Week 2 product research (0054, chained on 0051; 0053 is not in the chain)
    assert revisions - parents == {"0054_v2_product_research"}


@pytest.mark.parametrize(
    "website",
    [
        "https://acme.test/\x00",
        "https://ac\x00me.test",
        "https://acme.test/\x1b[0m",
        "https://acme.test/\x7f",
    ],
)
def test_signup_website_refuses_control_characters(website: str) -> None:
    # a NUL reached Postgres as a 500 and told an existing account from a new one
    body = {
        "brand_name": "Acme",
        "owner_name": "Owner",
        "email": "owner@acme.test",
        "password": "Brass-Lantern-Path-0123",
        "website": website,
    }
    with pytest.raises(ValidationError):
        SignupCreate.model_validate(body)
    assert SignupCreate.model_validate({**body, "website": "https://acme.test/shop"}).website


# ---- every email queues the same way (review E2E-2 / SEC-2) ----


@pytest.mark.parametrize("known", [True, False])
async def test_signup_and_status_take_the_email_lock(
    monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    world = World()
    _install(monkeypatch, world)
    if known:
        _user(world)
    await _signup()
    await svc.signup_status("founder@kalakar.example", "Brass-Lantern-Path-0123")
    assert world.email_locks == ["founder@kalakar.example"] * 2


@pytest.mark.parametrize("known", [True, False])
async def test_busy_email_lock_writes_nothing(monkeypatch: pytest.MonkeyPatch, known: bool) -> None:
    world = World(email_busy=True)
    _install(monkeypatch, world)
    if known:
        _user(world)
    accepted = await _signup()
    assert accepted.status == "pending" and accepted.request_id not in world.requests
    assert not world.inserted_users and not world.requests and world.lookups == 0
    assert await svc.signup_status("founder@kalakar.example", "Brass-Lantern-Path-0123") is None
    assert world.lookups == 0


# ---- the status handle (ADR-0019 amendment, 11 Nov 2026) ----

HANDLE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def test_new_status_handle_is_32_random_bytes_urlsafe() -> None:
    handles = {svc.new_status_handle() for _ in range(64)}
    assert len(handles) == 64 and all(HANDLE.fullmatch(h) for h in handles)
    digest = svc.status_handle_hash("A" * 43)
    assert len(digest) == 32 and digest != b"A" * 32


def test_poll_request_takes_only_a_well_formed_handle() -> None:
    from app.api.v1.schemas.signup import SignupPollRequest

    SignupPollRequest.model_validate({"status_handle": "a" * 43})
    for bad in ("", "a" * 42, "a" * 44, "+" * 43, "a" * 42 + "="):
        with pytest.raises(ValidationError):
            SignupPollRequest.model_validate({"status_handle": bad})
    with pytest.raises(ValidationError):
        SignupPollRequest.model_validate({"status_handle": "a" * 43, "email": "a@b.test"})


def test_poll_out_names_only_the_allowed_fields() -> None:
    from app.api.v1.schemas.signup import SignupPollOut

    assert set(SignupPollOut.model_fields) == {
        "status", "brand_name", "requested_at", "decided_at", "reason",
        "question", "asked_at", "reply", "replied_at",  # client item 2
    }  # fmt: skip


async def test_new_signup_issues_a_stored_hash_only(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    accepted = await _signup()
    assert HANDLE.fullmatch(accepted.status_handle)
    assert world.handles == {accepted.request_id: svc.status_handle_hash(accepted.status_handle)}
    found = await svc.poll_status(accepted.status_handle)
    assert found is not None and found.status == "pending" and found.brand_name == "Kalakar Weaves"


async def test_blank_answers_carry_a_handle_that_names_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    _user(world)
    wrong = await _signup(password="Wrong-but-Valid-0123")
    assert HANDLE.fullmatch(wrong.status_handle)
    assert world.handles == {} and await svc.poll_status(wrong.status_handle) is None


async def test_existing_user_right_password_handle_names_the_pending_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    _user(world)
    first = await _signup()
    second = await _signup(brand_name="Another Name")
    [pending] = world.requests.values()
    # a re-observation replaces the hash; the older handle names nothing any more
    assert world.handles == {pending.id: svc.status_handle_hash(second.status_handle)}
    assert await svc.poll_status(first.status_handle) is None
    assert (await svc.poll_status(second.status_handle)) is not None


async def test_status_read_of_a_decided_request_issues_no_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    user = _user(world)
    row = _row(user_id=user.id, status="rejected", reason="no", decided_at=NOW)
    world.requests[row.id] = row
    read = await svc.signup_status(user.email, "Brass-Lantern-Path-0123")
    assert read is not None and read.row == row and read.status_handle is None
    assert world.handles == {}


def _poll_app(monkeypatch: pytest.MonkeyPatch, found: Any) -> tuple[TestClient, list[str]]:
    from app.api.v1.routers import signup as router_module

    limited: list[str] = []

    async def fake_limit(_: Any, handle: str) -> None:
        limited.append(handle)

    async def fake_poll(_: str) -> Any:
        return found

    async def no_hit(_: str, __: int) -> int:  # the public per-IP limiter, without Postgres
        return 0

    monkeypatch.setattr("app.services.rate_limit.hit", no_hit)
    monkeypatch.setattr(router_module, "enforce_signup_poll_limit", fake_limit)
    monkeypatch.setattr(svc, "poll_status", fake_poll)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router_module.router, prefix="/api/v1")
    return TestClient(app, raise_server_exceptions=False), limited


def test_poll_route_limits_then_answers_only_allowed_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = SignupPollRow("approved", "Kalakar Weaves", NOW, NOW, "stale text")
    client, limited = _poll_app(monkeypatch, found)
    response = client.post("/api/v1/signup/status/poll", json={"status_handle": "h" * 43})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "status", "brand_name", "requested_at", "decided_at", "reason",
        "question", "asked_at", "reply", "replied_at",
    }  # fmt: skip
    assert body["status"] == "approved" and body["reason"] is None  # a reason only when rejected
    assert limited == ["h" * 43]


def test_poll_route_unknown_handle_is_a_generic_404(monkeypatch: pytest.MonkeyPatch) -> None:
    client, limited = _poll_app(monkeypatch, None)
    one = client.post("/api/v1/signup/status/poll", json={"status_handle": "x" * 43})
    two = client.post("/api/v1/signup/status/poll", json={"status_handle": "y" * 43})
    assert one.status_code == two.status_code == 404
    assert one.json()["error"]["type"] == "NOT_FOUND"
    assert "x" * 43 not in one.text

    def strip(b: dict[str, Any]) -> dict[str, Any]:
        drop = {"error_report", "correlation_id"}
        return {k: v for k, v in b["error"].items() if k not in drop}

    assert strip(one.json()) == strip(two.json())
    assert len(limited) == 2


def test_poll_limit_key_never_holds_the_handle() -> None:
    from app.api import rate_limit

    handle = "z" * 43
    for key in (rate_limit.signup_poll_bucket("203.0.113.7", handle),
                rate_limit.signup_poll_ip_bucket("203.0.113.7")):  # fmt: skip
        assert handle not in key and "203.0.113.7" not in key


def test_redaction_hides_the_handle() -> None:
    from app.core.redaction import redact

    out = redact({"status_handle": "s" * 43, "path": "/x?status_handle=" + "s" * 43})
    assert "s" * 43 not in str(out)


# ---- one question and one reply (client item 2, ADR-0019 amendment) ----

QUESTION = "Which marketplaces do you sell on today?"


@pytest.mark.parametrize(
    ("status", "current", "outcome"),
    [
        ("pending", None, "apply"),
        ("pending", QUESTION, "same"),
        ("pending", "Another question?", "conflict"),
        ("approved", None, "conflict"),
        ("rejected", None, "conflict"),
        ("rejected", QUESTION, "conflict"),
    ],
)
def test_ask_outcome(status: str, current: str | None, outcome: str) -> None:
    assert svc.ask_outcome(status, current, QUESTION) == outcome


def test_ask_and_reply_bodies_are_strict_and_capped() -> None:
    from app.api.v1.schemas.signup import SignupAsk, SignupReplyRequest

    assert SignupAsk.model_validate({"question": QUESTION}).question == QUESTION
    for bad in ({}, {"question": ""}, {"question": "   "}, {"question": "x" * 1001},
                {"question": "a\x00b"}, {"question": QUESTION, "status": "approved"}):  # fmt: skip
        with pytest.raises(ValidationError):
            SignupAsk.model_validate(bad)
    ok = SignupReplyRequest.model_validate({"status_handle": "a" * 43, "reply": "x" * 1000})
    assert len(ok.reply) == 1000
    for bad in (
        {"status_handle": "a" * 43},
        {"status_handle": "a" * 43, "reply": ""},
        {"status_handle": "a" * 43, "reply": "x" * 1001},
        {"status_handle": "a" * 42, "reply": "fine"},
        {"status_handle": "a" * 43, "reply": "fine", "email": "a@b.test"},
    ):
        with pytest.raises(ValidationError):
            SignupReplyRequest.model_validate(bad)


async def test_ask_stores_one_question_and_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    admin = _admin()
    out = await svc.ask(admin, row.id, question=QUESTION)
    assert out.status == "pending" and out.info_question == QUESTION and out.decided_at is None
    [audit] = world.audits
    assert audit["action"] == "signup.info_requested" and audit["actor_type"] == "staff"
    assert audit["entity_id"] == row.user_id and audit["reason"] == QUESTION
    assert audit["tenant_id"] is None and audit["actor_email"] == admin.email
    # the same question again answers the stored row; a different one is a conflict
    assert await svc.ask(admin, row.id, question=QUESTION) == out
    with pytest.raises(ConflictError) as info:
        await svc.ask(admin, row.id, question="Something else?")
    assert info.value.code is ErrorCode.INVALID_STATUS_TRANSITION
    assert len(world.audits) == 1


async def test_ask_a_decided_request_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row(status="rejected", reason="no", decided_at=NOW)
    world.requests[row.id] = row
    with pytest.raises(ConflictError):
        await svc.ask(_admin(), row.id, question=QUESTION)
    with pytest.raises(NotFoundError):
        await svc.ask(_admin(), uuid.uuid4(), question=QUESTION)
    assert not world.audits


async def test_the_question_does_not_block_a_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _install(monkeypatch, world)
    row = _row()
    world.requests[row.id] = row
    await svc.ask(_admin(), row.id, question=QUESTION)
    out = await svc.reject(_admin(), row.id, reason="Could not verify the brand.")
    assert out.status == "rejected"


async def _asked_with_handle(world: World) -> tuple[SignupRow, str]:
    row = _row(info_question=QUESTION, info_asked_at=NOW)
    world.requests[row.id] = row
    handle = svc.new_status_handle()
    world.handles[row.id] = svc.status_handle_hash(handle)
    return row, handle


async def test_reply_stores_once_and_audits_without_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    row, handle = await _asked_with_handle(world)
    text = "Amazon India as Kalakar Weaves."
    out = await svc.reply(handle, text, ip="203.0.113.7")
    assert out is not None and out.status == "pending" and out.info_reply == text
    assert world.requests[row.id].info_reply == text
    [audit] = world.audits
    assert audit["action"] == "signup.info_replied" and audit["actor_type"] == "system"
    assert audit["entity_id"] == row.user_id and audit["tenant_id"] is None
    assert text not in str(audit)
    # the same reply again answers it; a different one is a conflict and writes nothing
    again = await svc.reply(handle, text)
    assert again is not None and again.info_reply == text
    with pytest.raises(ConflictError):
        await svc.reply(handle, "Something else.")
    assert len(world.audits) == 1 and world.requests[row.id].info_reply == text


async def test_reply_needs_an_open_question_and_a_live_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    _install(monkeypatch, world)
    assert await svc.reply(svc.new_status_handle(), "hello") is None
    row = _row()
    world.requests[row.id] = row
    handle = svc.new_status_handle()
    world.handles[row.id] = svc.status_handle_hash(handle)
    with pytest.raises(ConflictError):
        await svc.reply(handle, "No question was asked.")
    world.requests[row.id] = replace(
        row, status="approved", decided_at=NOW, info_question=QUESTION, info_asked_at=NOW
    )
    with pytest.raises(ConflictError):
        await svc.reply(handle, "Too late.")
    assert not world.audits


def _reply_app(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> tuple[TestClient, list[str]]:
    from app.api.v1.routers import signup as router_module

    limited: list[str] = []

    async def fake_limit(_: Any, handle: str) -> None:
        limited.append(handle)

    async def fake_reply(_: str, __: str, *, ip: str | None = None) -> Any:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def no_hit(_: str, __: int) -> int:
        return 0

    monkeypatch.setattr("app.services.rate_limit.hit", no_hit)
    monkeypatch.setattr(router_module, "enforce_signup_reply_limit", fake_limit)
    monkeypatch.setattr(svc, "reply", fake_reply)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router_module.router, prefix="/api/v1")
    return TestClient(app, raise_server_exceptions=False), limited


def test_reply_route_answers_the_poll_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    found = SignupPollRow(
        "pending", "Kalakar Weaves", NOW, None, None, QUESTION, NOW, "Amazon India.", NOW
    )
    client, limited = _reply_app(monkeypatch, found)
    body = {"status_handle": "h" * 43, "reply": "Amazon India."}
    response = client.post("/api/v1/signup/status/reply", json=body)
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["question"] == QUESTION and out["reply"] == "Amazon India."
    assert out["status"] == "pending" and limited == ["h" * 43]


def test_reply_route_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"status_handle": "h" * 43, "reply": "Amazon India."}
    client, _ = _reply_app(monkeypatch, None)
    gone = client.post("/api/v1/signup/status/reply", json=body)
    assert gone.status_code == 404 and gone.json()["error"]["type"] == "NOT_FOUND"
    client, _ = _reply_app(monkeypatch, svc._conflict())
    crossed = client.post("/api/v1/signup/status/reply", json=body)
    assert crossed.status_code == 409
    assert crossed.json()["error"]["type"] == "INVALID_STATUS_TRANSITION"
    assert "h" * 43 not in gone.text + crossed.text


def test_poll_route_shows_the_question_only_while_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = SignupPollRow("pending", "Kalakar Weaves", NOW, None, None, QUESTION, NOW, None, None)
    client, _ = _poll_app(monkeypatch, pending)
    out = client.post("/api/v1/signup/status/poll", json={"status_handle": "h" * 43}).json()
    assert out["question"] == QUESTION and out["reply"] is None
    decided = replace(
        pending, status="approved", decided_at=NOW, info_reply="x", info_replied_at=NOW
    )
    client, _ = _poll_app(monkeypatch, decided)
    out = client.post("/api/v1/signup/status/poll", json={"status_handle": "h" * 43}).json()
    assert out["question"] is None and out["reply"] is None and out["asked_at"] is None


def test_reply_limit_keys_never_hold_the_handle() -> None:
    from app.api import rate_limit

    handle = "z" * 43
    for key in (rate_limit.signup_reply_bucket("203.0.113.7", handle),
                rate_limit.signup_reply_ip_bucket("203.0.113.7")):  # fmt: skip
        assert handle not in key and "203.0.113.7" not in key
    assert rate_limit.signup_reply_bucket("203.0.113.7", handle) != rate_limit.signup_poll_bucket(
        "203.0.113.7", handle
    )
