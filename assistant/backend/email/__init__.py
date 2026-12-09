"""P5 — outbound email: the small, safe surface the rest of the app calls.

Nothing here runs unless `EMAIL_ENABLED=true` and SMTP is configured. Every send
is a deliberate egress: the message leaves this machine for the user's provider.
"""

from __future__ import annotations

from assistant.backend.email.sender import (
    EmailDisabledError,
    EmailError,
    EmailInvalidError,
    EmailNotConfiguredError,
    EmailRecipientNotAllowedError,
    EmailTimeoutError,
    is_allowed_recipient,
    send_message,
)

__all__ = [
    "EmailDisabledError",
    "EmailError",
    "EmailInvalidError",
    "EmailNotConfiguredError",
    "EmailRecipientNotAllowedError",
    "EmailTimeoutError",
    "is_allowed_recipient",
    "send_message",
]
