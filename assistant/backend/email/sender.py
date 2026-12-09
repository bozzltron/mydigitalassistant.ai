"""SMTP transport for P5. Plain text by default, optional sanitized HTML.

`send_message` is the only function that talks to the network, and it does so
from a worker thread so the event loop is never blocked. Credentials come from
`.env` only; nothing here is ever logged.
"""

from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
from email.message import EmailMessage

from assistant.backend.config import settings
from assistant.backend.email.html_sanitize import sanitize_html

MAX_TEXT_CHARS = 100_000
MAX_HTML_CHARS = 200_000
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_ADDRESS_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")
_ANGLE_RE = re.compile(r"^.*<([^>]+)>\s*$")


class EmailError(RuntimeError):
    """Base class for a refusal or a transport failure."""


class EmailDisabledError(EmailError):
    """EMAIL_ENABLED is false."""


class EmailNotConfiguredError(EmailError):
    """SMTP settings are missing or inconsistent."""


class EmailRecipientNotAllowedError(EmailError):
    """The recipient is not the household address or an allowlisted one."""


class EmailInvalidError(EmailError):
    """A header or body is invalid (newline injection, too large, bad address)."""


class EmailTimeoutError(EmailError):
    """The send did not finish in time; the message may already have been delivered."""


def _no_newlines(value: str, field: str) -> str:
    if "\r" in value or "\n" in value:
        raise EmailInvalidError(f"{field} must not contain a line break")
    return value


def normalize_address(value: str) -> str:
    """A bare address, from `"Name <a@b>"` or `"a@b"`. Raises EmailInvalidError."""
    text = (value or "").strip()
    match = _ANGLE_RE.match(text)
    if match:
        text = match.group(1).strip()
    text = _no_newlines(text, "recipient")
    if not _ADDRESS_RE.match(text):
        raise EmailInvalidError(f"{value!r} is not an email address")
    return text


def allowed_recipients() -> set[str]:
    """EMAIL_TO plus EMAIL_ALLOWED_RECIPIENTS, lower-cased."""
    raw = [settings.email_to, settings.email_allowed_recipients]
    out: set[str] = set()
    for blob in raw:
        for piece in (blob or "").split(","):
            piece = piece.strip()
            if not piece:
                continue
            try:
                out.add(normalize_address(piece).lower())
            except EmailInvalidError:
                continue
    return out


def is_allowed_recipient(value: str) -> bool:
    try:
        return normalize_address(value).lower() in allowed_recipients()
    except EmailInvalidError:
        return False


def _sender() -> str:
    raw = (settings.smtp_from or settings.smtp_user or "assistant@localhost").strip()
    _no_newlines(raw, "sender")
    return raw


def _tls_mode() -> str:
    mode = (settings.smtp_tls or "starttls").strip().lower()
    if mode not in ("starttls", "ssl", "none"):
        raise EmailNotConfiguredError(
            f"SMTP_TLS must be starttls, ssl or none, not {settings.smtp_tls!r}"
        )
    if mode == "none" and settings.smtp_host.strip().lower() not in _LOOPBACK_HOSTS:
        raise EmailNotConfiguredError(
            "SMTP_TLS=none is refused for a non-loopback host; a mail password "
            "must not cross a network in plaintext"
        )
    return mode


def configured() -> bool:
    """Whether the tool/notifications should be offered at all."""
    return bool(
        settings.email_enabled
        and settings.smtp_host.strip()
        and (settings.smtp_from.strip() or settings.smtp_user.strip())
    )


def _build_message(to: str, subject: str, text: str, html: str | None) -> EmailMessage:
    subject = _no_newlines(subject.strip(), "subject")
    if not subject:
        raise EmailInvalidError("subject is required")
    if not text.strip():
        raise EmailInvalidError("the plain-text body is required")
    if len(text) > MAX_TEXT_CHARS:
        raise EmailInvalidError(f"text body exceeds {MAX_TEXT_CHARS} characters")
    message = EmailMessage()
    try:
        message["From"] = _sender()
        message["To"] = to
        message["Subject"] = subject
        # The text part is always present; HTML is an alternative, never a replacement.
        message.set_content(text)
        if html:
            cleaned = sanitize_html(html)
            if len(cleaned) > MAX_HTML_CHARS:
                raise EmailInvalidError(f"HTML body exceeds {MAX_HTML_CHARS} characters")
            message.add_alternative(cleaned, subtype="html")
    except UnicodeEncodeError as exc:
        raise EmailInvalidError("the message contains characters the mail cannot encode") from exc
    return message


def _send_sync(to: str, subject: str, text: str, html: str | None) -> None:
    if not settings.email_enabled:
        raise EmailDisabledError("email is disabled (EMAIL_ENABLED=false)")
    host = settings.smtp_host.strip()
    if not host:
        raise EmailNotConfiguredError("SMTP_HOST is not set")
    mode = _tls_mode()
    message = _build_message(to, subject, text, html)

    context = ssl.create_default_context()
    timeout = settings.email_timeout
    if mode == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(
            host, settings.smtp_port, timeout=timeout, context=context
        )
    else:
        server = smtplib.SMTP(host, settings.smtp_port, timeout=timeout)
    try:
        if mode == "starttls":
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(message)
    except TimeoutError as exc:
        # A timeout during DATA is ambiguous: the server may have accepted it.
        raise EmailTimeoutError(
            "the SMTP server did not answer in time; the message may have been delivered"
        ) from exc
    finally:
        try:
            server.quit()
        except Exception:
            pass


async def send_message(to: str, subject: str, text: str, html: str | None = None) -> str:
    """Send one message. Returns the normalized recipient.

    Raises EmailDisabledError / EmailNotConfiguredError / EmailRecipientNotAllowedError /
    EmailInvalidError for a refusal the user can act on; transport failures surface
    as EmailError so a caller can queue them.
    """
    if not settings.email_enabled:
        raise EmailDisabledError("email is disabled (EMAIL_ENABLED=false)")
    if not settings.smtp_host.strip():
        raise EmailNotConfiguredError("SMTP_HOST is not set")
    if not (settings.smtp_from.strip() or settings.smtp_user.strip()):
        raise EmailNotConfiguredError("SMTP_FROM (or SMTP_USER) is not set")
    # Cap before parsing: sanitizing a multi-megabyte body on the event loop is
    # the expensive part, and the cap is cheaper than the parse.
    if len(text) > MAX_TEXT_CHARS:
        raise EmailInvalidError(f"text body exceeds {MAX_TEXT_CHARS} characters")
    if html and len(html) > MAX_HTML_CHARS:
        raise EmailInvalidError(f"HTML body exceeds {MAX_HTML_CHARS} characters")
    recipient = normalize_address(to)
    if not is_allowed_recipient(recipient):
        raise EmailRecipientNotAllowedError(
            f"{recipient} is not the household address or in EMAIL_ALLOWED_RECIPIENTS"
        )
    # Validate before handing work to the thread, so a bad header is a refusal
    # rather than a failed send that gets queued and retried forever.
    _build_message(recipient, subject, text, html)

    try:
        await asyncio.wait_for(
            asyncio.to_thread(_send_sync, recipient, subject, text, html),
            timeout=settings.email_timeout + 5,
        )
    except TimeoutError as exc:
        raise EmailTimeoutError(
            "the SMTP server did not answer in time; the message may have been delivered"
        ) from exc
    except EmailError:
        raise
    except Exception as exc:
        raise EmailError(f"SMTP send failed: {exc}") from exc
    return recipient
