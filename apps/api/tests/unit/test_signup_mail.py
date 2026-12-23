"""ADR-0019 amendment (16 Dec 2026): the sign-up mails' content. Every user value is escaped in
the HTML part, a text part always goes, the links are the dashboard's, and no mail carries a
status handle."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

BASE = "https://www.kuinn.in"
EVIL = '<script>alert("x")</script> & <b>Co</b>'


def _row(**changes: Any) -> Any:
    from app.repositories.identity import SignupRow

    values: dict[str, Any] = {
        "id": uuid.UUID("11111111-1111-4111-8111-111111111111"),
        "user_id": uuid.uuid4(),
        "email": "founder@kalakar.test",
        "brand_name": "Kalakar Weaves",
        "owner_name": "Meera Iyer",
        "phone": "+91 98765 43210",
        "website": None,
        "status": "approved",
        "reason": None,
        "created_tenant_id": None,
        "decided_at": None,
        "created_at": datetime.now(UTC),
    }
    values.update(changes)
    return SignupRow(**values)


def _message(kind: str, **changes: Any) -> Any:
    from app.services.signup_mail import applicant_message

    return applicant_message(kind, _row(**changes), base_url=BASE, can_reply=True)  # type: ignore[arg-type]


def test_approved_links_to_the_sign_in() -> None:
    message = _message("approved")
    assert message.to == ["founder@kalakar.test"]
    assert message.subject == "Kalakar Weaves is approved on Kuinn"
    assert message.idempotency_key == "signup-approved-11111111-1111-4111-8111-111111111111"
    assert message.kind == "signup_approved" and message.ref == str(_row().id)
    assert f"{BASE}/login" in message.text and f'href="{BASE}/login"' in message.html
    assert "Questions? Just reply to this email." in message.text


def test_info_requested_carries_the_question_and_no_handle() -> None:
    question = "Please share your GSTIN.\nAnd your Amazon store link."
    message = _message("info_requested", status="pending", info_question=question)
    assert question in message.text
    assert "Please share your GSTIN.<br>And your Amazon store link." in message.html
    assert f"{BASE}/signup/status" in message.text
    for part in (message.text, message.html):
        assert "handle" not in part and "/signup/status?" not in part
    assert message.idempotency_key == "signup-info_requested-11111111-1111-4111-8111-111111111111"


def test_info_requested_sends_a_google_applicant_to_the_sign_in() -> None:
    message = _message(
        "info_requested", status="pending", info_question="Your GSTIN?", verified_via="google"
    )
    assert f"{BASE}/login" in message.text and f'href="{BASE}/login"' in message.html
    assert "Continue with Google" in message.text and "Continue with Google" in message.html
    for part in (message.text, message.html):
        assert "/signup/status" not in part and "password" not in part


def test_info_requested_sends_a_password_applicant_to_the_status_page() -> None:
    message = _message("info_requested", status="pending", info_question="Your GSTIN?")
    assert f'href="{BASE}/signup/status"' in message.html
    assert "email and password you applied with" in message.text
    assert "/login" not in message.text


def test_rejected_carries_the_reason() -> None:
    message = _message("rejected", status="rejected", reason="We could not verify the brand.")
    assert "Reason: We could not verify the brand." in message.text
    assert message.subject == "About your Kuinn sign-up for Kalakar Weaves"


@pytest.mark.parametrize("kind", ["approved", "info_requested", "rejected"])
def test_every_user_value_is_escaped(kind: str) -> None:
    message = _message(kind, brand_name=EVIL, owner_name=EVIL, info_question=EVIL, reason=EVIL)
    assert "<script>" not in message.html and "<b>Co</b>" not in message.html
    assert "&lt;script&gt;" in message.html
    assert EVIL in message.text  # the text part is plain text: as typed
    assert "\n" not in message.subject and "\r" not in message.subject


def test_subject_is_one_short_line() -> None:
    from app.services.signup_mail import subject_text

    assert subject_text("Kalakar\r\nBcc: x@y.test\tWeaves") == "Kalakar Bcc: x@y.test Weaves"
    long = subject_text("A" * 200)
    assert len(long) == 60 and long.endswith("…")


def test_no_reply_line_without_a_reply_to() -> None:
    from app.services.signup_mail import applicant_message

    message = applicant_message("approved", _row(), base_url=BASE, can_reply=False)
    assert "reply to this email" not in message.text + message.html


def test_admin_digest_names_brands_only() -> None:
    from app.services.signup_mail import admin_digest

    one = admin_digest([EVIL], more=False, slot=1_765_000_000, to=["a@kuinn.test"], base_url=BASE)
    assert one.subject.startswith("New Kuinn sign-up: ")
    assert one.idempotency_key == "signup-admin-1765000000" and one.ref == "slot-1765000000"
    assert "&lt;script&gt;" in one.html and "<script>" not in one.html
    assert f"{BASE}/admin/signups" in one.text
    many = admin_digest(["A", "B"], more=True, slot=1, to=["a@kuinn.test"], base_url=BASE)
    assert many.subject == "New Kuinn sign-ups waiting for review"
    assert "- A\n- B" in many.text and "And more in the queue." in many.text


def test_admin_recipients() -> None:
    from app.services.signup_mail import admin_recipients

    assert admin_recipients(None) == admin_recipients(" ") == []
    assert admin_recipients("a@x.test, b@x.test,") == ["a@x.test", "b@x.test"]


class Alerts:
    """`app.workers.alerting.alert` over the real `emit_alert` and its once-per-window claim."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.claims: set[tuple[Any, ...]] = set()

    async def __call__(self, kind: Any, *, key: str, window_start: Any, now: Any, **f: Any) -> bool:
        from app.core.alerts import emit_alert

        async def claim(*mark: Any) -> bool:
            first = mark not in self.claims
            self.claims.add(mark)
            return first

        sent = await emit_alert(kind, key=key, window_start=window_start, now=now, claim=claim, **f)
        if sent:
            self.events.append({"kind": kind, "key": key, **f})
        return sent


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> Alerts:
    from app.core.config import Settings
    from app.services import signup_mail
    from app.workers import alerting

    local = Settings(_env_file=None, app_env="local")
    monkeypatch.setattr(signup_mail, "get_settings", lambda: local)
    made = Alerts()
    monkeypatch.setattr(alerting, "alert", made)
    return made


def _answers(handler: Any) -> Any:
    from app.core.email import EmailSender

    return EmailSender(
        "re_" + "x" * 20, sender="K <k@x.test>", transport=httpx.MockTransport(handler)
    )


async def test_a_refused_mail_is_one_alert_without_the_applicant(alerts: Alerts) -> None:
    """The provider's answer echoes the address; the alert carries the mail's kind and the code
    only, once an hour however many applicants it hits."""
    from app.services import signup_mail

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "founder@kalakar.test is not allowed"})

    sender = _answers(refuse)
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False
    second = _row(id=uuid.uuid4(), email="second@kalakar.test")
    assert await signup_mail.notify_applicant("approved", second, sender=sender) is False
    assert alerts.events == [
        {
            "kind": "email_failed",
            "key": "signup_approved:HTTP_403",
            "scope": "signup_approved",
            "error_code": "HTTP_403",
        }
    ]


async def test_a_sent_mail_raises_no_alert(alerts: Alerts) -> None:
    from app.services import signup_mail

    sender = _answers(lambda _r: httpx.Response(200))
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is True
    assert alerts.events == []


async def test_a_refused_admin_digest_is_an_alert(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from app.core import email
    from app.core.config import Settings
    from app.workers import periodic

    @asynccontextmanager
    async def scope() -> Any:
        yield object()

    async def brands(*_a: Any, **_k: Any) -> list[str]:
        return ["Kalakar Weaves"]

    on = Settings(_env_file=None, app_env="local", email_admin_notify_to="admin@kuinn.test")
    monkeypatch.setattr(periodic, "get_settings", lambda: on)
    monkeypatch.setattr(periodic, "platform_scope", scope)
    monkeypatch.setattr(periodic, "new_pending_signups", brands)
    sender = _answers(lambda _r: httpx.Response(403))
    monkeypatch.setattr(email, "sender_from_settings", lambda **_k: sender)
    assert await periodic.signup_admin_digest(1_766_400_000) == 1
    assert alerts.events == [
        {
            "kind": "email_failed",
            "key": "signup_admin_digest:HTTP_403",
            "scope": "signup_admin_digest",
            "error_code": "HTTP_403",
        }
    ]


async def test_an_alert_that_cannot_be_sent_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings
    from app.repositories import rate_limits
    from app.services import signup_mail

    async def down(*_a: Any) -> bool:
        raise ConnectionError("no database")

    local = Settings(_env_file=None, app_env="local")
    monkeypatch.setattr(signup_mail, "get_settings", lambda: local)
    monkeypatch.setattr(rate_limits, "claim_alert", down)
    sender = _answers(lambda _r: httpx.Response(403))
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False


async def test_a_slow_alert_never_holds_the_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import signup_mail
    from app.workers import alerting

    async def stuck(*_a: object, **_k: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(alerting, "alert", stuck)
    monkeypatch.setattr(signup_mail, "UNSENT_ALERT_TIMEOUT", 0.01)
    async with asyncio.timeout(5):
        await signup_mail.alert_unsent("signup_approved", "HTTP_403")


async def test_notify_applicant_never_raises(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.email import EmailSender
    from app.services import signup_mail

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    sender = EmailSender(
        "re_" + "x" * 20, sender="K <k@x.test>", transport=httpx.MockTransport(boom)
    )
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("template bug")

    monkeypatch.setattr(signup_mail, "applicant_message", broken)
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False
    assert [e["error_code"] for e in alerts.events] == ["ConnectError", "RuntimeError"]


async def test_notify_applicant_off_makes_no_call(alerts: Alerts) -> None:
    from app.core.email import EmailSender
    from app.services import signup_mail

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call while off")

    sender = EmailSender(None, sender="K <k@x.test>", transport=httpx.MockTransport(never))
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False
    assert alerts.events == []
