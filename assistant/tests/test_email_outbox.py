"""P5 — outbox retry/visibility and the two notification composers."""

import pytest

from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import open_checked_db
from assistant.backend.email import notifications
from assistant.backend.email.outbox import (
    drain_outbox,
    due,
    enqueue,
    list_rows,
    mark_failed,
    mark_sent,
)
from assistant.backend.email.sender import EmailError, EmailTimeoutError


@pytest.fixture
def email_on(monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "email_to", "me@test")
    monkeypatch.setattr(settings, "email_allowed_recipients", "")
    monkeypatch.setattr(settings, "email_notify_events", "task_failure,agent_alert")
    monkeypatch.setattr(settings, "email_max_attempts", 5)


async def test_enqueue_due_and_mark_sent(store):
    row_id = await enqueue(store, "me@test", "Hello", "Body")

    rows = await due(store)
    assert [r.id for r in rows] == [row_id]
    assert rows[0].recipient == "me@test"

    await mark_sent(store, row_id)

    assert await due(store) == []
    listed = await list_rows(store)
    assert listed[0]["status"] == "sent" and listed[0]["sent_at"]


async def test_failures_back_off_then_become_failed(store, monkeypatch):
    monkeypatch.setattr(settings, "email_max_attempts", 2)
    row_id = await enqueue(store, "me@test", "Hello", "Body")

    attempts, final = await mark_failed(store, row_id, "connection refused")
    assert (attempts, final) == (1, False)
    assert await due(store) == [], "a retry is not due immediately"

    attempts, final = await mark_failed(store, row_id, "connection refused")

    assert (attempts, final) == (2, True)
    listed = await list_rows(store)
    assert listed[0]["status"] == "failed"
    assert "connection refused" in listed[0]["last_error"]


async def test_drain_sends_due_rows_and_marks_them(store, email_on, monkeypatch):
    sent: list[tuple[str, str]] = []

    async def fake_send(to, subject, body, html=None):
        sent.append((to, subject))
        return to

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", fake_send)
    await enqueue(store, "me@test", "One", "Body")
    await enqueue(store, "me@test", "Two", "Body")

    attempted = await drain_outbox(store)

    assert attempted == 2
    assert sent == [("me@test", "One"), ("me@test", "Two")]
    assert {r["status"] for r in await list_rows(store)} == {"sent"}


async def test_a_row_that_never_sends_raises_a_visible_alert(store, email_on, monkeypatch):
    monkeypatch.setattr(settings, "email_max_attempts", 1)

    async def failing_send(to, subject, body, html=None):
        raise EmailError("smtp is down")

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", failing_send)
    user = await store.create_user("owner")
    await enqueue(store, "me@test", "Doomed", "Body", owner_user_id=user.id)

    await drain_outbox(store)

    listed = await list_rows(store)
    assert listed[0]["status"] == "failed"
    alerts = [a for a in await store.get_alerts(user.id) if a.type == "email_failure"]
    assert len(alerts) == 1
    assert "Doomed" in alerts[0].message


async def test_notifications_queue_the_two_allowed_events(store, email_on):
    user = await store.create_user("owner")

    await notifications.notify_task_failure(store, user.id, "deals", "boom")
    await notifications.notify_agent_alert(store, user.id, "Restock", "deals")

    rows = await list_rows(store)
    subjects = {r["subject"] for r in rows}
    assert subjects == {"Task failed: deals", "Restock"}
    assert all(r["status"] == "pending" for r in rows)


async def test_notifications_respect_the_event_toggle(store, email_on, monkeypatch):
    monkeypatch.setattr(settings, "email_notify_events", "task_failure")
    user = await store.create_user("owner")

    await notifications.notify_agent_alert(store, user.id, "Restock")

    assert await list_rows(store) == []


async def test_notifications_do_nothing_when_email_is_off(store, monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", False)
    user = await store.create_user("owner")

    await notifications.notify_task_failure(store, user.id, "deals", "boom")
    await notifications.notify_agent_alert(store, user.id, "Restock", "text")

    assert await list_rows(store) == []


async def test_draining_is_a_noop_when_email_is_off(store, monkeypatch):
    """Queued mail waits; disabling email must not fail it or raise alerts."""
    await enqueue(store, "me@test", "Later", "Body")
    monkeypatch.setattr(settings, "email_enabled", False)

    assert await drain_outbox(store) == 0

    assert (await list_rows(store))[0]["status"] == "pending"


async def test_a_timeout_is_final_and_not_retried(store, email_on, monkeypatch):
    """An ambiguous timeout must not send a second copy on the retry cycle."""
    async def timeout_send(to, subject, body, html=None):
        raise EmailTimeoutError("late; may have been delivered")

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", timeout_send)
    user = await store.create_user("owner")
    await enqueue(store, "me@test", "Maybe", "Body", owner_user_id=user.id)

    await drain_outbox(store)

    listed = await list_rows(store)
    assert listed[0]["status"] == "failed"
    assert listed[0]["attempts"] == 1
    assert await due(store) == [], "a timeout must not be retried"
    alerts = [a for a in await store.get_alerts(user.id) if a.type == "email_failure"]
    assert any("may have been delivered" in a.message for a in alerts)


async def test_sent_rows_do_not_keep_the_body(store, email_on, monkeypatch):
    async def fake_send(to, subject, body, html=None):
        return to

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", fake_send)
    await enqueue(store, "me@test", "Hello", "Sensitive body", html="<p>x</p>")

    await drain_outbox(store)

    async with open_checked_db(store.db_path, key=store.key) as db:
        rows = await db.execute_fetchall(
            "SELECT status, body, html FROM email_outbox"
        )
    assert rows[0] == ("sent", "", None)


async def test_a_notification_subject_cannot_carry_a_newline(store, email_on):
    user = await store.create_user("owner")

    await notifications.notify_task_failure(store, user.id, "a\nb", "boom")

    row = (await list_rows(store))[0]
    assert "\n" not in row["subject"]


async def test_a_failing_alert_does_not_lose_the_failed_row(
    store, email_on, monkeypatch
):
    """The alert is best-effort; the row is the durable record."""
    monkeypatch.setattr(settings, "email_max_attempts", 1)

    async def failing_send(to, subject, body, html=None):
        raise EmailError("smtp is down")

    async def broken_alert(*args, **kwargs):
        raise RuntimeError("alert DB is down")

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", failing_send)
    monkeypatch.setattr(store, "create_alert", broken_alert)
    user = await store.create_user("owner")
    await enqueue(store, "me@test", "Doomed", "Body", owner_user_id=user.id)

    await drain_outbox(store)  # must not raise

    assert (await list_rows(store))[0]["status"] == "failed"


async def test_the_outbox_worker_drains_a_due_row(store, monkeypatch):
    """Mail runs on its own worker; this is the path that actually sends it."""
    import asyncio

    from assistant.backend.scheduler import runner

    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "email_to", "me@test")

    async def fake_send(to, subject, body, html=None):
        return to

    monkeypatch.setattr("assistant.backend.email.outbox.send_message", fake_send)
    await enqueue(store, "me@test", "Worker", "Body")

    brain = runner.ScheduledBrain(
        label="owner", store=store, orchestrator=None, activate=lambda: None
    )

    async def provide():
        return [brain]

    monkeypatch.setattr(runner, "SHUTDOWN", False)
    task = asyncio.create_task(runner._outbox_worker(provide))
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if (await list_rows(store))[0]["status"] == "sent":
                break
        monkeypatch.setattr(runner, "SHUTDOWN", True)
        await asyncio.wait_for(task, timeout=5)
    finally:
        task.cancel()

    assert (await list_rows(store))[0]["status"] == "sent"


def test_the_task_loop_does_not_drain_the_outbox():
    """Structural pin: the drain moved to its own worker (r-02).

    A slow SMTP host must not delay due tasks, so `_scheduler_loop` must not
    await the drain, and `start_scheduler` must run both.
    """
    import inspect

    from assistant.backend.scheduler import runner

    assert "drain_outbox" not in inspect.getsource(runner._scheduler_loop)
    assert "_outbox_worker" in inspect.getsource(runner.start_scheduler)


async def test_an_alert_email_carries_the_title_not_the_body(store, email_on):
    """Owner ruling: the alert text stays in the app; the inbox gets a pointer."""
    user = await store.create_user("owner")

    await notifications.notify_agent_alert(store, user.id, "Restock", "deals")

    row = (await due(store))[0]
    assert row.subject == "Restock"
    assert "deals" in row.body  # the task name is operational, not the alert text
    assert "open the assistant" in row.body.lower()
