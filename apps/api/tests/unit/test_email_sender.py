"""ADR-0019 amendment (16 Dec 2026): the Resend sender. One POST, the idempotency header, never
raises, and never logs or shows its key, a recipient, a subject or a body."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

# built by concatenation so no scanner reads it as a real key
KEY = "re_" + "testonly" + "Zq9canary" * 2
TO = "founder@kalakar.test"


def _message(**changes: Any) -> Any:
    from app.core.email import EmailMessage

    values: dict[str, Any] = {
        "kind": "signup_approved",
        "ref": "11111111-1111-4111-8111-111111111111",
        "to": [TO],
        "subject": "Secret-subject-canary is approved",
        "html": "<p>html-body-canary</p>",
        "text": "text-body-canary",
        "idempotency_key": "signup-approved-11111111-1111-4111-8111-111111111111",
    }
    values.update(changes)
    return EmailMessage(**values)


def _sender(handler: Any, key: str | None = KEY, **kwargs: Any) -> Any:
    from app.core.email import EmailSender

    kwargs.setdefault("sender", "Kuinn <no-reply@notify.kuinn.in>")
    kwargs.setdefault("reply_to", "mukul@kuinn.in")
    return EmailSender(key, transport=httpx.MockTransport(handler), **kwargs)


async def test_email_one_post_with_payload_and_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "e1"})

    assert await _sender(handler).send(_message()) is True
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["idempotency-key"] == (
        "signup-approved-11111111-1111-4111-8111-111111111111"
    )
    assert json.loads(request.content) == {
        "from": "Kuinn <no-reply@notify.kuinn.in>",
        "to": [TO],
        "reply_to": "mukul@kuinn.in",
        "subject": "Secret-subject-canary is approved",
        "html": "<p>html-body-canary</p>",
        "text": "text-body-canary",
    }


async def test_email_without_reply_to_leaves_it_out() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    await _sender(handler, reply_to=None).send(_message())
    assert "reply_to" not in json.loads(seen[0].content)


@pytest.mark.parametrize("key", [None, ""])
async def test_email_blank_key_makes_no_call(key: str | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call without a key")

    sender = _sender(handler, key=key)
    assert sender.enabled is False
    assert await sender.send(_message()) is False


async def test_email_no_recipient_makes_no_call(log_lines: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call without a recipient")

    capture = log_lines()
    assert await _sender(handler).send(_message(to=["", ""])) is False
    assert "email.refused" in [line["message"] for line in capture.lines()]


async def test_email_http_base_refused(log_lines: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("an http:// base is never called")

    capture = log_lines()
    sender = _sender(handler, base_url="http://api.resend.example")
    assert await sender.send(_message()) is False
    [line] = [x for x in capture.lines() if x["message"] == "email.refused"]
    assert line["reason"] == "not_https"


@pytest.mark.parametrize("status", [400, 403, 422, 429, 500])
async def test_email_non_2xx_logged_not_raised(log_lines: Any, status: int) -> None:
    capture = log_lines()
    answer = httpx.Response(status, json={"message": f"bad {TO}"})
    assert await _sender(lambda r: answer).send(_message()) is False
    [line] = [x for x in capture.lines() if x["message"] == "email.failed"]
    assert line["status"] == status and line["kind"] == "signup_approved"


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (httpx.ReadTimeout("t"), "ReadTimeout"),
        (httpx.ConnectError("c"), "ConnectError"),
        (RuntimeError(f"boom {KEY}"), "RuntimeError"),
    ],
)
async def test_email_transport_error_logged_not_raised(
    log_lines: Any, error: Exception, name: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    capture = log_lines()
    assert await _sender(handler).send(_message()) is False
    [line] = [x for x in capture.lines() if x["message"] == "email.failed"]
    assert line["error_class"] == name


async def test_email_redirect_not_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://elsewhere.example/emails"})

    assert await _sender(handler).send(_message()) is False
    assert calls == ["https://api.resend.com/emails"]


async def test_email_key_recipient_and_body_never_logged_or_shown(log_lines: Any) -> None:
    capture = log_lines(log_level="DEBUG")
    sender = _sender(lambda r: httpx.Response(200))
    await sender.send(_message())
    await _sender(lambda r: httpx.Response(500, text=TO)).send(_message())
    raw = capture.stream.getvalue()
    for secret in (KEY, TO, "Secret-subject-canary", "html-body-canary", "text-body-canary"):
        assert secret not in raw
    assert KEY not in repr(sender) and KEY not in str(sender)
    assert "email.sent" in [line["message"] for line in capture.lines()]


def test_sender_from_settings_needs_switch_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import email
    from app.core.config import Settings

    def settings(**values: Any) -> Settings:
        return Settings(_env_file=None, app_env="local", **values)

    cases = [
        (settings(), False),
        (settings(email_enabled=True), False),
        (settings(email_enabled=True, resend_api_key=" "), False),
        (settings(email_enabled=False, resend_api_key=KEY), False),
        (settings(email_enabled=True, resend_api_key=KEY), True),
    ]
    for value, enabled in cases:
        monkeypatch.setattr("app.core.config.get_settings", lambda value=value: value)
        assert email.sender_from_settings().enabled is enabled
    assert KEY not in repr(settings(email_enabled=True, resend_api_key=KEY))
    assert (
        settings().email_from
        == settings(email_from="").email_from
        == ("Kuinn <no-reply@notify.kuinn.in>")
    )


async def test_email_total_time_is_capped(log_lines: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap is on the whole send, not per phase: a slow answer ends at TIMEOUT_S."""
    import asyncio

    from app.core import email

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    monkeypatch.setattr(email, "TIMEOUT_S", 0.05)
    capture = log_lines()
    assert await _sender(slow).send(_message()) is False
    [line] = [x for x in capture.lines() if x["message"] == "email.failed"]
    assert line["error_class"] == "TimeoutError"
