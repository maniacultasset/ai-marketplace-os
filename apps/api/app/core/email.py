"""Transactional email through Resend (ADR-0019 amendment, 16 Dec 2026; ENV.md `EMAIL_*`).

`EmailSender(api_key, sender=..., reply_to=..., transport=None).send(message)`: one POST of
`{from, to, reply_to, subject, html, text}` to `https://api.resend.com/emails` with the key as a
Bearer token and the message's `idempotency_key` as the `Idempotency-Key` header (Resend keeps a
key for 24 hours, so a retried send of the same transition is one mail). 5 s in all (connect,
write and read together), one attempt, no redirects, no proxy from the environment. No key: nothing is sent. A base URL that is not
`https` is refused (`email.refused`, nothing sent). A transport error or a non-2xx answer logs
`email.failed` with the status or the exception class and is never raised. The key is a secret:
`repr()` hides it and no log line names it, and no log line carries a recipient, a subject or a
body either (only the kind and the reference the caller gives, such as a request id).
`deliver(message)` is the same send, answering why it failed (a short code: `HTTP_403`, the
exception class, `NOT_HTTPS`, `NO_RECIPIENT`) or None when it was sent, for the caller's alert.

`sender_from_settings()` builds the one sender the app uses: off (no key) unless
`EMAIL_ENABLED=true` and `RESEND_API_KEY` is set.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import httpx

from app.core.logging import get_logger

log = get_logger(__name__)
RESEND_BASE_URL: Final = "https://api.resend.com"
TIMEOUT_S: Final = 5.0


@dataclass(frozen=True, slots=True)
class EmailMessage:
    """One mail. `kind` and `ref` are the only parts that reach a log line; `idempotency_key`
    must be stable for one real event (a retry of the same event is then one mail)."""

    kind: str
    ref: str
    to: Sequence[str]
    subject: str
    html: str
    text: str
    idempotency_key: str


class EmailSender:
    def __init__(
        self,
        api_key: str | None,
        *,
        sender: str,
        reply_to: str | None = None,
        base_url: str = RESEND_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key = api_key or None
        self._sender = sender
        self._reply_to = reply_to or None
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    def __repr__(self) -> str:
        return "EmailSender()"

    @property
    def enabled(self) -> bool:
        return self._key is not None

    async def send(self, message: EmailMessage) -> bool:
        """True only for a 2xx answer; never raises."""
        return await self.deliver(message) is None

    async def deliver(self, message: EmailMessage) -> str | None:
        """None for a 2xx answer, else the failure's code (module docstring); never raises."""
        if self._key is None:
            return "OFF"
        if not self._base_url.startswith("https://"):
            log.warning("email.refused", kind=message.kind, ref=message.ref, reason="not_https")
            return "NOT_HTTPS"
        recipients = [address for address in message.to if address]
        if not recipients:
            log.warning("email.refused", kind=message.kind, ref=message.ref, reason="no_recipient")
            return "NO_RECIPIENT"
        body: dict[str, object] = {
            "from": self._sender,
            "to": recipients,
            "subject": message.subject,
            "html": message.html,
            "text": message.text,
        }
        if self._reply_to is not None:
            body["reply_to"] = self._reply_to
        try:
            async with (
                asyncio.timeout(TIMEOUT_S),
                httpx.AsyncClient(
                    transport=self._transport,
                    timeout=TIMEOUT_S,
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
            ):
                response = await client.post(
                    f"{self._base_url}/emails",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {self._key}",
                        "Idempotency-Key": message.idempotency_key,
                    },
                )
        except Exception as exc:  # one attempt; a mail never fails its caller
            log.warning(
                "email.failed", kind=message.kind, ref=message.ref, error_class=type(exc).__name__
            )
            return type(exc).__name__
        if not 200 <= response.status_code < 300:
            # the answer's body is never logged: it may echo the recipient
            log.warning(
                "email.failed", kind=message.kind, ref=message.ref, status=response.status_code
            )
            return f"HTTP_{response.status_code}"
        log.info("email.sent", kind=message.kind, ref=message.ref)
        return None


def sender_from_settings(*, transport: httpx.AsyncBaseTransport | None = None) -> EmailSender:
    """The app's sender: no key (sends nothing) unless `EMAIL_ENABLED` and `RESEND_API_KEY`."""
    from app.core.config import get_settings

    settings = get_settings()
    key = settings.resend_api_key.get_secret_value() if settings.resend_api_key else None
    return EmailSender(
        key if settings.email_enabled else None,
        sender=settings.email_from,
        reply_to=settings.email_reply_to,
        transport=transport,
    )
