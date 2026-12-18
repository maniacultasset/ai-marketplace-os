"""`auth.switch_tenant` needs the caller's own session to be live, without a database: the
caller's family (`sid` under `all`, else the refresh row its `jti` names) must hold a refresh row
that is not revoked, or the switch is `no_session` (401) and mints nothing. The DB proofs are in
tests/integration/test_auth_switch_live_session.py."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from app.core.rbac import Principal
from app.repositories.identity import FamilyDevice
from app.services import auth
from mkos_schemas.auth import JWTClaims

EMAIL = "operator@acme.test"


@dataclass
class Fake:
    user: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant: uuid.UUID = field(default_factory=uuid.uuid4)
    target: uuid.UUID = field(default_factory=uuid.uuid4)
    enforcing: bool = False
    # refresh rows: id -> (tenant, user, family, revoked)
    rows: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID, uuid.UUID, bool]] = field(
        default_factory=dict
    )
    gucs: list[dict[str, Any]] = field(default_factory=list)
    lookups: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = field(default_factory=list)
    probed: int = 0
    issued: list[dict[str, Any]] = field(default_factory=list)

    def row(
        self, *, family: uuid.UUID | None = None, revoked: bool = False, **kw: Any
    ) -> uuid.UUID:
        row_id = uuid.uuid4()
        self.rows[row_id] = (
            kw.get("tenant", self.tenant),
            kw.get("user", self.user),
            family or uuid.uuid4(),
            revoked,
        )
        return row_id

    def family(self, row_id: uuid.UUID) -> uuid.UUID:
        return self.rows[row_id][2]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    f = Fake()

    @asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield object()

    async def set_gucs(_: Any, **kw: Any) -> None:
        f.gucs.append(kw)

    class Tokens:
        def __init__(self, _: Any) -> None:
            pass

        async def family_of_row(
            self, tenant_id: uuid.UUID, row_id: uuid.UUID, user_id: uuid.UUID
        ) -> uuid.UUID | None:
            found = f.rows.get(row_id)
            if found is None or found[:2] != (tenant_id, user_id):
                return None
            return found[2]

        async def family_device(
            self, tenant_id: uuid.UUID, family_id: uuid.UUID, user_id: uuid.UUID
        ) -> FamilyDevice | None:
            f.lookups.append((tenant_id, family_id, user_id))
            live = [
                r for r in f.rows.values() if r[:3] == (tenant_id, user_id, family_id) and not r[3]
            ]
            return FamilyDevice(None, None) if live else None

    class Member:
        role = "reviewer"
        email = EMAIL

    class Memberships:
        def __init__(self, _: Any) -> None:
            pass

        async def probe(self, tenant_id: uuid.UUID, user_id: uuid.UUID) -> Any:
            f.probed += 1
            return Member() if tenant_id == f.target else None

        async def touch_last_used(self, *_: Any) -> None:
            return None

        async def list_active_for_user(self, _: uuid.UUID) -> list[Any]:
            return []

    class Audit:
        def __init__(self, _: Any) -> None:
            pass

        async def write(self, **_: Any) -> None:
            return None

    async def issue(_: Any, **kw: Any) -> tuple[str, str, uuid.UUID]:
        f.issued.append(kw)
        return "access", "refresh", uuid.uuid4()

    async def renewal_allowed(*_: Any) -> bool:
        return True

    monkeypatch.setattr(auth, "identity_session", session)
    monkeypatch.setattr(auth, "set_gucs", set_gucs)
    monkeypatch.setattr(auth, "RefreshTokenRepository", Tokens)
    monkeypatch.setattr(auth, "MembershipRepository", Memberships)
    monkeypatch.setattr(auth, "AuditRepository", Audit)
    monkeypatch.setattr(auth, "_issue", issue)
    monkeypatch.setattr(auth, "_renewal_allowed", renewal_allowed)
    monkeypatch.setattr(auth, "_enforcing", lambda: f.enforcing)
    monkeypatch.setattr(auth, "_access_ttl", lambda: 1800)
    return f


def _claims(f: Fake, *, jti: str, sid: uuid.UUID | None = None) -> JWTClaims:
    now = int(time.time())
    return JWTClaims(
        sub=f.user,
        tid=f.tenant,
        roles=["operator"],
        email=EMAIL,
        typ="access",
        jti=jti,
        iss="http://localhost:8000",
        aud="ai-marketplace-os",
        iat=now,
        exp=now + 600,
        sid=sid,
        amr=["pwd", "otp"] if sid is not None else None,
        mfa_at=now if sid is not None else None,
    )


async def _switch(f: Fake, claims: JWTClaims) -> auth.TokenPair | auth.Refusal | None:
    principal = Principal(f.user, f.tenant, "operator", EMAIL, claims.jti)
    return await auth.switch_tenant(principal, f.target, claims, ip=None, user_agent=None)


def _refused(found: object) -> bool:
    return isinstance(found, auth.Refusal) and found.kind == "no_session"


async def test_live_sid_family_switches(fake: Fake) -> None:
    fake.enforcing = True
    row = fake.row()
    found = await _switch(fake, _claims(fake, jti=str(row), sid=fake.family(row)))
    assert isinstance(found, auth.TokenPair)
    assert len(fake.issued) == 1 and fake.issued[0]["tenant_id"] == fake.target
    # the live check reads under the caller's own tenant GUC
    assert fake.gucs[0] == {"user_id": fake.user, "tenant_id": fake.tenant}
    assert fake.lookups == [(fake.tenant, fake.family(row), fake.user)]


async def test_revoked_sid_family_refused(fake: Fake) -> None:
    fake.enforcing = True
    row = fake.row(revoked=True)
    found = await _switch(fake, _claims(fake, jti=str(row), sid=fake.family(row)))
    assert _refused(found)
    assert fake.issued == [] and fake.probed == 0


async def test_unknown_sid_family_refused(fake: Fake) -> None:
    fake.enforcing = True
    assert _refused(await _switch(fake, _claims(fake, jti=str(uuid.uuid4()), sid=uuid.uuid4())))
    assert fake.issued == []


async def test_mfa_off_jti_naming_a_live_row_switches(fake: Fake) -> None:
    row = fake.row()
    assert isinstance(await _switch(fake, _claims(fake, jti=str(row))), auth.TokenPair)
    assert fake.issued[0]["device_id"] is None


async def test_mfa_off_rotated_row_in_a_live_family_switches(fake: Fake) -> None:
    # a refresh rotates: the access token's own row is revoked, its family lives on
    old = fake.row(revoked=True)
    fake.row(family=fake.family(old))
    assert isinstance(await _switch(fake, _claims(fake, jti=str(old))), auth.TokenPair)


async def test_mfa_off_jti_naming_a_revoked_family_refused(fake: Fake) -> None:
    row = fake.row(revoked=True)
    assert _refused(await _switch(fake, _claims(fake, jti=str(row))))
    assert fake.issued == [] and fake.probed == 0


async def test_mfa_off_jti_naming_another_users_row_refused(fake: Fake) -> None:
    row = fake.row(user=uuid.uuid4())
    assert _refused(await _switch(fake, _claims(fake, jti=str(row))))
    assert fake.lookups == [] and fake.issued == []


async def test_mfa_off_jti_naming_another_tenants_row_refused(fake: Fake) -> None:
    row = fake.row(tenant=uuid.uuid4())
    assert _refused(await _switch(fake, _claims(fake, jti=str(row))))
    assert fake.issued == []


@pytest.mark.parametrize("jti", ["not-a-uuid", "0b1c2d3e-0000-4000-8000-00000000f001"])
async def test_jti_naming_no_row_refused(fake: Fake, jti: str) -> None:
    assert _refused(await _switch(fake, _claims(fake, jti=jti)))
    assert fake.issued == []


async def test_live_session_non_member_still_404(fake: Fake) -> None:
    row = fake.row()
    principal = Principal(fake.user, fake.tenant, "operator", EMAIL, str(row))
    found = await auth.switch_tenant(
        principal, uuid.uuid4(), _claims(fake, jti=str(row)), ip=None, user_agent=None
    )
    assert found is None and fake.probed == 1 and fake.issued == []


def test_refusal_maps_to_401() -> None:
    from app.api.v1.routers.auth import _refused as route_refused

    assert route_refused(auth.Refusal("no_session")).status == 401
