"""S9 T7: every repository subclasses the tenant base and names a TenantScoped model (EP:751)."""

from __future__ import annotations

import importlib
import inspect as pyinspect
import pkgutil
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st


def test_repository_subclass_rejects_unscoped_model() -> None:
    from app.db.models.platform import CategoryTemplate
    from app.repositories.base import TenantScopedRepository

    with pytest.raises(TypeError, match="TenantScoped"):

        class Bad(TenantScopedRepository[Any]):
            model = CategoryTemplate


def test_repository_subclass_requires_model() -> None:
    from app.repositories.base import TenantScopedRepository

    with pytest.raises(TypeError, match="model"):

        class Bad(TenantScopedRepository[Any]):
            pass


# CODE-PLAN S12 T3: readers of platform-global tables (no `tenant_id`, DATABASE.md:158).
# S14b T5 (CD4, C6): the current category template and the dictionary revisions.
# S20 T4: the marketplace error map (platform-global table).
PLATFORM_READERS = frozenset(
    {
        "AttributeDefinitionRepository",
        "CategoryTemplateRepository",
        "DictionaryRevisionRepository",
        "ErrorMapRepository",
        "ErrorProposalRepository",  # SI13: platform-global, no tenant data
        "EvaluationDefsRepository",  # V2 (0042): the listing-health definitions, no tenant
        "CapabilityRepository",  # V2 (0046): the capability matrix, no tenant
        "ProductTypeDefinitionRepository",
    }
)


def test_every_repository_subclasses_tenant_base() -> None:
    import app.repositories
    from app.repositories.base import TenantScopedRepository

    # The one named exception (BACKEND-ARCHITECTURE.md §9; CODE-PLAN S10 Q4): the identity
    # repositories read the caller's own rows before or across a tenant, through identity_scope.
    identity = {
        "app.repositories.identity": {
            "AuditRepository",
            "MembershipRepository",
            "RefreshTokenRepository",
            "SignupRepository",  # ADR-0019: the platform sign-up queue, under its own RLS
            # SI5 (ADR-0029): the platform admin's tenant list, under tenants_platform_admin
            "TenantAdminRepository",
            "UserRepository",
        },
        # DPP-1 (0011): per-user platform tables with no tenant_id, narrowed by their own RLS
        "app.repositories.mfa": {
            "ChallengeRepository",
            "MfaFactorRepository",
            "PasswordHistoryRepository",
            "RecoveryCodeRepository",
        },
        # ADR-0020 (0012): the Google sign-in flows, a platform table reached only by its hash
        "app.repositories.login_flows": {"LoginFlowRepository"},
        # ADR-0023 (0013): trusted browsers, a per-user platform table under its own RLS
        "app.repositories.trusted_devices": {"TrustedDeviceRepository"},
        # SI10 (0021): the one AI credit row, a platform table with no tenant data
        "app.repositories.ai_credit": {"AiCreditRepository"},
    }
    found = []
    for module_info in pkgutil.iter_modules(app.repositories.__path__):
        module = importlib.import_module(f"app.repositories.{module_info.name}")
        for name, obj in pyinspect.getmembers(module, pyinspect.isclass):
            if name.endswith("Repository") and obj.__module__ == module.__name__:
                found.append(name)
                if name in identity.get(module.__name__, set()) or name in PLATFORM_READERS:
                    assert not issubclass(obj, TenantScopedRepository), name
                    continue
                assert issubclass(obj, TenantScopedRepository), name
    assert "RuleRepository" in found
    assert identity["app.repositories.identity"] <= set(found)
    assert identity["app.repositories.mfa"] <= set(found)
    assert identity["app.repositories.login_flows"] <= set(found)
    assert identity["app.repositories.trusted_devices"] <= set(found)
    assert set(PLATFORM_READERS) <= set(found)


def _repository_classes() -> dict[str, Any]:
    import app.repositories

    out: dict[str, Any] = {}
    for module_info in pkgutil.iter_modules(app.repositories.__path__):
        module = importlib.import_module(f"app.repositories.{module_info.name}")
        for name, obj in pyinspect.getmembers(module, pyinspect.isclass):
            if name.endswith("Repository") and obj.__module__ == module.__name__:
                out[name] = obj
    return out


def test_platform_readers_have_no_tenant_column() -> None:
    # A platform reader is exempt from the tenant base only because its table has no tenant.
    classes = _repository_classes()
    for name in PLATFORM_READERS:
        table = classes[name].model.__table__
        assert "tenant_id" not in table.c, name


class _Session:
    """No SQL may reach a session for an out-of-range limit."""

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("SQL issued")


@given(st.integers().filter(lambda n: not 1 <= n <= 500))
async def test_list_limit_property(limit: int) -> None:
    from app.repositories.rules import RuleRepository

    repo = RuleRepository(_Session(), uuid4())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        await repo.list(limit=limit)


def test_mfa_repositories_name_tables_without_tenant() -> None:
    """DPP-1: the MFA repositories are exempt from the tenant base only because their tables
    have no tenant column (they are per-user, under their own RLS)."""
    from app.db.models._tenant import TenantScoped
    from app.db.models.tenancy import (
        MfaChallenge,
        UserMfaFactor,
        UserPasswordHistory,
        UserRecoveryCode,
    )

    for model in (MfaChallenge, UserMfaFactor, UserPasswordHistory, UserRecoveryCode):
        assert "tenant_id" not in model.__table__.c, model.__name__
        assert not issubclass(model, TenantScoped), model.__name__


def test_login_flows_table_has_no_tenant() -> None:
    """ADR-0020: `LoginFlowRepository` is exempt from the tenant base only because `login_flows`
    has no tenant column (it is reached by the sha256 of a single-use value, under FORCE RLS)."""
    from app.db.models._tenant import TenantScoped
    from app.db.models.tenancy import LoginFlow

    assert "tenant_id" not in LoginFlow.__table__.c
    assert not issubclass(LoginFlow, TenantScoped)


def test_trusted_devices_table_has_no_tenant() -> None:
    """ADR-0023: `TrustedDeviceRepository` is exempt from the tenant base only because
    `trusted_devices` has no tenant column (per user, under `td_self`)."""
    from app.db.models._tenant import TenantScoped
    from app.db.models.tenancy import TrustedDevice

    assert "tenant_id" not in TrustedDevice.__table__.c
    assert not issubclass(TrustedDevice, TenantScoped)
