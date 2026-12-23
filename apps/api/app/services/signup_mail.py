"""The sign-up mails (ADR-0019 amendment, 16 Dec 2026; client V1 item 2b).

- `notify_applicant(kind, row)`: the applicant's mail after a real decision commits: `approved`
  (a link to the sign-in), `info_requested` (the admin's question and a link to the sign-up
  status page, or to the sign-in for a Google applicant, who has no password; never a status handle: a new handle would replace the applicant's live one, and
  a handle in a mail is a bearer token) or `rejected` (the reason). Sent to the applicant's own
  email (`SignupRow.email`), with `Idempotency-Key` `signup-<kind>-<request id>`. It never
  raises: a failed render or send is logged (kind and request id only), raises the
  `email_failed` ops alert (`alert_unsent`) and the decision stands.
- `admin_digest(...)`: the platform admin's "new brand signed up" mail, built by the worker's
  periodic `signup_admin_digest` (app/workers/periodic.py): brand names and the link to the admin
  queue, nothing about the applicant's account.
- `alert_unsent(kind, error_code)`: the ops alert for a mail that did not go out: the mail's kind
  and the failure's code only, never a recipient, a request id or any text of the mail; one per
  kind and code an hour. Not raised while mail is off.

Every user value (brand, owner name, question, reason) is HTML-escaped in the HTML part; the
text part carries it as typed. A subject takes the brand name with control characters removed
and at most 60 characters. No images, no tracking.
"""

from __future__ import annotations

import asyncio
import html
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from app.core.alerts import floor_window
from app.core.config import get_settings
from app.core.email import EmailMessage, EmailSender, sender_from_settings
from app.core.logging import get_logger
from app.repositories.identity import SignupRow

log = get_logger(__name__)

ApplicantKind = Literal["approved", "info_requested", "rejected"]
SUBJECT_BRAND_MAX: Final = 60
DIGEST_MAX_BRANDS: Final = 20
UNSENT_ALERT_EVERY: Final = timedelta(hours=1)
UNSENT_ALERT_TIMEOUT: Final = 3.0  # seconds
LOGIN_PATH: Final = "/login"
STATUS_PATH: Final = "/signup/status"
ADMIN_QUEUE_PATH: Final = "/admin/signups"


def subject_text(value: str, limit: int = SUBJECT_BRAND_MAX) -> str:
    """One line for a subject: control characters (newlines too) become spaces, runs of spaces
    collapse, and at most `limit` characters are kept."""
    cleaned = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    line = " ".join(cleaned.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _html_text(value: str) -> str:
    return html.escape(value).replace("\r\n", "\n").replace("\n", "<br>")


def _html(paragraphs: Sequence[str]) -> str:
    """Paragraphs already escaped by the caller, in one plain, calm block."""
    body = "".join(f'<p style="margin:0 0 16px">{p}</p>' for p in paragraphs)
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:24px;background:#ffffff">'
        "<div style=\"max-width:560px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',"
        'Helvetica,Arial,sans-serif;font-size:15px;line-height:1.55;color:#1a1a1a">'
        f"{body}</div></body></html>"
    )


def _link(url: str, label: str) -> str:
    return (
        f'<a href="{html.escape(url, quote=True)}" style="color:#1a1a1a">{html.escape(label)}</a>'
    )


def _base_url() -> str:
    return get_settings().dashboard_base_url.rstrip("/")


def applicant_message(
    kind: ApplicantKind, row: SignupRow, *, base_url: str, can_reply: bool
) -> EmailMessage:
    brand, owner = row.brand_name, row.owner_name
    greeting = f"Hello {owner},"
    reply_line = "Questions? Just reply to this email."
    if kind == "approved":
        url = f"{base_url}{LOGIN_PATH}"
        subject = f"{subject_text(brand)} is approved on Kuinn"
        text_parts = [
            greeting,
            f"Good news: {brand} is approved on Kuinn.",
            "Sign in the same way you signed up (email and password, or Google) to open your "
            f"workspace:\n{url}",
        ]
        html_parts = [
            _html_text(greeting),
            f"Good news: <strong>{_html_text(brand)}</strong> is approved on Kuinn.",
            "Sign in the same way you signed up (email and password, or Google) to open your "
            f"workspace: {_link(url, 'Sign in to Kuinn')}",
        ]
    elif kind == "info_requested":
        # A Google applicant has no password, and the status page only takes email and
        # password: they see and answer the question after "Continue with Google" on the
        # sign-in page (the pending status card).
        if row.verified_via == "google":
            url = f"{base_url}{LOGIN_PATH}"
            how = "Please choose Continue with Google on the sign-in page to see and answer it"
            label = "Sign in to Kuinn"
        else:
            url = f"{base_url}{STATUS_PATH}"
            how = (
                "Please answer it on your sign-up status page, with the email and password you "
                "applied with"
            )
            label = "Open sign-up status"
        question = row.info_question or ""
        subject = f"One question about {subject_text(brand)} on Kuinn"
        text_parts = [
            greeting,
            f"Thanks for signing up {brand} on Kuinn. Before we decide, we have one question:",
            question,
            f"{how}:\n{url}",
        ]
        html_parts = [
            _html_text(greeting),
            f"Thanks for signing up <strong>{_html_text(brand)}</strong> on Kuinn. Before we "
            "decide, we have one question:",
            f'<span style="display:block;padding:12px 16px;background:#f4f4f2;border-radius:8px">'
            f"{_html_text(question)}</span>",
            f"{html.escape(how)}: {_link(url, label)}",
        ]
    else:
        reason = row.reason or ""
        subject = f"About your Kuinn sign-up for {subject_text(brand)}"
        text_parts = [
            greeting,
            f"Thanks for your interest in Kuinn. We could not approve {brand} this time.",
            f"Reason: {reason}",
        ]
        html_parts = [
            _html_text(greeting),
            "Thanks for your interest in Kuinn. We could not approve "
            f"<strong>{_html_text(brand)}</strong> this time.",
            f"Reason: {_html_text(reason)}",
        ]
    if can_reply:
        text_parts.append(reply_line)
        html_parts.append(html.escape(reply_line))
    text_parts.append("Kuinn")
    html_parts.append("Kuinn")
    return EmailMessage(
        kind=f"signup_{kind}",
        ref=str(row.id),
        to=[row.email],
        subject=subject,
        html=_html(html_parts),
        text="\n\n".join(text_parts) + "\n",
        idempotency_key=f"signup-{kind}-{row.id}",
    )


async def alert_unsent(kind: str, error_code: str) -> None:
    """The `email_failed` alert (module docstring). Never raises: `alert` logs its own failure, and
    one that takes longer than `UNSENT_ALERT_TIMEOUT` is dropped, so it never holds a decision."""
    from app.workers.alerting import alert

    now = datetime.now(UTC)
    try:
        async with asyncio.timeout(UNSENT_ALERT_TIMEOUT):
            await alert(
                "email_failed",
                key=f"{kind}:{error_code}",
                window_start=floor_window(now, UNSENT_ALERT_EVERY),
                now=now,
                scope=kind,
                error_code=error_code,
            )
    except TimeoutError:
        log.warning("email.alert_timeout", kind=kind, error_code=error_code)


async def notify_applicant(
    kind: ApplicantKind, row: SignupRow, *, sender: EmailSender | None = None
) -> bool:
    """The applicant's mail for a committed decision; False when off or failed. Never raises."""
    try:
        mailer = sender if sender is not None else sender_from_settings()
        if not mailer.enabled:
            return False
        message = applicant_message(
            kind,
            row,
            base_url=_base_url(),
            can_reply=bool(get_settings().email_reply_to),
        )
        failure = await mailer.deliver(message)
    except Exception as exc:  # a mail never fails a committed decision
        log.warning(
            "email.failed", kind=f"signup_{kind}", ref=str(row.id), error_class=type(exc).__name__
        )
        failure = type(exc).__name__
    if failure is not None:
        await alert_unsent(f"signup_{kind}", failure)
    return failure is None


def admin_digest(
    brands: Sequence[str], *, more: bool, slot: int, to: Sequence[str], base_url: str
) -> EmailMessage:
    """The admin's mail for the sign-ups of one periodic slot (`slot` = its epoch seconds)."""
    shown = list(brands[:DIGEST_MAX_BRANDS])
    url = f"{base_url}{ADMIN_QUEUE_PATH}"
    if len(shown) == 1 and not more:
        subject = f"New Kuinn sign-up: {subject_text(shown[0])}"
        lead = "A new brand signed up and is waiting for your review:"
    else:
        subject = "New Kuinn sign-ups waiting for review"
        lead = "New brands signed up and are waiting for your review:"
    tail = ["And more in the queue."] if more else []
    text_parts = [
        lead,
        "\n".join(f"- {brand}" for brand in shown),
        *tail,
        f"Review them in the admin queue:\n{url}",
        "Kuinn",
    ]
    items = "".join(f'<li style="margin:0 0 4px">{_html_text(brand)}</li>' for brand in shown)
    html_parts = [
        lead,
        f'<ul style="margin:0;padding-left:20px">{items}</ul>',
        *tail,
        f"Review them in the admin queue: {_link(url, 'Open sign-up requests')}",
        "Kuinn",
    ]
    return EmailMessage(
        kind="signup_admin_digest",
        ref=f"slot-{slot}",
        to=list(to),
        subject=subject,
        html=_html(html_parts),
        text="\n\n".join(text_parts) + "\n",
        idempotency_key=f"signup-admin-{slot}",
    )


def admin_recipients(value: str | None) -> list[str]:
    """`EMAIL_ADMIN_NOTIFY_TO`: one address or a comma separated list; blank is none."""
    return [part.strip() for part in (value or "").split(",") if part.strip()]
