"""Authentication (BACKEND-ARCHITECTURE.md §9.2; DATABASE.md:306-312; CODE-PLAN S10 Q10), with the
DPP-1 MFA, lockout and password policy (ADR-0021).

`probe_principal` turns verified access claims into the `Principal`: one membership probe inside
the token's tenant, and the role from the row (a demoted user's old token carries the old role).

DPP-1 rules every sign-in path here follows:

- **One shared `_sign_in()`** decides what the sign-in needs next (`sign_in_policy.next_step`):
  tokens, or a challenge for a code, an enrolment or a password change.
- **The per-user gate.** Every path that verifies a password or a code resolves the user, sets
  `app.user_id`, then calls `UserRepository.begin_auth_attempt` before any verify. The row lock
  serialises that user's attempts until commit, so the lock check, the verify and the counter
  write never interleave across parallel requests. A lock wait past 5 s is `AUTH_BUSY`: nothing
  is verified or counted, and the caller answers its usual refusal. The public password paths
  first take a per-email advisory lock (`lock_login_email`), so an unknown email queues exactly
  like a known one and parallel timing does not reveal which emails have accounts.
- **Commit before refusing.** A service returns a result value (None, a `Refusal`, or the
  success payload) and never raises a refusal inside its `identity_session()` block, which rolls
  back on any exception and would undo the counter and the challenge's attempt. The route raises
  the 401/422 after the block has committed.
- **Lockout.** A locked account refuses on every path whatever the input; the public password
  routes still run their one argon2 verify for timing parity and ignore its result. The counter
  clears only after a full sign-in (or a staff unlock).
- **Google sign-in (ADR-0020)** ends in the same `_sign_in()`: Google is a first factor (`fed`,
  kept on the challenge only), never a second one, so under `MFA_ENFORCEMENT=all` a Google
  sign-in always asks for the Kuinn code (or enrolment) and a token's `amr` lists only Kuinn's own
  factors. Linking a Google account to an existing user waits on the challenge
  (`link_google_sub`) and happens only when that password sign-in finishes.
- **Trusted browsers (ADR-0023).** After a correct TOTP code a user may trust the browser
  (`trust_device`). Its token, sent with the next password or Google sign-in, stands in for the
  code only when the code is the last thing missing; it is looked at only after the first factor
  passed, and swapped for a new one on each use. A trusted sign-in mints no new `amr` value: the
  first factor proven now plus `otp`, with `mfa_at` = when the code that created the trust was
  entered, and never less than 30 minutes and 1 second ago, so a step-up always asks for a real
  code. Its 7-day renewal counts from that sign-in
  (`refresh_tokens.device_auth_at`) and only while the browser stays trusted.
- **A platform admin's Google sign-in** (ADR-0020 amendment, owner decision 11 Nov 2026) always
  enters the Kuinn code (or enrols first): no trusted browser is read, offered or created on it
  (`sign_in_policy.admin_by_google`).
"""

from __future__ import annotations

import ipaddress
import secrets
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any, Final, Literal
from uuid import UUID

from mkos_schemas.auth import AuthMethod, JWTClaims

from app.core import password_policy
from app.core.config import get_settings
from app.core.passwords import hash_password, off_loop, verify_password
from app.core.rbac import Principal
from app.core.security import InvalidToken, decode, encode, issue_claims, token_hash
from app.repositories.ai_credit import AiCreditRepository
from app.repositories.identity import (
    AUTH_BUSY,
    AuditRepository,
    AuthBusy,
    AuthState,
    MembershipRepository,
    MembershipRow,
    RefreshTokenRepository,
    UserRepository,
    UserRow,
)
from app.repositories.mfa import (
    ChallengeRepository,
    ChallengeRow,
    MfaFactorRepository,
    PasswordHistoryRepository,
    RecoveryCodeRepository,
)
from app.repositories.tenants import TenantProfileRepository
from app.repositories.transactions import identity_session, set_gucs, unit_of_work
from app.repositories.trusted_devices import TrustedDeviceRepository, TrustedDeviceRow
from app.services import auth_events, mfa
from app.services import trusted_devices as trusted
from app.services.ai_credit import credit_refusal
from app.services.sign_in_policy import (
    STEP_UP_MAX_AGE_SECONDS,
    SignInFacts,
    Step,
    admin_by_google,
    first_factor_of,
    in_grace,
    is_locked,
    must_persist_noncompliance,
    next_step,
    refresh_allowed,
    step_up_fresh,
    trust_days,
    trust_usable,
)


async def probe_principal(claims: JWTClaims) -> Principal | None:
    """The caller, or None when the membership is inactive, the user inactive or the tenant
    neither `trial` nor `active`."""
    async with unit_of_work(claims.tid, user_id=claims.sub) as session:
        row = await MembershipRepository(session).probe(claims.tid, claims.sub)
    if row is None:
        return None
    return Principal(
        user_id=row.user_id,
        tenant_id=row.tenant_id,
        role=row.role,  # type: ignore[arg-type]
        email=row.email,
        jti=claims.jti,
    )


# ---- shared pieces ----

USER_AGENT_MAX: Final = 512
METHOD_ORDER: Final = ("pwd", "otp", "rc")
# ADR-0023: a trusted sign-in's `mfa_at` is at least this old, so it never passes a step-up
_STEP_UP_STALE: Final = timedelta(seconds=STEP_UP_MAX_AGE_SECONDS + 1)
PURPOSE_FOR: Final[dict[str, mfa.Purpose]] = {
    "mfa_required": "login",
    "mfa_enrollment_required": "enroll",
    "password_change_required": "password_change",
}


@dataclass(frozen=True, slots=True)
class Membership:
    tenant_id: UUID
    tenant_name: str
    role: str


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int
    memberships: list[Membership]


@dataclass(frozen=True, slots=True)
class SignInResult:
    """What a sign-in step answers: tokens (`signed_in`) or the next challenge."""

    status: Step
    tokens: TokenPair | None = None
    challenge_token: str | None = field(default=None, repr=False)
    challenge_expires_in: int | None = None
    mfa_grace_until: datetime | None = None
    # ADR-0023: a new or rotated trusted-browser token (with `signed_in` only)
    device_token: str | None = field(default=None, repr=False)
    device_expires_at: datetime | None = None
    # ADR-0023: a token was sent, the first factor passed, and no live browser matched
    device_token_invalid: bool | None = None
    # ADR-0023: the trust length to offer at the code step (7 for an admin, else 30)
    device_trust_days: int | None = None


RefusalKind = Literal[
    "busy",
    "locked",
    "wrong_password",
    "wrong_code",
    "password_required",
    "step_up_required",
    "enrollment_required",
    "no_session",
    "too_young",
    "policy",
    "reused",
    "reauth_required",
    "not_found",
    "tenant_suspended",  # SI10: a verified sign-in whose only brands are suspended (403)
]


@dataclass(frozen=True, slots=True)
class Refusal:
    """A refusal the route turns into its status (401, 403 or 422) after the session closed.
    `breaches` carries the broken password rules for a `policy` refusal."""

    kind: RefusalKind
    breaches: list[password_policy.Breach] = field(default_factory=list)


@cache
def dummy_hash() -> str:
    """A real argon2id hash of a random secret: an unknown email still costs one verify."""
    return hash_password(secrets.token_urlsafe(32))


def inet(ip: str | None) -> str | None:
    """The address for an `inet` column, or None when the limiter's value is not an IP."""
    if ip is None:
        return None
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None


def _agent(user_agent: str | None) -> str | None:
    return user_agent[:USER_AGENT_MAX] if user_agent else None


def _now() -> datetime:
    return datetime.now(UTC)


def enforcing() -> bool:
    """`MFA_ENFORCEMENT=all` (the SI5 reset links exist only then)."""
    return get_settings().mfa_enforcement == "all"


_enforcing = enforcing


def _ordered(methods: set[str] | frozenset[str]) -> list[AuthMethod]:
    """The token's `amr`: Kuinn's own factors only (`fed` is dropped, ADR-0020)."""
    return [m for m in METHOD_ORDER if m in methods]


def _challenge_amr(methods: frozenset[str]) -> list[str]:
    """A challenge's methods: may also hold `fed` (Google began the sign-in); a token never."""
    return [m for m in mfa.CHALLENGE_METHOD_ORDER if m in methods]


def _unix(moment: datetime | None) -> int | None:
    return None if moment is None else int(moment.timestamp())


def _from_unix(moment: int | None) -> datetime | None:
    return None if moment is None else datetime.fromtimestamp(moment, UTC)


async def _issue(
    session: Any,
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: str,
    email: str,
    family_id: UUID,
    ip: str | None,
    user_agent: str | None,
    amr: list[AuthMethod] | None = None,
    mfa_at: datetime | None = None,
    device_id: UUID | None = None,
    device_auth_at: datetime | None = None,
) -> tuple[str, str, UUID]:
    """A signed access + refresh pair for one tenant, the refresh row stored by hash with the
    session proof (`amr`, `mfa_at`). The tokens carry `amr`, `mfa_at` and `sid` (the family)
    only under `MFA_ENFORCEMENT=all`: with MFA off they keep today's ten claims. The access
    token's `jti` is the refresh row's id, so a token with no `sid` still names its own family
    (`_caller_family`). The caller has set `app.tenant_id` = `tenant_id` and `app.user_id` =
    `user_id` (Q10)."""
    claim_extra: dict[str, Any] = {}
    if _enforcing():
        claim_extra = {"amr": amr or ["pwd"], "mfa_at": _unix(mfa_at), "sid": family_id}
    row_id = uuid.uuid4()
    # the access jti must stay the refresh row id: `_caller_family` finds the caller's own
    # session through it when the tokens carry no `sid` (MFA off)
    access = issue_claims(sub=user_id, tid=tenant_id, role=role, email=email, typ="access", jti=str(row_id), **claim_extra)  # type: ignore[arg-type]
    refresh_claims = issue_claims(sub=user_id, tid=tenant_id, role=role, email=email, typ="refresh", **claim_extra)  # type: ignore[arg-type]
    raw_refresh = encode(refresh_claims)
    await RefreshTokenRepository(session).insert(
        row_id=row_id,
        tenant_id=tenant_id,
        user_id=user_id,
        family_id=family_id,
        token_hash=token_hash(raw_refresh),
        expires_at=datetime.fromtimestamp(refresh_claims.exp, UTC),
        ip=inet(ip),
        user_agent=_agent(user_agent),
        amr=list(amr) if amr else None,
        mfa_at=mfa_at,
        device_id=device_id,
        device_auth_at=device_auth_at,
    )
    return encode(access), raw_refresh, row_id


def _access_ttl() -> int:
    return get_settings().access_token_ttl_minutes * 60


def _membership(row: MembershipRow) -> Membership:
    return Membership(row.tenant_id, row.tenant_name, row.role)


async def _gate(session: Any, user_id: UUID, *, ip: str | None) -> AuthState | AuthBusy | None:
    """`app.user_id` = the user, then the row-locked lockout state (the per-user gate)."""
    await set_gucs(session, user_id=user_id)
    state = await UserRepository(session).begin_auth_attempt(user_id)
    if state is AUTH_BUSY:
        auth_events.log_event(
            "auth.attempt_busy", user_id=user_id, tenant_id=None, ip=inet(ip), warning=True
        )
    return state


def _locked(state: AuthState | AuthBusy | None) -> bool:
    return isinstance(state, AuthState) and is_locked(state.locked_until, _now())


async def _count_failure(
    session: Any, user_id: UUID, *, ip: str | None, action: str, tenant_id: UUID | None = None
) -> None:
    """One failed password or code: the counter, the event, and `auth.locked` when it locks."""
    locked_now = await UserRepository(session).note_auth_failure(user_id)
    await auth_events.record(
        session, action=action, user_id=user_id, tenant_id=tenant_id, ip=inet(ip)
    )
    if locked_now:
        await auth_events.record(
            session, action="auth.locked", user_id=user_id, tenant_id=tenant_id, ip=inet(ip)
        )


def _facts(
    user: UserRow,
    *,
    has_factor: bool,
    memberships: list[MembershipRow],
    compliant: bool | None,
    proven: frozenset[str] = frozenset({"pwd"}),
    linking: bool = False,
) -> SignInFacts:
    settings = get_settings()
    return SignInFacts(
        enforcement=settings.mfa_enforcement,
        grace_until=settings.mfa_grace_until,
        now=_now(),
        is_platform_admin=user.is_platform_admin,
        is_active=user.is_active,
        has_live_membership=bool(memberships),
        has_active_factor=has_factor,
        first_login=user.last_login_at is None,
        password_changed_at=user.password_changed_at or _now(),
        password_must_change=user.password_must_change,
        password_compliant=compliant,
        has_password=user.hashed_password is not None,
        first_factor=first_factor_of(proven),
        linking=linking,
    )


async def _sign_in(
    session: Any,
    user: UserRow,
    *,
    memberships: list[MembershipRow],
    proven: frozenset[str],
    mfa_at: datetime | None,
    compliant: bool | None,
    ip: str | None,
    user_agent: str | None,
    link_sub: str | None = None,
    device: trusted.Lookup | None = None,
    trust: bool = False,
) -> SignInResult | None:
    """The one place a sign-in ends, for a password and for Google alike: None for an inactive
    user or no live membership; a challenge for the next step; or tokens for the most recently
    used live tenant, which clears the lockout counter. `app.user_id` is set. `link_sub` (a
    Google account proven in this browser) rides on every challenge of a password sign-in and is
    linked only when the sign-in ends with tokens (ADR-0020).

    ADR-0023: `device` is what the browser's trusted-browser tokens matched; its live browser
    stands in for the code only when `trust_usable` (else it is left alone, not rotated).
    `trust` asks to trust this browser after a TOTP code proven in this sign-in: at tokens, or
    carried on the password-change challenge."""
    has_factor = await MfaFactorRepository(session).has_active(user.id)
    facts = _facts(
        user,
        has_factor=has_factor,
        memberships=memberships,
        compliant=compliant,
        proven=proven,
        linking=link_sub is not None,
    )
    step = next_step(facts, proven=proven)
    if step is None:
        return None
    live: TrustedDeviceRow | None = device.device if device is not None else None
    use_device = live is not None and step == "mfa_required" and trust_usable(facts, proven=proven)
    if use_device:
        step = "signed_in"
    # ADR-0020 amendment: an admin's Google sign-in never earns a trusted browser either
    strict = admin_by_google(facts)
    trust = trust and _enforcing() and "otp" in proven and mfa_at is not None and not strict
    invalid = True if device is not None and device.invalid else None
    grace = facts.grace_until if in_grace(facts) else None
    if step != "signed_in":
        offer = step in ("mfa_required", "mfa_enrollment_required") and _enforcing() and not strict
        raw, ttl = await mfa.new_challenge(
            session,
            user_id=user.id,
            purpose=PURPOSE_FOR[step],
            amr=_challenge_amr(proven),
            ip=inet(ip),
            user_agent=_agent(user_agent),
            mfa_at=mfa_at,
            link_google_sub=link_sub,
            trust_device=trust,
        )
        return SignInResult(
            step,
            challenge_token=raw,
            challenge_expires_in=ttl,
            mfa_grace_until=grace,
            device_token_invalid=invalid,
            device_trust_days=(
                trust_days(is_platform_admin=user.is_platform_admin) if offer else None
            ),
        )
    amr = _ordered(proven | {"otp"}) if use_device else _ordered(proven)
    if _enforcing() and not amr:
        # a Google sign-in under `all` always proves a Kuinn code first (no grace for `fed`)
        raise RuntimeError("a sign-in under MFA_ENFORCEMENT=all ended with no Kuinn factor")
    users = UserRepository(session)
    await users.clear_auth_failures(user.id)
    chosen = memberships[0]
    await set_gucs(session, tenant_id=chosen.tenant_id)
    await MembershipRepository(session).touch_last_used(chosen.tenant_id, user.id)
    await users.touch_login(user.id)
    if link_sub is not None:
        await _link_google(session, user.id, link_sub, tenant_id=chosen.tenant_id, ip=ip)
    device_id: UUID | None = None
    device_auth_at: datetime | None = None
    device_token: str | None = None
    device_expires_at: datetime | None = None
    if use_device and live is not None:
        rotated = await trusted.rotate(session, live)
        # the code that created the trust, never this sign-in, is the session's code time, and
        # never one a step-up counts as fresh: a step-up always asks this session for a code
        signed_at = _now()
        mfa_at = min(rotated.trusted_at, signed_at - _STEP_UP_STALE)
        device_id, device_auth_at = rotated.device_id, signed_at
        device_token, device_expires_at = rotated.token, rotated.expires_at
    elif trust and mfa_at is not None:
        created = await trusted.trust(
            session,
            user.id,
            is_platform_admin=user.is_platform_admin,
            code_at=mfa_at,
            agent=user_agent,
            ip=inet(ip),
            tenant_id=chosen.tenant_id,
        )
        # the code session itself is marked as this browser's (mfa_at == device_auth_at keeps
        # the ordinary 7-day rule), so the device list can show "this browser"
        device_id, device_auth_at = created.device_id, mfa_at
        device_token, device_expires_at = created.token, created.expires_at
    access, refresh_token, _ = await _issue(
        session,
        user_id=user.id,
        tenant_id=chosen.tenant_id,
        role=chosen.role,
        email=user.email,
        family_id=uuid.uuid4(),
        ip=ip,
        user_agent=user_agent,
        amr=amr or None,
        mfa_at=mfa_at,
        device_id=device_id,
        device_auth_at=device_auth_at,
    )
    reason = "google" if facts.first_factor == "fed" else None
    if use_device:
        reason = "google_trusted_device" if facts.first_factor == "fed" else "trusted_device"
    await auth_events.record(
        session,
        action="auth.login",
        user_id=user.id,
        tenant_id=chosen.tenant_id,
        ip=inet(ip),
        reason=reason,
    )
    pair = TokenPair(access, refresh_token, _access_ttl(), [_membership(m) for m in memberships])
    return SignInResult(
        "signed_in",
        tokens=pair,
        mfa_grace_until=grace,
        device_token=device_token,
        device_expires_at=device_expires_at,
        device_token_invalid=invalid if not use_device else None,
    )


async def _link_google(
    session: Any, user_id: UUID, sub: str, *, tenant_id: UUID, ip: str | None
) -> None:
    """Link the Google account proven in this browser, now that the user's own password (and
    code, under `all`) passed. A refused link (taken meanwhile, an admin) leaves the sign-in
    alone and logs a warning; the definer function is the only writer (0012)."""
    if await UserRepository(session).link_google_sub(user_id, sub):
        await auth_events.record(
            session, action="auth.google_linked", user_id=user_id, tenant_id=tenant_id, ip=inet(ip)
        )
    else:
        auth_events.log_event(
            "auth.google_link_refused", user_id=user_id, tenant_id=tenant_id, ip=inet(ip),
            warning=True,
        )  # fmt: skip


async def _login_failed(session: Any, user_id: UUID | None, reason: str, ip: str | None) -> None:
    await auth_events.record(
        session,
        action="auth.login_failed",
        user_id=user_id,
        tenant_id=None,
        ip=inet(ip),
        reason=reason,
        actor_type="system",
    )


# ---- login (CODE-PLAN S10 C8; DATABASE.md:308 GUC order; DPP-1 password step) ----


async def login(
    email: str,
    password: str,
    *,
    ip: str | None,
    user_agent: str | None,
    link_sub: str | None = None,
    device_token: str | None = None,
) -> SignInResult | Refusal | None:
    """Email + password in; tokens or the next challenge out, or None for the one 401 (an
    unknown email, a wrong password, a locked account, an inactive user and no live membership
    look the same: one argon2 verify each). SI10: after a verified password, a user whose only
    active memberships are in suspended brands gets `Refusal("tenant_suspended")` (403), never
    counted as a guess. A failure writes `auth.login_failed` and commits
    before the caller answers 401 (Q10 (4)). `link_sub` (ADR-0020, the Google link step) links
    that Google account when this sign-in finishes; it never gets the grace period.
    `device_token` (ADR-0023) is read only after the password passed, and never while linking."""
    async with identity_session() as session:
        await set_gucs(session, login_email=email)
        users = UserRepository(session)
        if not await users.lock_login_email(email):  # every email queues the same way
            await off_loop(verify_password, password, dummy_hash())
            await _login_failed(session, None, "busy", ip)
            return None
        user = await users.by_email(email)
        state: AuthState | AuthBusy | None = None
        if user is not None:
            state = await _gate(session, user.id, ip=ip)
        stored = user.hashed_password if user is not None and user.hashed_password else None
        verified = await off_loop(verify_password, password, stored or dummy_hash())
        if user is None or state is None:
            await _login_failed(session, None if user is None else user.id, "unknown_email", ip)
            return None
        if isinstance(state, AuthBusy):
            await _login_failed(session, user.id, "busy", ip)
            return None
        if is_locked(state.locked_until, _now()):
            await _login_failed(session, user.id, "locked", ip)
            return None
        if not verified or stored is None:
            await _login_failed(session, user.id, "wrong_password", ip)
            if await users.note_auth_failure(user.id):
                await auth_events.record(
                    session, action="auth.locked", user_id=user.id, tenant_id=None, ip=inet(ip)
                )
            return None
        if not user.is_active:
            await _login_failed(session, user.id, "inactive_user", ip)
            return None
        members = MembershipRepository(session)
        memberships = await members.list_active_for_user(user.id)
        if not memberships:
            if await members.has_suspended(user.id):
                await _login_failed(session, user.id, "tenant_suspended", ip)
                return Refusal("tenant_suspended")
            await _login_failed(session, user.id, "no_active_membership", ip)
            return None
        compliant = not password_policy.check(
            password, email=user.email, display_name=user.display_name
        )
        has_factor = await MfaFactorRepository(session).has_active(user.id)
        facts = _facts(
            user,
            has_factor=has_factor,
            memberships=memberships,
            compliant=compliant,
            linking=link_sub is not None,
        )
        if must_persist_noncompliance(facts):
            await users.set_must_change(user.id)
            user = replace(user, password_must_change=True)
        device = None
        if device_token is not None and link_sub is None and _enforcing():
            device = await trusted.lookup(session, user.id, [device_token], ip=inet(ip), now=_now())
        result = await _sign_in(
            session,
            user,
            memberships=memberships,
            proven=frozenset({"pwd"}),
            mfa_at=None,
            compliant=compliant,
            ip=ip,
            user_agent=user_agent,
            link_sub=link_sub,
            device=device,
        )
        if result is None:  # pragma: no cover - active and member were checked above
            await _login_failed(session, user.id, "no_active_membership", ip)
    return result


# ---- Google sign-in's first step (ADR-0020) ----


async def sign_in_with_google(
    session: Any,
    user: UserRow,
    *,
    ip: str | None,
    user_agent: str | None,
    device_tokens: list[str] | None = None,
) -> SignInResult | Refusal | None:
    """A Google identity already linked to `user` (the caller resolved and decided it, and set
    `app.user_id`): the per-user gate, then the shared `_sign_in()` with `fed` as the only
    proven method, so under `all` the next step is always the Kuinn code or the enrolment. A
    locked or busy account is a `Refusal` (nothing counted: a Google sign-in is not a guess at a
    Kuinn secret); None for an inactive user or no live membership. `device_tokens` (ADR-0023)
    are every trusted-browser token the browser holds: only this user's can match, and a match
    stands in for the code only (Google still never does); never for a platform admin, who always
    enters the code after Google (ADR-0020 amendment, 11 Nov 2026)."""
    state = await _gate(session, user.id, ip=ip)
    if isinstance(state, AuthBusy):
        return Refusal("busy")
    if state is None:
        return None
    if is_locked(state.locked_until, _now()):
        return Refusal("locked")
    members = MembershipRepository(session)
    memberships = await members.list_active_for_user(user.id)
    if not memberships and user.is_active and await members.has_suspended(user.id):
        return Refusal("tenant_suspended")
    device = None
    if (
        device_tokens
        and _enforcing()
        and user.is_active
        and memberships
        and not user.is_platform_admin
    ):
        device = await trusted.lookup(session, user.id, device_tokens, ip=inet(ip), now=_now())
    return await _sign_in(
        session,
        user,
        memberships=memberships,
        proven=frozenset({"fed"}),
        mfa_at=None,
        compliant=None,
        ip=ip,
        user_agent=user_agent,
        device=device,
    )


# ---- the challenge steps (DPP-1: /auth/login/mfa, /auth/login/mfa/{enroll,confirm},
# /auth/password/expired) ----


@dataclass(frozen=True, slots=True)
class _Opened:
    user: UserRow
    challenge: ChallengeRow
    memberships: list[MembershipRow]


async def _open_challenge(
    session: Any, raw_token: str, purpose: mfa.Purpose, *, ip: str | None
) -> _Opened | None:
    """The challenge named by `raw_token`, for `purpose`, with the user gate taken first (the
    lock order is user, then challenge). None for an unknown, consumed, expired or mismatched
    challenge, a busy gate or a locked account (nothing verified, nothing counted). An inactive
    user or a lost membership consumes the challenge (uncounted)."""
    digest = mfa.challenge_digest(raw_token)
    await set_gucs(session, challenge_hash=digest)
    challenges = ChallengeRepository(session)
    user_id = await challenges.peek_user(digest)
    if user_id is None:
        return None
    state = await _gate(session, user_id, ip=ip)
    if not isinstance(state, AuthState):
        return None
    challenge = await challenges.lock(digest)
    if (
        challenge is None
        or challenge.user_id != user_id
        or challenge.purpose != purpose
        or challenge.expires_at <= _now()
    ):
        return None
    if is_locked(state.locked_until, _now()):
        return None
    user = await UserRepository(session).self_row(user_id)
    memberships = await MembershipRepository(session).list_active_for_user(user_id)
    if user is None or not user.is_active or not memberships:
        await challenges.consume(challenge.id)
        return None
    return _Opened(user, challenge, memberships)


async def _wrong_code(session: Any, opened: _Opened, *, ip: str | None) -> None:
    await ChallengeRepository(session).fail(opened.challenge.id)
    await _count_failure(session, opened.user.id, ip=ip, action="auth.mfa_failed")


async def login_mfa(
    challenge_token: str,
    *,
    code: str | None,
    recovery_code: str | None,
    ip: str | None,
    user_agent: str | None,
    trust_device: bool = False,
) -> SignInResult | None:
    """The code step after the password: a TOTP code or a recovery code against a `login`
    challenge; tokens (or the next challenge), or None for the one 401. `trust_device`
    (ADR-0023) trusts this browser, with a TOTP code only (a recovery code is the lost-phone
    path: never remembered)."""
    async with identity_session() as session:
        opened = await _open_challenge(session, challenge_token, "login", ip=ip)
        if opened is None:
            return None
        method = await mfa.verify_second_factor(
            session, user_id=opened.user.id, code=code, recovery_code=recovery_code
        )
        if method is None:
            await _wrong_code(session, opened, ip=ip)
            return None
        await ChallengeRepository(session).consume(opened.challenge.id)
        if method == "rc":
            await auth_events.record(
                session,
                action="auth.mfa_recovery_used",
                user_id=opened.user.id,
                tenant_id=None,
                ip=inet(ip),
            )
        return await _sign_in(
            session,
            opened.user,
            memberships=opened.memberships,
            proven=frozenset(opened.challenge.amr) | {method},
            mfa_at=_now(),
            compliant=None,
            ip=ip,
            user_agent=user_agent,
            link_sub=opened.challenge.link_google_sub,
            trust=trust_device and method == "otp",
        )


async def login_enroll(challenge_token: str, *, ip: str | None) -> mfa.Enrollment | None:
    """The forced enrolment's first half: a new pending secret against an `enroll` challenge,
    only while the user has no active factor (a password alone never binds a second one)."""
    async with identity_session() as session:
        opened = await _open_challenge(session, challenge_token, "enroll", ip=ip)
        if opened is None or await MfaFactorRepository(session).has_active(opened.user.id):
            return None
        return await mfa.start_enrollment(session, user_id=opened.user.id, email=opened.user.email)


@dataclass(frozen=True, slots=True)
class Confirmed:
    recovery_codes: list[str] = field(repr=False)
    result: SignInResult | None = None


async def login_confirm(
    challenge_token: str,
    code: str,
    *,
    ip: str | None,
    user_agent: str | None,
    trust_device: bool = False,
) -> Confirmed | None:
    """The forced enrolment's second half: the code proves the pending secret, which becomes the
    active factor with 10 recovery codes; the challenge is consumed, every refresh family and
    every trusted browser of the user is revoked, and the sign-in goes on with `amr` holding
    `otp` (and, with `trust_device`, trusts this browser)."""
    async with identity_session() as session:
        opened = await _open_challenge(session, challenge_token, "enroll", ip=ip)
        if opened is None or await MfaFactorRepository(session).has_active(opened.user.id):
            return None
        codes = await mfa.confirm_enrollment(session, user_id=opened.user.id, code=code)
        if codes is None:
            await _wrong_code(session, opened, ip=ip)
            return None
        await ChallengeRepository(session).consume(opened.challenge.id)
        await UserRepository(session).touch_mfa_changed(opened.user.id)
        await RefreshTokenRepository(session).revoke_user_everywhere(
            opened.user.id, keep_family=None, reason="mfa_enrolled"
        )
        await trusted.forget_all(session, opened.user.id, "mfa_changed", ip=inet(ip))
        await auth_events.record(
            session, action="auth.mfa_enrolled", user_id=opened.user.id, tenant_id=None, ip=inet(ip)
        )
        result = await _sign_in(
            session,
            opened.user,
            memberships=opened.memberships,
            proven=frozenset(opened.challenge.amr) | {"otp"},
            mfa_at=_now(),
            compliant=None,
            ip=ip,
            user_agent=user_agent,
            link_sub=opened.challenge.link_google_sub,
            trust=trust_device,
        )
        return Confirmed(codes, result)


async def expired_password(
    challenge_token: str, new_password: str, *, ip: str | None, user_agent: str | None
) -> SignInResult | Refusal | None:
    """The forced password change: a `password_change` challenge and a new password that meets
    the rules and none of the last 10. Every refresh family and every trusted browser is revoked,
    the challenge consumed, and the sign-in ends with the methods (and code time) proven before
    the change; a "trust this browser" chosen at the code step is honoured now (ADR-0023). None
    is the 401; a `Refusal` (policy or reuse) is a 422 and uses one of the challenge's 5
    attempts."""
    async with identity_session() as session:
        opened = await _open_challenge(session, challenge_token, "password_change", ip=ip)
        if opened is None:
            return None
        refusal = await _new_password_refusal(session, opened.user, new_password)
        if refusal is not None:
            # each refusal costs up to 11 argon2 operations: it uses one of the challenge's
            # attempts, so one challenge cannot be replayed for its whole life (review SEC-5)
            await ChallengeRepository(session).fail(opened.challenge.id)
            return refusal
        await _store_password(session, opened.user, new_password)
        await RefreshTokenRepository(session).revoke_user_everywhere(
            opened.user.id, keep_family=None, reason="password_changed"
        )
        await trusted.forget_all(session, opened.user.id, "password_changed", ip=inet(ip))
        challenges = ChallengeRepository(session)
        await challenges.consume(opened.challenge.id)
        await challenges.delete_open(opened.user.id)  # review E2E-1: no old challenge survives
        await auth_events.record(
            session,
            action="auth.password_changed",
            user_id=opened.user.id,
            tenant_id=None,
            ip=inet(ip),
        )
        fresh = await UserRepository(session).self_row(opened.user.id)
        if fresh is None:  # pragma: no cover - the row is locked by the gate
            return None
        return await _sign_in(
            session,
            fresh,
            memberships=opened.memberships,
            proven=frozenset(opened.challenge.amr),
            mfa_at=opened.challenge.mfa_at,
            compliant=True,
            ip=ip,
            user_agent=user_agent,
            link_sub=opened.challenge.link_google_sub,
            trust=opened.challenge.trust_device,
        )


async def new_password_refusal(session: Any, user: UserRow, new_password: str) -> Refusal | None:
    """The set-time rules: the DPP composition and name rules, then none of the last 10 (also
    the SI5 reset-link redeem)."""
    breaches = password_policy.check(new_password, email=user.email, display_name=user.display_name)
    if breaches:
        return Refusal("policy", breaches)
    for previous in await UserRepository(session).password_hashes(user.id):
        if await off_loop(verify_password, new_password, previous):
            return Refusal("reused")
    return None


async def store_password(session: Any, user: UserRow, new_password: str) -> None:
    """The old hash into the history (the last 10 kept), then the new one, not must-change."""
    history = PasswordHistoryRepository(session)
    if user.hashed_password:
        await history.push(user.id, user.hashed_password)
        await history.prune(user.id)
    await UserRepository(session).set_password(
        user.id, await off_loop(hash_password, new_password), must_change=False
    )


_new_password_refusal = new_password_refusal
_store_password = store_password


# ---- the bearer MFA routes (DPP-1: /auth/mfa/*, /auth/password, /auth/security) ----


async def _bearer_gate(session: Any, principal: Principal, *, ip: str | None) -> Refusal | None:
    """`app.tenant_id` = the caller's tenant first: every audit row these routes write (a counted
    failure included) carries it, and the `audit_insert` policy refuses it under any other
    tenant GUC (the 42501 would roll the counter back). Then the per-user gate."""
    await set_gucs(session, tenant_id=principal.tenant_id)
    state = await _gate(session, principal.user_id, ip=ip)
    if isinstance(state, AuthBusy):
        return Refusal("busy")
    if state is None:
        return Refusal("not_found")
    if _locked(state):
        return Refusal("locked")
    return None


async def totp_enroll(
    principal: Principal, claims: JWTClaims, current_password: str | None, *, ip: str | None
) -> mfa.Enrollment | Refusal:
    """A new pending secret from account settings. With no factor yet the current password is
    required; replacing a factor needs a step-up in the last 30 minutes (a TOTP or a recovery
    code, so a lost phone can be replaced without staff)."""
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        if await MfaFactorRepository(session).has_active(principal.user_id):
            if not step_up_fresh(claims.mfa_at, claims.amr, _now(), otp_only=False):
                return Refusal("step_up_required")
        else:
            if current_password is None:
                return Refusal("password_required")
            user = await UserRepository(session).self_row(principal.user_id)
            stored = user.hashed_password if user is not None else None
            if not stored or not await off_loop(verify_password, current_password, stored):
                await _count_failure(
                    session,
                    principal.user_id,
                    ip=ip,
                    action="auth.password_failed",
                    tenant_id=principal.tenant_id,
                )
                return Refusal("wrong_password")
        return await mfa.start_enrollment(session, user_id=principal.user_id, email=principal.email)


async def totp_confirm(
    principal: Principal, claims: JWTClaims, code: str, *, ip: str | None
) -> list[str] | Refusal:
    """The code proves the pending secret, which becomes the active factor with 10 recovery
    codes. The caller's family (`sid`) records the fresh code; the user's other families and
    every trusted browser are revoked (ADR-0023). The caller's own family is kept
    (`_caller_family`)."""
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        if await MfaFactorRepository(session).has_active(principal.user_id) and not step_up_fresh(
            claims.mfa_at, claims.amr, _now(), otp_only=False
        ):
            return Refusal("step_up_required")
        codes = await mfa.confirm_enrollment(session, user_id=principal.user_id, code=code)
        if codes is None:
            await _count_failure(
                session,
                principal.user_id,
                ip=ip,
                action="auth.mfa_failed",
                tenant_id=principal.tenant_id,
            )
            return Refusal("wrong_code")
        await UserRepository(session).touch_mfa_changed(principal.user_id)
        own = await _caller_family(session, principal, claims)
        tokens = RefreshTokenRepository(session)
        if claims.sid is not None:
            await tokens.step_up_family(
                principal.tenant_id,
                claims.sid,
                principal.user_id,
                amr=_session_amr(claims, "otp"),
                mfa_at=_now(),
            )
        await tokens.revoke_user_everywhere(
            principal.user_id, keep_family=own, reason="mfa_enrolled"
        )
        await trusted.forget_all(
            session,
            principal.user_id,
            "mfa_changed",
            ip=inet(ip),
            tenant_id=principal.tenant_id,
            keep_family=None if own is None else (principal.tenant_id, own),
        )
        await auth_events.record(
            session,
            action="auth.mfa_enrolled",
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            ip=inet(ip),
        )
        return codes


async def regenerate_codes(principal: Principal, *, ip: str | None) -> list[str] | Refusal:
    """A new set of 10 recovery codes (the route requires a step-up in the last 30 minutes),
    behind the per-user gate and only while the user has an active factor (after a staff
    reset-mfa a recent step-up must not mint codes for an account with no factor)."""
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        if not await MfaFactorRepository(session).has_active(principal.user_id):
            return Refusal("enrollment_required")
        codes = await mfa.regenerate_codes(session, user_id=principal.user_id)
        await auth_events.record(
            session,
            action="auth.mfa_codes_regenerated",
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            ip=inet(ip),
        )
    return codes


async def _caller_family(session: Any, principal: Principal, claims: JWTClaims) -> UUID | None:
    """The caller's own refresh family: `sid` under `MFA_ENFORCEMENT=all`; with MFA off (no
    `sid`) the family of the refresh row the access token was minted with (its `jti`, see
    `_issue`). None when neither names one of the caller's rows (a token minted before the `jti`
    link, or a job principal), and then no family is kept. Needs `app.tenant_id` and
    `app.user_id` set to the caller's."""
    if claims.sid is not None:
        return claims.sid
    try:
        row_id = UUID(claims.jti)
    except ValueError:
        return None
    return await RefreshTokenRepository(session).family_of_row(
        principal.tenant_id, row_id, principal.user_id
    )


def _session_amr(claims: JWTClaims, method: str) -> list[AuthMethod]:
    """The fresh code's method, plus `pwd` only when the session proved a password (ADR-0020):
    a Google session's step-up never claims a password. The older code methods are dropped, so
    `amr` keeps naming the method proven at `mfa_at` (the TOTP-only step-up reads it)."""
    first = frozenset({"pwd"}) & frozenset(claims.amr or ())
    return _ordered(first | {method})


@dataclass(frozen=True, slots=True)
class StepUp:
    access_token: str = field(repr=False)
    expires_in: int


class _NoMatch(Exception):  # noqa: N818 - a control-flow signal inside one savepoint
    pass


class _FamilyGone(Exception):  # noqa: N818 - a control-flow signal inside one savepoint
    pass


async def step_up(
    principal: Principal,
    claims: JWTClaims,
    *,
    code: str | None,
    recovery_code: str | None,
    ip: str | None,
) -> StepUp | Refusal:
    """A fresh code for a sensitive action: a new access token with `mfa_at = now` and the same
    `sid`, whose family records the code too (so a refresh keeps it). A token with no `sid`
    (minted with MFA off) or a revoked family is `no_session` (401; the code is not used up)."""
    if claims.sid is None:
        return Refusal("no_session")
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        now = _now()
        method: mfa.Method | None = None
        try:
            async with session.begin_nested():
                method = await mfa.verify_second_factor(
                    session, user_id=principal.user_id, code=code, recovery_code=recovery_code
                )
                if method is None:
                    raise _NoMatch
                touched = await RefreshTokenRepository(session).step_up_family(
                    principal.tenant_id,
                    claims.sid,
                    principal.user_id,
                    amr=_session_amr(claims, method),
                    mfa_at=now,
                )
                if touched == 0:
                    raise _FamilyGone
        except _NoMatch:
            await _count_failure(
                session,
                principal.user_id,
                ip=ip,
                action="auth.mfa_failed",
                tenant_id=principal.tenant_id,
            )
            return Refusal("wrong_code")
        except _FamilyGone:
            return Refusal("no_session")
        assert method is not None  # noqa: S101 - set before the savepoint committed
        access = issue_claims(
            sub=principal.user_id,
            tid=principal.tenant_id,
            role=principal.role,
            email=principal.email,
            typ="access",
            amr=_session_amr(claims, method),
            mfa_at=_unix(now),
            sid=claims.sid,
        )
        await auth_events.record(
            session,
            action="auth.step_up",
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            ip=inet(ip),
            reason=method,
        )
    return StepUp(encode(access), _access_ttl())


async def change_password(
    principal: Principal,
    claims: JWTClaims,
    current_password: str,
    new_password: str,
    *,
    ip: str | None,
) -> Refusal | None:
    """A self-service change: the current password, at most once a day, the DPP rules and none
    of the last 10. The caller's other refresh families and every trusted browser are revoked
    (ADR-0023); the caller's own family is kept (`_caller_family`)."""
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        user = await UserRepository(session).self_row(principal.user_id)
        stored = user.hashed_password if user is not None else None
        if user is None or not stored:
            return Refusal("wrong_password")
        if not await off_loop(verify_password, current_password, stored):
            await _count_failure(
                session,
                principal.user_id,
                ip=ip,
                action="auth.password_failed",
                tenant_id=principal.tenant_id,
            )
            return Refusal("wrong_password")
        if user.password_changed_at is not None and password_policy.too_young(
            user.password_changed_at, _now()
        ):
            return Refusal("too_young")
        refusal = await _new_password_refusal(session, user, new_password)
        if refusal is not None:
            return refusal
        await _store_password(session, user, new_password)
        own = await _caller_family(session, principal, claims)
        await RefreshTokenRepository(session).revoke_user_everywhere(
            principal.user_id, keep_family=own, reason="password_changed"
        )
        await trusted.forget_all(
            session,
            principal.user_id,
            "password_changed",
            ip=inet(ip),
            tenant_id=principal.tenant_id,
            keep_family=None if own is None else (principal.tenant_id, own),
        )
        await ChallengeRepository(session).delete_open(principal.user_id)  # review E2E-1
        await auth_events.record(
            session,
            action="auth.password_changed",
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            ip=inet(ip),
        )
    return None


@dataclass(frozen=True, slots=True)
class Security:
    mfa_enrolled: bool
    recovery_codes_left: int
    enforcement: str
    mfa_grace_until: datetime | None
    password_changed_at: datetime | None
    password_expires_at: datetime | None
    has_password: bool = True
    google_linked: bool = False


async def security(principal: Principal) -> Security:
    """The account-security card: factor, codes left, enforcement, grace and password expiry,
    and (ADR-0020) whether the user has a password and a linked Google account. A Google-only
    user has no password, so no password dates."""
    async with identity_session() as session:
        await set_gucs(session, user_id=principal.user_id)
        user = await UserRepository(session).self_row(principal.user_id)
        enrolled = await MfaFactorRepository(session).has_active(principal.user_id)
        left = await RecoveryCodeRepository(session).left(principal.user_id)
    settings = get_settings()
    has_password = user is not None and user.hashed_password is not None
    changed = user.password_changed_at if user is not None and has_password else None
    grace = None
    if settings.mfa_enforcement == "all" and not enrolled and user is not None:
        facts = _facts(user, has_factor=False, memberships=[], compliant=None)
        grace = settings.mfa_grace_until if in_grace(facts) else None
    return Security(
        mfa_enrolled=enrolled,
        recovery_codes_left=left,
        enforcement=settings.mfa_enforcement,
        mfa_grace_until=grace,
        password_changed_at=changed,
        password_expires_at=(changed + password_policy.MAX_AGE) if changed else None,
        has_password=has_password,
        google_linked=user is not None and user.google_sub is not None,
    )


async def google_unlink(principal: Principal, *, ip: str | None) -> Refusal | None:
    """Remove the linked Google account (ADR-0020). The route has already demanded a step-up
    code from the last 30 minutes. Refused (`password_required`) while the user has no password,
    because the account would have no way left to sign in. Idempotent when nothing is linked."""
    async with identity_session() as session:
        refused = await _bearer_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        user = await UserRepository(session).self_row(principal.user_id)
        if user is None:
            return Refusal("not_found")
        if user.google_sub is None:
            return None
        if user.hashed_password is None:
            return Refusal("password_required")
        if await UserRepository(session).unlink_google_sub(principal.user_id):
            await auth_events.record(
                session,
                action="auth.google_unlinked",
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                ip=inet(ip),
            )
    return None


async def has_active_factor(user_id: UUID) -> bool:
    """Whether the user has a confirmed TOTP factor (the step-up guard's refusal path)."""
    async with identity_session() as session:
        await set_gucs(session, user_id=user_id)
        return await MfaFactorRepository(session).has_active(user_id)


# ---- trusted browsers (ADR-0023: /auth/devices, /auth/devices/{id}, /auth/devices/sign-out-all) ----


@dataclass(frozen=True, slots=True)
class TrustedDevice:
    id: UUID
    label: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime
    current: bool


async def _owner_gate(session: Any, principal: Principal, *, ip: str | None) -> Refusal | None:
    """The bearer device routes: the caller's tenant GUC, then the per-user gate (serialises
    them with a sign-in of the same user). A locked account may still forget its browsers."""
    await set_gucs(session, tenant_id=principal.tenant_id)
    state = await _gate(session, principal.user_id, ip=ip)
    if isinstance(state, AuthBusy):
        return Refusal("busy")
    if state is None:
        return Refusal("not_found")
    return None


async def _current_device(session: Any, principal: Principal, claims: JWTClaims) -> UUID | None:
    if claims.sid is None:
        return None
    own = await RefreshTokenRepository(session).family_device(
        principal.tenant_id, claims.sid, principal.user_id
    )
    return own.device_id if own is not None else None


async def list_devices(principal: Principal, claims: JWTClaims) -> list[TrustedDevice]:
    """The caller's own live trusted browsers, newest first (at most 10); `current` names the
    browser this session came from."""
    async with identity_session() as session:
        await set_gucs(session, user_id=principal.user_id, tenant_id=principal.tenant_id)
        rows = await TrustedDeviceRepository(session).list_for_user(principal.user_id, now=_now())
        current = await _current_device(session, principal, claims)
    return [
        TrustedDevice(r.id, r.label, r.created_at, r.last_used_at, r.expires_at, r.id == current)
        for r in rows
    ]


async def remove_device(principal: Principal, device_id: UUID, *, ip: str | None) -> Refusal | None:
    """Forget one of the caller's browsers and end the sessions it began (in every tenant).
    Another user's browser or an unknown id is `not_found` (RLS makes them the same)."""
    async with identity_session() as session:
        refused = await _owner_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        if not await TrustedDeviceRepository(session).delete(principal.user_id, [device_id]):
            return Refusal("not_found")
        await RefreshTokenRepository(session).revoke_user_everywhere(
            principal.user_id, keep_family=None, reason="device_removed", device_id=device_id
        )
        await auth_events.record(
            session,
            action=trusted.REVOKED,
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            ip=inet(ip),
            reason="removed",
        )
    return None


async def sign_out_all(
    principal: Principal, claims: JWTClaims, *, ip: str | None
) -> Refusal | None:
    """Forget every trusted browser of the caller (this one too) and end every other session in
    every tenant. The caller's own session stays, detached from its browser (it still ends 7
    days after its trusted sign-in); the next sign-in on any browser asks for the code."""
    async with identity_session() as session:
        refused = await _owner_gate(session, principal, ip=ip)
        if refused is not None:
            return refused
        own = await _caller_family(session, principal, claims)
        await RefreshTokenRepository(session).revoke_user_everywhere(
            principal.user_id, keep_family=own, reason="sign_out_all"
        )
        forgotten = await trusted.forget_all(
            session,
            principal.user_id,
            "sign_out_all",
            ip=inet(ip),
            tenant_id=principal.tenant_id,
            keep_family=None if own is None else (principal.tenant_id, own),
        )
        if not forgotten:  # the user's own request is audited even with no browser to forget
            await auth_events.record(
                session,
                action=trusted.REVOKED,
                reason="sign_out_all",
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                ip=inet(ip),
            )
    return None


# ---- refresh (CODE-PLAN S10 C9; PLAN Decision 8; DPP-1 7-day rule) ----


async def refresh(raw_token: str, *, ip: str | None, user_agent: str | None) -> TokenPair | None:
    """Rotate a refresh token: a new pair in the same family, or None for a 401. Reusing a
    rotated or revoked token revokes the whole family (`reuse_detected`), audits it and commits
    before the caller answers 401; a concurrent second refresh of one token is such a reuse.
    Under `MFA_ENFORCEMENT=all` past grace (none for admins) a family whose code is missing or
    7 days old is refused (`auth.refresh_reauth_required`)."""
    try:
        claims = decode(raw_token, typ="refresh")
    except InvalidToken:
        return None
    digest = token_hash(raw_token)
    async with identity_session() as session:
        # the tenant and user GUCs come from the verified token, before any locking read (Q10)
        await set_gucs(session, tenant_id=claims.tid, user_id=claims.sub, token_hash=digest)
        tokens = RefreshTokenRepository(session)
        row = await tokens.by_hash_for_update(digest)
        if row is None or row.tenant_id != claims.tid or row.user_id != claims.sub:
            return None
        if row.revoked_at is not None:
            await tokens.revoke_family(
                row.tenant_id, row.family_id, "reuse_detected", expect_live=False
            )
            await AuditRepository(session).write(
                tenant_id=row.tenant_id,
                actor_type="system",
                actor_user_id=None,
                action="auth.refresh_reuse_detected",
                entity_type="user",
                entity_id=row.user_id,
                ip=inet(ip),
            )
            return None
        if row.expires_at <= _now():
            return None
        memberships = MembershipRepository(session)
        member = await memberships.probe(row.tenant_id, row.user_id)
        if member is None:
            return None
        if not await _renewal_allowed(
            session, row.user_id, row.mfa_at, row.device_id, row.device_auth_at
        ):
            await auth_events.record(
                session,
                action="auth.refresh_reauth_required",
                user_id=row.user_id,
                tenant_id=row.tenant_id,
                ip=inet(ip),
                actor_type="system",
            )
            return None
        access, new_refresh, new_id = await _issue(
            session,
            user_id=row.user_id,
            tenant_id=row.tenant_id,
            role=member.role,
            email=member.email,
            family_id=row.family_id,
            ip=ip,
            user_agent=user_agent,
            amr=row.amr,  # type: ignore[arg-type]
            mfa_at=row.mfa_at,
            device_id=row.device_id,
            device_auth_at=row.device_auth_at,
        )
        await tokens.rotate(row.tenant_id, row.id, new_id)
        listed = await memberships.list_active_for_user(row.user_id)
    return TokenPair(access, new_refresh, _access_ttl(), [_membership(m) for m in listed])


async def _renewal_allowed(
    session: Any,
    user_id: UUID,
    mfa_at: datetime | None,
    device_id: UUID | None = None,
    device_auth_at: datetime | None = None,
) -> bool:
    """`refresh_allowed` with the user's own admin flag (read only under `all`) and, for a
    trusted-browser session with no code since (ADR-0023), whether that browser is still trusted
    (a session kept by its own sign-out-all, password change or authenticator replace has no
    browser left to check: `device_id` cleared and `device_auth_at` already capped at that
    browser's expiry less 7 days, so the 7-day rule alone ends it in time)."""
    settings = get_settings()
    if settings.mfa_enforcement != "all":
        return True
    now = _now()
    admin = await UserRepository(session).is_platform_admin(user_id)
    live = True
    if (
        device_id is not None
        and device_auth_at is not None
        and (mfa_at is None or mfa_at < device_auth_at)
    ):
        live = await TrustedDeviceRepository(session).is_live(user_id, device_id, now=now)
    return refresh_allowed(
        enforcement=settings.mfa_enforcement,
        grace_until=settings.mfa_grace_until,
        is_platform_admin=admin,
        mfa_at=mfa_at,
        now=now,
        device_auth_at=device_auth_at,
        device_live=live,
    )


# ---- logout and me (CODE-PLAN S10 C10) ----


async def logout(raw_token: str, *, ip: str | None) -> None:
    """Revoke the token's whole family. Idempotent: an invalid, expired, unknown or already
    revoked token changes nothing (no database write for a token that does not verify)."""
    try:
        claims = decode(raw_token, typ="refresh")
    except InvalidToken:
        return
    digest = token_hash(raw_token)
    async with identity_session() as session:
        await set_gucs(session, tenant_id=claims.tid, user_id=claims.sub, token_hash=digest)
        tokens = RefreshTokenRepository(session)
        row = await tokens.by_hash_for_update(digest)
        if row is None or row.tenant_id != claims.tid or row.user_id != claims.sub:
            return
        if row.revoked_at is not None:
            return
        await tokens.revoke_family(row.tenant_id, row.family_id, "logout", expect_live=True)
        await AuditRepository(session).write(
            tenant_id=row.tenant_id,
            actor_type="user",
            actor_user_id=row.user_id,
            action="auth.logout",
            entity_type="user",
            entity_id=row.user_id,
            ip=inet(ip),
        )


@dataclass(frozen=True, slots=True)
class Me:
    user_id: UUID
    email: str
    display_name: str | None
    tenant_id: UUID
    role: str
    memberships: list[Membership]
    is_platform_admin: bool = False
    trial_ends_at: datetime | None = None  # SI10: the active tenant's, while on trial
    ai_paused: bool = False  # SI10: generation is refused (the credit pause or floor)


async def me(principal: Principal) -> Me:
    """The caller with every live membership (the switcher lists them) and their own platform
    admin flag (ADR-0019: the FE shows the sign-up queue only to admins)."""
    async with unit_of_work(principal.tenant_id, user_id=principal.user_id) as session:
        rows = await MembershipRepository(session).list_active_for_user(principal.user_id)
        admin = await UserRepository(session).is_platform_admin(principal.user_id)
        tenant = await TenantProfileRepository(session, principal.tenant_id).get_profile()
        credit = await AiCreditRepository(session).read()
    current = next((r for r in rows if r.tenant_id == principal.tenant_id), None)
    trial = tenant.trial_ends_at if tenant is not None and tenant.status == "trial" else None
    return Me(
        user_id=principal.user_id,
        email=principal.email,
        display_name=current.display_name if current is not None else None,
        tenant_id=principal.tenant_id,
        role=principal.role,
        memberships=[_membership(r) for r in rows],
        is_platform_admin=admin,
        trial_ends_at=trial,
        ai_paused=credit_refusal(credit, datetime.now(UTC)) is not None,
    )


# ---- tenant switch (CODE-PLAN S10 C11; PLAN Decision 4; DATABASE.md:310) ----


async def switch_tenant(
    principal: Principal,
    target: UUID,
    claims: JWTClaims,
    *,
    ip: str | None,
    user_agent: str | None,
) -> TokenPair | Refusal | None:
    """A new pair (a new family) for another of the caller's live tenants, or None (404): the
    target is checked against the caller's own active memberships only (memberships_own and
    tenants_switcher under `app.user_id`), then every write runs under the target's GUC. Under
    `all`, the access token's own code time passes the 7-day rule first, else `reauth_required`
    (401), so a pre-MFA or stale token cannot renew itself by switching. The caller's own
    session must still be live: its family (`_caller_family`) needs a refresh row that is not
    revoked, else `no_session` (401), so a token whose session ended (logout, sign out all, a
    password change or reset, a removed browser, a new authenticator, a reused refresh token)
    cannot start a new one. The new family keeps the token's `amr` and `mfa_at`, and
    (ADR-0023) the trusted browser and sign-in time of the caller's own family, under the same
    rule as a refresh."""
    async with identity_session() as session:
        await set_gucs(session, user_id=principal.user_id, tenant_id=principal.tenant_id)
        mfa_at = _from_unix(claims.mfa_at)
        family = await _caller_family(session, principal, claims)
        live = (
            None
            if family is None
            else await RefreshTokenRepository(session).family_device(
                principal.tenant_id, family, principal.user_id
            )
        )
        if live is None:
            return Refusal("no_session")
        # the trusted browser carries over only from a `sid` family under `all`, as before
        own = live if claims.sid is not None and _enforcing() else None
        device_id = own.device_id if own is not None else None
        device_auth_at = own.device_auth_at if own is not None else None
        if not await _renewal_allowed(
            session, principal.user_id, mfa_at, device_id, device_auth_at
        ):
            return Refusal("reauth_required")
        memberships = MembershipRepository(session)
        member = await memberships.probe(target, principal.user_id)
        if member is None:
            return None
        await set_gucs(session, tenant_id=target)
        await memberships.touch_last_used(target, principal.user_id)
        access, refresh_token, _ = await _issue(
            session,
            user_id=principal.user_id,
            tenant_id=target,
            role=member.role,
            email=member.email,
            family_id=uuid.uuid4(),
            ip=ip,
            user_agent=user_agent,
            amr=claims.amr or ["pwd"],
            mfa_at=mfa_at,
            device_id=device_id,
            device_auth_at=device_auth_at,
        )
        await AuditRepository(session).write(
            tenant_id=target,
            actor_type="user",
            actor_user_id=principal.user_id,
            action="auth.tenant_switched",
            entity_type="user",
            entity_id=principal.user_id,
            ip=inet(ip),
        )
        listed = await memberships.list_active_for_user(principal.user_id)
    return TokenPair(access, refresh_token, _access_ttl(), [_membership(m) for m in listed])


__all__ = [
    "Confirmed",
    "Me",
    "Membership",
    "Refusal",
    "Security",
    "SignInResult",
    "StepUp",
    "TokenPair",
    "TrustedDevice",
    "change_password",
    "dummy_hash",
    "expired_password",
    "google_unlink",
    "has_active_factor",
    "inet",
    "list_devices",
    "login",
    "login_confirm",
    "login_enroll",
    "login_mfa",
    "logout",
    "me",
    "probe_principal",
    "refresh",
    "regenerate_codes",
    "remove_device",
    "security",
    "sign_in_with_google",
    "sign_out_all",
    "step_up",
    "switch_tenant",
    "totp_confirm",
    "totp_enroll",
]
