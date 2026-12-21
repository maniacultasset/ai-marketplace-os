"""S16 T15 (AC0): `GET /api/v1/tenants/me`, as app_rw through the real app."""

from __future__ import annotations

import httpx
import pytest

from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, as_member, bad_token, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
URL = f"{PREFIX}/tenants/me"
ETAG = r'^"[0-9a-f-]{36}"$'


@pytest.mark.endpoint("tenants_me", case="success")
async def test_tenants_me_success(jobs_db: JobWorld, api: httpx.AsyncClient) -> None:
    jobs_db.conn.execute(
        "UPDATE tenants SET tone = 'Warm.', guidelines = '[\"g1\"]', glossary = '{\"a\": \"b\"}' WHERE id = %s",
        [jobs_db.tenant("acme")],
    )
    response = await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(jobs_db.tenant("acme")) and body["slug"] == "acme"
    assert (body["tone"], body["guidelines"], body["glossary"]) == ("Warm.", ["g1"], {"a": "b"})
    import re

    assert re.match(ETAG, response.headers["ETag"])


@pytest.mark.parametrize("role", ["owner", "operator", "reviewer", "admin"])
async def test_tenants_me_role_each_ok(
    jobs_db: JobWorld, api: httpx.AsyncClient, role: str
) -> None:
    response = await api.get(URL, headers=as_member(jobs_db, f"{role}@acme.test"))
    assert response.status_code == 200
    assert (response.json()["guidelines"], response.json()["glossary"]) == ([], {})


@pytest.mark.endpoint("tenants_me", case="wrong_tenant")
async def test_tenants_me_wrong_tenant_reads_own(jobs_db: JobWorld, api: httpx.AsyncClient) -> None:
    response = await api.get(URL, headers=as_member(jobs_db, "owner@bharat.test"))
    assert response.status_code == 200 and response.json()["slug"] == "bharat"


async def test_tenants_me_tid_without_membership_401(
    jobs_db: JobWorld, api: httpx.AsyncClient
) -> None:
    from .auth_support import bearer, tokens_for

    token = tokens_for(jobs_db.world, "owner@acme.test", "bharat", role="owner")
    response = await api.get(URL, headers=bearer(token))
    assert response.status_code == 401


async def test_tenants_me_deactivated_401(jobs_db: JobWorld, api: httpx.AsyncClient) -> None:
    jobs_db.conn.execute(
        "UPDATE tenant_memberships SET is_active = false, deactivated_at = now() WHERE user_id = %s",
        [jobs_db.world.user("reviewer@acme.test")],
    )
    response = await api.get(URL, headers=as_member(jobs_db, "reviewer@acme.test"))
    assert response.status_code == 401


@pytest.mark.endpoint("tenants_me", case="missing_auth")
async def test_tenants_me_missing_auth_401(jobs_db: JobWorld, api: httpx.AsyncClient) -> None:
    assert (await api.get(URL)).status_code == 401


@pytest.mark.endpoint("tenants_me", case="invalid_token", variant="expired")
@pytest.mark.endpoint("tenants_me", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("tenants_me", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_tenants_me_invalid_token_401(
    jobs_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    response = await api.get(URL, headers=bad_token(jobs_db, variant))
    assert response.status_code == 401 and response.json()["error"]["type"] == "UNAUTHENTICATED"


# ---- SI10 T14 (AC12): the trial end ----


async def test_tenants_me_trial_ends_at(jobs_db: JobWorld, api: httpx.AsyncClient) -> None:
    acme = jobs_db.tenant("acme")
    jobs_db.conn.execute(
        "UPDATE tenants SET status = 'trial', trial_ends_at = '2026-11-21T00:00:00Z' WHERE id = %s",
        [acme],
    )
    body = (await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))).json()
    assert body["trial_ends_at"] == "2026-11-21T00:00:00Z"


async def test_tenants_me_active_tenant_hides_a_stale_trial_date(
    jobs_db: JobWorld, api: httpx.AsyncClient
) -> None:
    jobs_db.conn.execute(
        "UPDATE tenants SET status = 'active', trial_ends_at = '2026-10-01T00:00:00Z' "
        "WHERE id = %s",
        [jobs_db.tenant("acme")],
    )
    body = (await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))).json()
    assert body["trial_ends_at"] is None


CAPABILITY_ENV = {
    "amazon_publishing_enabled": "AMAZON_PUBLISH_ENABLED",
    "category_suggest_enabled": "CATEGORY_SUGGEST_ENABLED",
    "column_map_ai_enabled": "COLUMN_MAP_AI_ENABLED",
    "photo_qa_enabled": "PHOTO_QA_ENABLED",
    "category_lamps_enabled": "CATEGORY_LAMPS_ENABLED",
    "size_chart_read_enabled": "SIZE_CHART_READ_ENABLED",
    "image_edit_enabled": "IMAGE_EDIT_ENABLED",
    "tenant_create_enabled": "TENANT_CREATE_ENABLED",
    "sheet_photos_enabled": "SHEET_PHOTOS_ENABLED",  # G2
}


def _set_switches(monkeypatch: pytest.MonkeyPatch, values: dict[str, bool]) -> None:
    from app.core.config import get_settings

    for key, on in values.items():
        monkeypatch.setenv(CAPABILITY_ENV[key], "true" if on else "false")
    get_settings.cache_clear()


@pytest.mark.parametrize("on", [True, False])
async def test_tenants_me_capabilities_follow_settings(
    jobs_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    from app.core.config import get_settings
    from app.core.flags import V2_SWITCHES

    values = dict.fromkeys(CAPABILITY_ENV, on)
    try:
        _set_switches(monkeypatch, values)
        response = await api.get(URL, headers=as_member(jobs_db, "reviewer@acme.test"))
        assert response.status_code == 200, response.text
        # The V2 switches are off|pilot|on and tenant-scoped, not these booleans; they stay off
        # here (their pilot behaviour is covered in tests/unit/test_capabilities_v2.py).
        v2_off = dict.fromkeys((name.lower() for name in V2_SWITCHES), False)
        # a fix can run only on top of Listing Health, which is off here
        v2_off["listing_health_fixes_enabled"] = False
        assert response.json()["capabilities"] == {**values, **v2_off}
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_tenants_me_publishing_paused_with_assists_on(
    jobs_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prod shape: publishing off, the assists on; the tenant read says so (the connect
    screen reads it before any account row exists)."""
    from app.core.config import get_settings

    try:
        _set_switches(
            monkeypatch, {"amazon_publishing_enabled": False, "category_suggest_enabled": True}
        )
        body = (await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))).json()
        assert body["capabilities"]["amazon_publishing_enabled"] is False
        assert body["capabilities"]["category_suggest_enabled"] is True
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


@pytest.mark.parametrize("has_fix", [True, False])
async def test_tenants_me_fixes_capability_follows_the_fix_engine(
    jobs_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, has_fix: bool
) -> None:
    """With Listing Health and the fixes switch on, GET and PATCH say a fix can run exactly when
    the installed engine has `propose_fix` (the fix routes' own lookup)."""
    import mkos_pipeline
    from app.core.config import get_settings
    from app.workers import fix_seam

    async def propose_fix(*_a: object, **_k: object) -> None:
        return None

    try:
        monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
        monkeypatch.setenv("LISTING_HEALTH_FIXES_ENABLED", "on")
        get_settings.cache_clear()
        if has_fix:
            monkeypatch.setattr(mkos_pipeline, "propose_fix", propose_fix, raising=False)
        else:
            monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
        fix_seam.propose_fix_available.cache_clear()
        got = await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))
        assert got.status_code == 200, got.text
        capabilities = got.json()["capabilities"]
        assert capabilities["listing_health_enabled"] is True
        assert capabilities["listing_health_fixes_enabled"] is has_fix
        headers = {**as_member(jobs_db, "owner@acme.test"), "If-Match": got.headers["ETag"]}
        patched = await api.patch(URL, json={"tone": "warm"}, headers=headers)
        assert patched.status_code == 200, patched.text
        assert patched.json()["capabilities"]["listing_health_fixes_enabled"] is has_fix
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        fix_seam.propose_fix_available.cache_clear()


@pytest.mark.parametrize("listing_health", ["off", "on"])
async def test_tenants_me_profit_capability_stands_alone(
    jobs_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, listing_health: str
) -> None:
    """W4-P1 (Q46): `profit_enabled` follows PROFIT_ENABLED alone, with Listing Health off too,
    on GET and PATCH."""
    from app.core.config import get_settings

    try:
        monkeypatch.setenv("LISTING_HEALTH_ENABLED", listing_health)
        monkeypatch.setenv("PROFIT_ENABLED", "on")
        get_settings.cache_clear()
        got = await api.get(URL, headers=as_member(jobs_db, "owner@acme.test"))
        assert got.status_code == 200, got.text
        capabilities = got.json()["capabilities"]
        assert capabilities["profit_enabled"] is True
        assert capabilities["listing_health_enabled"] is (listing_health == "on")
        headers = {**as_member(jobs_db, "owner@acme.test"), "If-Match": got.headers["ETag"]}
        patched = await api.patch(URL, json={"tone": "warm"}, headers=headers)
        assert patched.status_code == 200, patched.text
        assert patched.json()["capabilities"]["profit_enabled"] is True
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
