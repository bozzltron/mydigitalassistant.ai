"""Automatic notifications for the two events the presence rule allows.

A scheduled task that fails, and a scheduled run where the model raised an
alert: the user was not there to hear it. A task completing is not an alert and
does not email; neither does anything raised during a live conversation.
"""

from __future__ import annotations

import logging

from assistant.backend.config import settings
from assistant.backend.email.outbox import enqueue
from assistant.backend.email.sender import configured
from assistant.backend.memory.store import MemoryStore

logger = logging.getLogger(__name__)

MAX_BODY_CHARS = 5000


def _subject(text: str) -> str:
    """One line: a task name or model-written title may contain a newline."""
    return " ".join((text or "").split())[:200] or "Notification"


def _events() -> set[str]:
    return {
        item.strip().lower()
        for item in (settings.email_notify_events or "").split(",")
        if item.strip()
    }


def enabled_for(event: str) -> bool:
    return bool(
        configured()
        and settings.email_to.strip()
        and event.lower() in _events()
    )


async def _enqueue(
    store: MemoryStore,
    owner_user_id: int,
    subject: str,
    body: str,
) -> None:
    try:
        await enqueue(
            store,
            settings.email_to.strip(),
            _subject(subject),
            body[:MAX_BODY_CHARS],
            owner_user_id=owner_user_id,
        )
    except Exception as exc:  # a notification must never break the run
        logger.warning("Could not queue the notification email: %s", exc)


async def notify_task_failure(
    store: MemoryStore,
    owner_user_id: int,
    task_name: str,
    error: str,
) -> None:
    if not enabled_for("task_failure"):
        return
    await _enqueue(
        store,
        owner_user_id,
        f"Task failed: {_subject(task_name)}",
        (
            f"Your scheduled task '{task_name}' failed to run:\n\n{error}\n\n"
            "It will try again on its next scheduled run."
        ),
    )


async def notify_agent_alert(
    store: MemoryStore,
    owner_user_id: int,
    title: str,
    task_name: str | None = None,
) -> None:
    """Email the title only (owner ruling, 2026-12-08).

    The alert body can carry one member's personal detail, and the household
    inbox may be read by someone else. The title says something needs
    attention; the content stays in the app, where the account boundary is
    enforced.
    """
    if not enabled_for("agent_alert"):
        return
    origin = f" From the scheduled task '{_subject(task_name or '')}'." if task_name else ""
    await _enqueue(
        store,
        owner_user_id,
        title,
        f"A scheduled task raised an alert.{origin} Open the assistant to read it.",
    )
