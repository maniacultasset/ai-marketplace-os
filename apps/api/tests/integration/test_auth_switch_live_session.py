"""`POST /api/v1/auth/switch-tenant` needs a live session, as app_rw: once the caller's own
refresh family is revoked (logout, sign out all or a password change from another session, a
reused refresh token), its still-valid access token gets 401 and no new family is minted."""

from __future__ import annotations

import httpx
import pytest
from tests.support.rate_limits import reset_rate_limits

from .auth_support import PASSWORD, PREFIX, Conn, World, add_member, audit_rows, bearer, build_world
from .conftest import LOCAL_HOSTS

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

SWITCH = f"{PREFIX}/auth/switch-tenant"
USER = "operator@acme.test"
NEW_PASSWORD = "Fresh-Lantern-Path-4821"


@pytest.fixture
def world(auth_db: Conn) -> World:
    world = build_world(auth_db)
    add_member(auth_db, world.tenant("bharat"), world.user(USER), "reviewer")
    return world


async def _login(api: httpx.AsyncClient) -> dict[str, str]:
    response = await api.post(f"{PREFIX}/auth/login", json={"email": USER, "password": PASSWORD})
    assert response.status_code == 200, response.text
    body: dict[str, str] = response.json()
    return body


async def _switch(api: httpx.AsyncClient, world: World, access: str) -> httpx.Response:
    return await api.post(
        SWITCH, json={"target_tenant_id": str(world.tenant("bharat"))}, headers=bearer(access)
    )


def _families(conn: Conn) -> int:
    row = conn.execute("SELECT count(DISTINCT family_id) FROM refresh_tokens").fetchone()
    assert row is not None
    return int(row[0])


def _assert_dead(response: httpx.Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json()["error"]["type"] == "UNAUTHENTICATED"


async def test_switch_after_logout_401(api: httpx.AsyncClient, world: World, auth_db: Conn) -> None:
    pair = await _login(api)
    out = await api.post(f"{PREFIX}/auth/logout", json={"refresh_token": pair["refresh_token"]})
    assert out.status_code == 204, out.text
    families = _families(auth_db)
    _assert_dead(await _switch(api, world, pair["access_token"]))
    assert _families(auth_db) == families
    assert audit_rows(auth_db, "auth.tenant_switched") == []


async def test_switch_after_sign_out_all_elsewhere_401(
    api: httpx.AsyncClient, world: World, auth_db: Conn
) -> None:
    old = await _login(api)
    other = await _login(api)
    done = await api.post(
        f"{PREFIX}/auth/devices/sign-out-all", headers=bearer(other["access_token"])
    )
    assert done.status_code == 204, done.text
    _assert_dead(await _switch(api, world, old["access_token"]))
    # the session that signed the others out keeps switching
    assert (await _switch(api, world, other["access_token"])).status_code == 200


async def test_switch_after_password_change_elsewhere_401(
    api: httpx.AsyncClient, world: World, auth_db: Conn
) -> None:
    # past the one-change-a-day minimum age
    auth_db.execute(
        "UPDATE users SET password_changed_at = now() - interval '2 days' WHERE id = %s",
        [world.user(USER)],
    )
    old = await _login(api)
    other = await _login(api)
    changed = await api.post(
        f"{PREFIX}/auth/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=bearer(other["access_token"]),
    )
    assert changed.status_code == 204, changed.text
    _assert_dead(await _switch(api, world, old["access_token"]))
    assert (await _switch(api, world, other["access_token"])).status_code == 200


async def test_switch_after_refresh_reuse_401(
    api: httpx.AsyncClient, world: World, auth_db: Conn
) -> None:
    pair = await _login(api)
    rotated = await api.post(
        f"{PREFIX}/auth/refresh", json={"refresh_token": pair["refresh_token"]}
    )
    assert rotated.status_code == 200, rotated.text
    reused = await api.post(f"{PREFIX}/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert reused.status_code == 401
    reset_rate_limits(auth_db)
    for access in (pair["access_token"], rotated.json()["access_token"]):
        _assert_dead(await _switch(api, world, access))


async def test_switch_after_a_rotation_still_works(
    api: httpx.AsyncClient, world: World, auth_db: Conn
) -> None:
    # a refresh revokes the old row but the family lives on: the older access token still switches
    pair = await _login(api)
    rotated = await api.post(
        f"{PREFIX}/auth/refresh", json={"refresh_token": pair["refresh_token"]}
    )
    assert rotated.status_code == 200, rotated.text
    assert (await _switch(api, world, pair["access_token"])).status_code == 200


async def test_live_session_switches(api: httpx.AsyncClient, world: World, auth_db: Conn) -> None:
    pair = await _login(api)
    families = _families(auth_db)
    switched = await _switch(api, world, pair["access_token"])
    assert switched.status_code == 200, switched.text
    assert _families(auth_db) == families + 1
    # the new session can switch back
    back = await api.post(
        SWITCH,
        json={"target_tenant_id": str(world.tenant("acme"))},
        headers=bearer(switched.json()["access_token"]),
    )
    assert back.status_code == 200, back.text
