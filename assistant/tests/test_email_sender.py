"""P5 — sender and HTML sanitizer.

No test here touches the network: `smtplib.SMTP`/`SMTP_SSL` are replaced with a
recorder, so the message shape, the TLS choice and the refusals are what is
being measured.
"""

import pytest

from assistant.backend.config import settings
from assistant.backend.email.html_sanitize import sanitize_html
from assistant.backend.email.sender import (
    EmailDisabledError,
    EmailInvalidError,
    EmailNotConfiguredError,
    EmailRecipientNotAllowedError,
    EmailTimeoutError,
    is_allowed_recipient,
    send_message,
)


class FakeSMTP:
    last = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.login_args = None
        self.message = None
        self.quit_called = False
        self.secure = isinstance(self, FakeSMTPSSL)
        FakeSMTP.last = self

    def ehlo(self):
        pass

    def starttls(self, context=None):
        self.started_tls = context is not None

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, message):
        self.message = message

    def quit(self):
        self.quit_called = True


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setattr("assistant.backend.email.sender.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr(
        "assistant.backend.email.sender.smtplib.SMTP_SSL", FakeSMTPSSL
    )
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_port", 587)
    monkeypatch.setattr(settings, "smtp_user", "user@test")
    monkeypatch.setattr(settings, "smtp_password", "secret")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "smtp_tls", "starttls")
    monkeypatch.setattr(settings, "email_to", "me@test")
    monkeypatch.setattr(settings, "email_allowed_recipients", "")
    monkeypatch.setattr(settings, "email_timeout", 5.0)
    FakeSMTP.last = None


async def test_a_plain_text_send_uses_starttls_and_the_configured_identity(smtp):
    recipient = await send_message("me@test", "Hello", "The body")

    assert recipient == "me@test"
    server = FakeSMTP.last
    assert server.host == "smtp.test" and server.port == 587
    assert server.started_tls
    assert server.login_args == ("user@test", "secret")
    assert server.quit_called
    message = server.message
    assert message["To"] == "me@test"
    assert message["From"] == "Assistant <assistant@test>"
    assert message["Subject"] == "Hello"
    assert message.get_content_type() == "text/plain"
    assert "The body" in message.get_content()


async def test_an_html_send_carries_both_parts_and_sanitizes(smtp):
    await send_message(
        "me@test",
        "Report",
        "Plain version",
        html=(
            "<h1>Report</h1><script>alert(1)</script>"
            "<img src='https://tracker.test/p.gif'>"
            "<a href='https://example.test'>link</a>"
        ),
    )

    message = FakeSMTP.last.message
    assert message.is_multipart()
    parts = message.get_payload()
    types = [p.get_content_type() for p in parts]
    assert types == ["text/plain", "text/html"]
    assert "Plain version" in parts[0].get_content()
    html = parts[1].get_content()
    assert "<h1>Report</h1>" in html
    assert "script" not in html and "img" not in html
    assert 'href="https://example.test"' in html


def test_the_sanitizer_keeps_the_allowlist_and_drops_everything_else():
    cleaned = sanitize_html(
        "<p>Hi <b>there</b></p><style>x</style><script>y</script>"
        "<img src='https://x'>"
        "<a href='javascript:alert(1)'>bad</a>"
        "<a href='https://ok.test'>ok</a>"
    )
    assert "<p>Hi <b>there</b></p>" in cleaned
    assert "script" not in cleaned and "style" not in cleaned
    assert "img" not in cleaned
    assert "javascript" not in cleaned
    assert '<a href="https://ok.test">ok</a>' in cleaned


async def test_a_recipient_outside_the_allowlist_is_refused(smtp):
    with pytest.raises(EmailRecipientNotAllowedError):
        await send_message("someone@else.test", "Hello", "Body")

    assert FakeSMTP.last is None


async def test_an_allowlisted_extra_recipient_is_accepted(smtp, monkeypatch):
    monkeypatch.setattr(settings, "email_allowed_recipients", "partner@test, kid@test")

    assert is_allowed_recipient("partner@test")
    assert is_allowed_recipient("ME@test")
    assert not is_allowed_recipient("someone@else.test")

    await send_message("partner@test", "Hello", "Body")
    assert FakeSMTP.last.message["To"] == "partner@test"


async def test_email_disabled_refuses_before_touching_smtp(smtp, monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", False)

    with pytest.raises(EmailDisabledError):
        await send_message("me@test", "Hello", "Body")

    assert FakeSMTP.last is None


async def test_plaintext_tls_is_refused_off_loopback(smtp, monkeypatch):
    monkeypatch.setattr(settings, "smtp_tls", "none")

    with pytest.raises(EmailNotConfiguredError):
        await send_message("me@test", "Hello", "Body")


async def test_plaintext_tls_is_allowed_on_loopback(smtp, monkeypatch):
    monkeypatch.setattr(settings, "smtp_tls", "none")
    monkeypatch.setattr(settings, "smtp_host", "127.0.0.1")

    await send_message("me@test", "Hello", "Body")

    assert FakeSMTP.last is not None
    assert not FakeSMTP.last.started_tls


async def test_ssl_mode_uses_smtp_ssl(smtp, monkeypatch):
    monkeypatch.setattr(settings, "smtp_tls", "ssl")
    monkeypatch.setattr(settings, "smtp_port", 465)

    await send_message("me@test", "Hello", "Body")

    assert FakeSMTP.last.secure
    assert not FakeSMTP.last.started_tls


async def test_a_subject_with_a_newline_is_refused(smtp):
    with pytest.raises(EmailInvalidError):
        await send_message("me@test", "Hello\nBcc: victim@test", "Body")


async def test_an_oversized_body_is_refused(smtp):
    with pytest.raises(EmailInvalidError):
        await send_message("me@test", "Hello", "x" * 100_001)


async def test_the_html_cap_is_checked_before_sanitizing(smtp, monkeypatch):
    called: list[str] = []

    def spy(raw):
        called.append(raw)
        return raw

    monkeypatch.setattr("assistant.backend.email.sender.sanitize_html", spy)

    with pytest.raises(EmailInvalidError, match="HTML body"):
        await send_message("me@test", "Hi", "Body", html="x" * 200_001)

    assert called == [], "a huge body must be refused before the parser runs"


async def test_a_lone_surrogate_is_a_clean_refusal(smtp):
    with pytest.raises(EmailInvalidError):
        await send_message("me@test", "Hi", "bad\ud800")


async def test_an_empty_text_body_is_refused(smtp):
    with pytest.raises(EmailInvalidError, match="plain-text body"):
        await send_message("me@test", "Hi", "", html="<p>x</p>")


async def test_a_missing_sender_identity_is_not_configured(smtp, monkeypatch):
    monkeypatch.setattr(settings, "smtp_from", "")
    monkeypatch.setattr(settings, "smtp_user", "")

    with pytest.raises(EmailNotConfiguredError, match="SMTP_FROM"):
        await send_message("me@test", "Hi", "Body")


async def test_a_timeout_is_distinguished_from_other_failures(smtp, monkeypatch):
    def hung(*args, **kwargs):
        raise TimeoutError

    # The worker thread reports a hung server as TimeoutError.
    monkeypatch.setattr("assistant.backend.email.sender._send_sync", hung)

    with pytest.raises(EmailTimeoutError):
        await send_message("me@test", "Hi", "Body")
