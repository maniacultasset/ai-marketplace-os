"""ADR-0019 amendment (16 Dec 2026): the sign-up mails' content. Every user value is escaped in
the HTML part, a text part always goes, the links are the dashboard's, and no mail carries a
status handle."""

from __future__ import annotations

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


async def test_notify_applicant_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import Settings
    from app.core.email import EmailSender
    from app.services import signup_mail

    local = Settings(_env_file=None, app_env="local")
    monkeypatch.setattr(signup_mail, "get_settings", lambda: local)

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


async def test_notify_applicant_off_makes_no_call() -> None:
    from app.core.email import EmailSender
    from app.services import signup_mail

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call while off")

    sender = EmailSender(None, sender="K <k@x.test>", transport=httpx.MockTransport(never))
    assert await signup_mail.notify_applicant("approved", _row(), sender=sender) is False
