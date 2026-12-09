"""Per-brain email outbox: queue, retry, and a visible record of every send.

The outbox lives in the account's encrypted brain, so a queued message is
isolated like the rest of that member's data. A row is written before a send
attempt and updated after; a failure is retried with backoff and, at the end,
raised as an in-app alert rather than dropped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import open_checked_db
from assistant.backend.email.sender import (
    EmailError,
    EmailTimeoutError,
    send_message,
)
from assistant.backend.memory.store import MemoryStore

logger = logging.getLogger(__name__)

BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)


@dataclass(frozen=True)
class OutboxRow:
    id: int
    owner_user_id: int | None
    recipient: str
    subject: str
    body: str
    html: str | None
    attempts: int


def _now() -> datetime:
    return datetime.now(UTC)


def _backoff(attempts: int) -> int:
    return BACKOFF_SECONDS[min(max(attempts, 1) - 1, len(BACKOFF_SECONDS) - 1)]


def _open(store: MemoryStore):
    return open_checked_db(store.db_path, key=store.key)


async def enqueue(
    store: MemoryStore,
    to: str,
    subject: str,
    body: str,
    html: str | None = None,
    owner_user_id: int | None = None,
) -> int:
    """Queue a message for immediate delivery by the next drain."""
    async with _open(store) as db:
        cursor = await db.execute(
            "INSERT INTO email_outbox "
            "(owner_user_id, recipient, subject, body, html, status, next_attempt_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (owner_user_id, to, subject, body, html, _now().isoformat()),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def record_sent(
    store: MemoryStore,
    to: str,
    subject: str,
    owner_user_id: int | None = None,
) -> int:
    """Record an inline send (the tool sends immediately, then audits)."""
    now = _now().isoformat()
    async with _open(store) as db:
        cursor = await db.execute(
            "INSERT INTO email_outbox "
            "(owner_user_id, recipient, subject, body, html, status, attempts, "
            "sent_at) VALUES (?, ?, ?, '', NULL, 'sent', 1, ?)",
            (owner_user_id, to, subject, now),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def record_failed(
    store: MemoryStore,
    to: str,
    subject: str,
    error: str,
    owner_user_id: int | None = None,
) -> int:
    """Record an inline send that timed out ambiguously; it is not retried."""
    async with _open(store) as db:
        cursor = await db.execute(
            "INSERT INTO email_outbox "
            "(owner_user_id, recipient, subject, body, html, status, attempts, "
            "last_error) VALUES (?, ?, ?, '', NULL, 'failed', 1, ?)",
            (owner_user_id, to, subject, error[:1000]),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def due(store: MemoryStore, limit: int = 5) -> list[OutboxRow]:
    now = _now().isoformat()
    async with _open(store) as db:
        rows = await db.execute_fetchall(
            "SELECT id, owner_user_id, recipient, subject, body, html, attempts "
            "FROM email_outbox "
            "WHERE status = 'pending' "
            "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY id LIMIT ?",
            (now, limit),
        )
    return [OutboxRow(*row) for row in rows]


async def mark_sent(store: MemoryStore, row_id: int) -> None:
    async with _open(store) as db:
        await db.execute(
            "UPDATE email_outbox SET status = 'sent', sent_at = ?, last_error = NULL, "
            "body = '', html = NULL WHERE id = ?",
            (_now().isoformat(), row_id),
        )
        await db.commit()


async def mark_failed(store: MemoryStore, row_id: int, error: str) -> tuple[int, bool]:
    """Increment attempts; return (attempts, final). A final row is `failed`."""
    async with _open(store) as db:
        await db.execute(
            "UPDATE email_outbox SET attempts = attempts + 1, last_error = ? "
            "WHERE id = ?",
            (error[:1000], row_id),
        )
        rows = await db.execute_fetchall(
            "SELECT attempts FROM email_outbox WHERE id = ?", (row_id,)
        )
        attempts = int(rows[0][0]) if rows else 1
        final = attempts >= max(1, settings.email_max_attempts)
        if final:
            # The audit keeps the recipient/subject/error; the content does not
            # need to live in the brain forever.
            await db.execute(
                "UPDATE email_outbox SET status = 'failed', body = '', html = NULL "
                "WHERE id = ?",
                (row_id,),
            )
        else:
            next_at = (_now() + timedelta(seconds=_backoff(attempts))).isoformat()
            await db.execute(
                "UPDATE email_outbox SET next_attempt_at = ? WHERE id = ?",
                (next_at, row_id),
            )
        await db.commit()
        return attempts, final


async def mark_final(store: MemoryStore, row_id: int, error: str) -> None:
    """Mark a row failed without a retry (an ambiguous timeout)."""
    async with _open(store) as db:
        await db.execute(
            "UPDATE email_outbox SET attempts = attempts + 1, status = 'failed', "
            "body = '', html = NULL, last_error = ?, next_attempt_at = NULL "
            "WHERE id = ?",
            (error[:1000], row_id),
        )
        await db.commit()


async def _alert_final(
    store: MemoryStore, row: OutboxRow, attempts: int, error: Exception | str
) -> None:
    if row.owner_user_id is None:
        return
    try:
        await store.create_alert(
            user_id=row.owner_user_id,
            type="email_failure",
            title="Email could not be sent",
            message=(
                f"To {row.recipient}: {row.subject}\n"
                f"After {attempts} attempts: {error}"
            ),
            severity="warning",
        )
    except Exception as alert_exc:  # an alert must not stop the drain
        logger.warning("Email failure alert failed: %s", alert_exc)


async def list_rows(store: MemoryStore, limit: int = 50) -> list[dict]:
    """Status and error for the caller; the body stays in the brain."""
    async with _open(store) as db:
        rows = await db.execute_fetchall(
            "SELECT id, recipient, subject, status, attempts, last_error, "
            "created_at, sent_at FROM email_outbox ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    keys = (
        "id", "recipient", "subject", "status", "attempts", "last_error",
        "created_at", "sent_at",
    )
    return [dict(zip(keys, row, strict=True)) for row in rows]


async def drain_outbox(store: MemoryStore, limit: int = 5) -> int:
    """Send due rows. Returns how many were attempted.

    Called from the per-account scheduler loop. One transport failure must not
    stop the cycle: the row is retried with backoff, and after the final attempt
    it becomes `failed` and raises an alert for that account.
    """
    if not settings.email_enabled or not settings.smtp_host.strip():
        # Turning email off must not fail or alert on mail queued while it was on;
        # the rows stay pending until it is enabled again.
        return 0
    attempted = 0
    for row in await due(store, limit=limit):
        attempted += 1
        try:
            await send_message(row.recipient, row.subject, row.body, row.html)
        except EmailTimeoutError as exc:
            # Ambiguous: the server may have accepted the message. Retrying would
            # risk a duplicate, so this row is final and the user is told.
            await mark_final(
                store,
                row.id,
                f"timed out; it may have been delivered and was not retried: {exc}",
            )
            logger.warning("Email to %s timed out; not retried", row.recipient)
            await _alert_final(
                store, row, row.attempts + 1, f"timed out; it may have been delivered: {exc}"
            )
        except EmailError as exc:
            attempts, final = await mark_failed(store, row.id, str(exc))
            logger.warning(
                "Email to %s failed (attempt %d/%d): %s",
                row.recipient,
                attempts,
                settings.email_max_attempts,
                exc,
            )
            if final:
                await _alert_final(store, row, attempts, exc)
        else:
            await mark_sent(store, row.id)
            logger.info("Email sent to %s: %s", row.recipient, row.subject)
    return attempted
