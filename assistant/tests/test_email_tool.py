"""P5 — the send_email tool: gated, allowlisted, and honest about queueing."""

import pytest

from assistant.backend.config import settings
from assistant.backend.email.outbox import list_rows
from assistant.backend.email.sender import (
    EmailError,
    EmailRecipientNotAllowedError,
    EmailTimeoutError,
)
from assistant.backend.pipeline.tool_executor import (
    activate_brain,
    execute_send_email,
)
from assistant.backend.pipeline.tools import builtin_tools


def _names(**kwargs) -> set[str]:
    return {t["function"]["name"] for t in builtin_tools(**kwargs)}


def test_the_tool_is_absent_until_email_is_enabled(monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", False)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    assert "send_email" not in _names()

    monkeypatch.setattr(settings, "email_enabled", True)
    assert "send_email" in _names()

    monkeypatch.setattr(settings, "smtp_host", "")
    assert "send_email" not in _names()


@pytest.fixture
def active_store(store, monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "email_to", "me@test")
    activate_brain(store, None)
    return store


async def test_a_successful_send_is_recorded(active_store, monkeypatch):
    async def fake_send(to, subject, body, html=None):
        return to

    monkeypatch.setattr("assistant.backend.email.send_message", fake_send)

    result = await execute_send_email(
        {"subject": "Hello", "body": "Body"}, "1"
    )

    assert result.success
    assert result.data == {"status": "sent", "to": "me@test"}
    rows = await list_rows(active_store)
    assert rows[0]["status"] == "sent" and rows[0]["subject"] == "Hello"


async def test_a_transport_failure_is_queued_and_reported(active_store, monkeypatch):
    async def failing_send(to, subject, body, html=None):
        raise EmailError("smtp is down")

    monkeypatch.setattr("assistant.backend.email.send_message", failing_send)

    result = await execute_send_email(
        {"subject": "Hello", "body": "Body"}, "1"
    )

    assert result.success
    assert result.data["status"] == "queued"
    rows = await list_rows(active_store)
    assert rows[0]["status"] == "pending"


async def test_a_refused_recipient_is_not_queued(active_store, monkeypatch):
    async def refusing_send(to, subject, body, html=None):
        raise EmailRecipientNotAllowedError("not allowlisted")

    monkeypatch.setattr("assistant.backend.email.send_message", refusing_send)

    result = await execute_send_email(
        {"subject": "Hello", "body": "Body", "to": "someone@else.test"}, "1"
    )

    assert not result.success
    assert "not allowlisted" in result.error
    assert await list_rows(active_store) == []


async def test_an_explicit_recipient_is_passed_through(active_store, monkeypatch):
    seen: list[str] = []

    async def fake_send(to, subject, body, html=None):
        seen.append(to)
        return to

    monkeypatch.setattr("assistant.backend.email.send_message", fake_send)
    monkeypatch.setattr(settings, "email_allowed_recipients", "partner@test")

    await execute_send_email(
        {"subject": "Hello", "body": "Body", "to": "partner@test"}, "1"
    )

    assert seen == ["partner@test"]


async def test_a_timeout_is_reported_and_not_queued(active_store, monkeypatch):
    async def timeout_send(to, subject, body, html=None):
        raise EmailTimeoutError("may have been delivered")

    monkeypatch.setattr("assistant.backend.email.send_message", timeout_send)

    result = await execute_send_email({"subject": "Hello", "body": "Body"}, "1")

    assert not result.success
    assert "not retried" in result.error
    rows = await list_rows(active_store)
    assert rows[0]["status"] == "failed", "a timeout is not a pending retry"
