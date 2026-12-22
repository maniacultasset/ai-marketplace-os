"""ADR-0019 amendment (16 Dec 2026): the sign-up mails, through the real app as app_rw under
FORCE RLS, with Resend replaced by an httpx MockTransport (no network).

A real approve, reject or ask mails the applicant once, after the decision commits; the "same"
answer of a repeat mails nothing; a failed mail leaves the decision committed and the answer
unchanged; the question mail never replaces the applicant's live status handle. The public form
sends nothing; the worker's `signup_admin_digest` names each new pending request once.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from .auth_support import PREFIX, Conn, World, bearer, build_world, tokens_for
from .conftest import LOCAL_HOSTS

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

SIGNUP = f"{PREFIX}/signup"
POLL = f"{PREFIX}/signup/status/poll"
QUEUE = f"{PREFIX}/admin/signup-requests"
ADMIN = "operator@acme.test"
PASSWORD = "Quiet-Harbour-Lamp-7305"
FORM: dict[str, Any] = {
    "brand_name": "Kalakar Weaves",
    "owner_name": "Meera Iyer",
    "email": "founder@kalakar.test",
    "password": PASSWORD,
}
KEY = "re_" + "testonly" + "Zq9canary" * 2


class Outbox:
    """Every request the sender made; `answer` decides the reply (default 200)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda r: httpx.Response(200)

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.answer(request)

        return httpx.MockTransport(handler)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def keys(self) -> list[str]:
        return [request.headers["idempotency-key"] for request in self.requests]


@pytest.fixture
def world(auth_db: Conn) -> World:
    world = build_world(auth_db)
    auth_db.execute("UPDATE users SET is_platform_admin = true WHERE email = %s", [ADMIN])
    return world


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> Outbox:
    from app.core.email import EmailSender
    from app.services import signup_mail

    box = Outbox()
    monkeypatch.setattr(
        signup_mail,
        "sender_from_settings",
        lambda: EmailSender(
            KEY, sender="Kuinn <no-reply@notify.kuinn.in>", transport=box.transport()
        ),
    )
    return box


def _as(world: World, email: str) -> dict[str, str]:
    slug = email.split("@", 1)[1].split(".", 1)[0]
    return bearer(tokens_for(world, email, slug))


async def _signup(api: httpx.AsyncClient, **changes: Any) -> dict[str, Any]:
    response = await api.post(SIGNUP, json={**FORM, **changes})
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def _decide(
    api: httpx.AsyncClient, world: World, request_id: str, action: str, body: Any = None
) -> httpx.Response:
    kwargs: dict[str, Any] = {"headers": _as(world, ADMIN)}
    if body is not None:
        kwargs["json"] = body
    return await api.post(f"{QUEUE}/{request_id}/{action}", **kwargs)


def _status(conn: Conn, request_id: str) -> str:
    row = conn.execute("SELECT status FROM signup_requests WHERE id = %s", [request_id]).fetchone()
    assert row is not None
    return str(row[0])


async def test_the_form_sends_nothing(api: httpx.AsyncClient, world: World, outbox: Outbox) -> None:
    await _signup(api)
    await _signup(api)  # a re-submission
    assert outbox.requests == []


async def test_approve_mails_once_and_a_repeat_mails_nothing(
    api: httpx.AsyncClient, world: World, auth_db: Conn, outbox: Outbox
) -> None:
    request_id = str((await _signup(api))["request_id"])
    assert (await _decide(api, world, request_id, "approve")).status_code == 200
    assert (await _decide(api, world, request_id, "approve")).status_code == 200
    [body] = outbox.bodies()
    assert body["to"] == [FORM["email"]] and "approved" in body["subject"]
    assert outbox.keys() == [f"signup-approved-{request_id}"]
    assert outbox.requests[0].headers["authorization"] == f"Bearer {KEY}"


async def test_reject_mails_the_reason_once(
    api: httpx.AsyncClient, world: World, outbox: Outbox
) -> None:
    request_id = str((await _signup(api))["request_id"])
    reason = "We could not verify the <brand>."
    for _ in range(2):
        response = await _decide(api, world, request_id, "reject", {"reason": reason})
        assert response.status_code == 200
    [body] = outbox.bodies()
    assert f"Reason: {reason}" in body["text"]
    assert "&lt;brand&gt;" in body["html"] and "<brand>" not in body["html"]
    assert outbox.keys() == [f"signup-rejected-{request_id}"]


async def test_ask_mails_once_and_keeps_the_live_handle(
    api: httpx.AsyncClient, world: World, outbox: Outbox
) -> None:
    accepted = await _signup(api)
    request_id, handle = str(accepted["request_id"]), str(accepted["status_handle"])
    question = "Which marketplaces do you sell on today?"
    for _ in range(2):
        response = await _decide(api, world, request_id, "ask", {"question": question})
        assert response.status_code == 200
    [body] = outbox.bodies()
    assert question in body["text"] and "/signup/status" in body["text"]
    assert handle not in body["text"] + body["html"]
    assert outbox.keys() == [f"signup-info_requested-{request_id}"]
    # no new handle was minted: the applicant's own one still reads the request
    poll = await api.post(POLL, json={"status_handle": handle})
    assert poll.status_code == 200 and poll.json()["question"] == question


async def test_a_conflict_mails_nothing(
    api: httpx.AsyncClient, world: World, outbox: Outbox
) -> None:
    request_id = str((await _signup(api))["request_id"])
    assert (await _decide(api, world, request_id, "approve")).status_code == 200
    response = await _decide(api, world, request_id, "reject", {"reason": "no"})
    assert response.status_code == 409
    assert outbox.keys() == [f"signup-approved-{request_id}"]


@pytest.mark.parametrize("failure", ["status", "error"])
async def test_a_failed_mail_leaves_the_decision_committed(
    api: httpx.AsyncClient, world: World, auth_db: Conn, outbox: Outbox, failure: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if failure == "error":
            raise httpx.ConnectError("resend down")
        return httpx.Response(500)

    outbox.answer = answer
    request_id = str((await _signup(api))["request_id"])
    response = await _decide(api, world, request_id, "approve")
    assert response.status_code == 200 and response.json()["status"] == "approved"
    assert _status(auth_db, request_id) == "approved"
    assert len(outbox.requests) == 1
    # the operators' alert was claimed, on the mail's kind and the code alone
    code = "ConnectError" if failure == "error" else "HTTP_500"
    keys = auth_db.execute(
        "SELECT bucket_key FROM rate_limit_counters WHERE bucket_key LIKE 'alert:email_failed:%'"
    ).fetchall()
    assert (f"alert:email_failed:signup_approved:{code}",) in [tuple(k) for k in keys]


# ---- the worker's new sign-up mail ----


@pytest.fixture
def digest_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("EMAIL_ENABLED", "true")
    monkeypatch.setenv("RESEND_API_KEY", KEY)
    monkeypatch.setenv("EMAIL_ADMIN_NOTIFY_TO", "admin@kuinn.test")
    monkeypatch.setenv("EMAIL_REPLY_TO", "mukul@kuinn.test")
    get_settings.cache_clear()


async def test_digest_names_a_new_request_in_exactly_one_slot(
    api: httpx.AsyncClient, world: World, digest_on: None
) -> None:
    from app.workers.periodic import signup_admin_digest

    start = int(time.time()) - 1
    await _signup(api, brand_name="Kalakar <Weaves>")
    await _signup(api, email="second@kalakar.test", brand_name="Second Brand")
    box = Outbox()
    slot = start + 300  # its window is [start - 60 s, start + 240 s): both requests
    assert await signup_admin_digest(slot, transport=box.transport()) == 2
    [body] = box.bodies()
    assert body["to"] == ["admin@kuinn.test"] and body["reply_to"] == "mukul@kuinn.test"
    assert "Kalakar <Weaves>" in body["text"] and "&lt;Weaves&gt;" in body["html"]
    assert "Second Brand" in body["text"] and "/admin/signups" in body["text"]
    assert FORM["email"] not in body["text"] + body["html"]
    assert box.keys() == [f"signup-admin-{slot}"]
    # the windows meet end to end: the slots before and after name neither request
    assert await signup_admin_digest(slot - 300, transport=box.transport()) == 0
    assert await signup_admin_digest(slot + 300, transport=box.transport()) == 0
    assert len(box.requests) == 1


async def test_digest_skips_decided_requests(
    api: httpx.AsyncClient, world: World, auth_db: Conn, digest_on: None
) -> None:
    from app.workers.periodic import signup_admin_digest

    request_id = str((await _signup(api))["request_id"])
    auth_db.execute(
        "UPDATE signup_requests SET status = 'rejected', reason = 'x', decided_at = now() "
        "WHERE id = %s",
        [request_id],
    )
    box = Outbox()
    slot = int(time.time()) + 120
    assert await signup_admin_digest(slot, transport=box.transport()) == 0
    assert box.requests == []


@pytest.mark.parametrize("unset", ["EMAIL_ENABLED", "RESEND_API_KEY", "EMAIL_ADMIN_NOTIFY_TO"])
async def test_digest_off_reads_and_sends_nothing(
    api: httpx.AsyncClient,
    world: World,
    digest_on: None,
    monkeypatch: pytest.MonkeyPatch,
    unset: str,
) -> None:
    from app.core.config import get_settings
    from app.workers.periodic import signup_admin_digest

    await _signup(api)
    monkeypatch.setenv(unset, "false" if unset == "EMAIL_ENABLED" else "")
    get_settings.cache_clear()
    box = Outbox()
    slot = int(time.time()) + 120
    assert await signup_admin_digest(slot, transport=box.transport()) == 0
    assert box.requests == []


async def test_digest_covers_a_google_sign_up(
    gapi: httpx.AsyncClient, gw: Any, digest_on: None
) -> None:
    """The Google sign-up writes the same pending row, so the same slot names it."""
    from app.workers.periodic import signup_admin_digest

    from .google_support import SIGNUP_GOOGLE, GoogleBrowser

    start = int(time.time()) - 1
    browser = GoogleBrowser(gapi, gw)
    done = (await browser.sign_in(**{"as": "asha.rao@gmail.com"})).json()
    assert done["outcome"] == "needs_details", done
    response = await gapi.post(
        SIGNUP_GOOGLE,
        json={
            "details_handle": done["details"]["details_handle"],
            "binding": browser.secret,
            "brand_name": "Asha Botanicals",
            "owner_name": "Asha Rao",
        },
    )
    assert response.status_code == 202, response.text
    box = Outbox()
    assert await signup_admin_digest(start + 300, transport=box.transport()) == 1
    [body] = box.bodies()
    assert "Asha Botanicals" in body["text"] and "asha.rao@gmail.com" not in body["text"]
