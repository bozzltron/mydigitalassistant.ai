"""The CLI's sign-in path under AUTH_ENABLED=true (B-40).

The CLI holds no browser cookie, so it stores the session it gets from
`/auth/login` in a 0600 file keyed by backend URL. These tests pin the round
trip, the cookie being sent on later commands, and logout removing it.
"""

import json

import httpx

from assistant.cli.app import BackendClient


def _client(handler, base_url: str = "http://testserver") -> BackendClient:
    client = BackendClient(base_url)
    client.client = httpx.Client(
        base_url=base_url, transport=httpx.MockTransport(handler)
    )
    return client


def test_login_saves_the_session_cookie(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"user": {"name": "alice"}},
            headers=[("set-cookie", "session_dev=token-123; Path=/; HttpOnly")],
        )

    result = _client(handler).login("alice", "alice-password")

    assert result["user"]["name"] == "alice"
    assert seen["path"] == "/auth/login"
    assert seen["body"] == {
        "name": "alice",
        "password": "alice-password",
        "remember": True,
    }
    saved = json.loads((tmp_path / "sessions.json").read_text())
    assert saved["http://testserver"] == {"session_dev": "token-123"}
    # The raw token is a credential: the file must not be world-readable.
    assert (tmp_path / "sessions.json").stat().st_mode & 0o777 == 0o600


def test_a_saved_cookie_is_sent_by_later_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))
    (tmp_path / "sessions.json").write_text(
        json.dumps({"http://testserver": {"session_dev": "token-123"}})
    )

    client = BackendClient("http://testserver")

    assert client.client.cookies.get("session_dev") == "token-123"


def test_sessions_are_keyed_by_backend_url(tmp_path, monkeypatch):
    """Dev and prod are different backends; one's cookie must not go to the other."""
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {
                "http://dev": {"session_dev": "d"},
                "http://prod": {"session_prod": "p"},
            }
        )
    )

    dev = BackendClient("http://dev")
    prod = BackendClient("http://prod")

    assert dev.client.cookies.get("session_dev") == "d"
    assert dev.client.cookies.get("session_prod") is None
    assert prod.client.cookies.get("session_prod") == "p"


def test_logout_revokes_and_forgets_the_cookie(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))
    (tmp_path / "sessions.json").write_text(
        json.dumps({"http://testserver": {"session_dev": "token-123"}})
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    client = _client(handler)
    client.logout()

    assert seen == ["/auth/logout"]
    assert json.loads((tmp_path / "sessions.json").read_text()) == {}
    assert client.client.cookies.get("session_dev") is None


def test_an_unwritable_session_file_fails_clearly_and_revokes(tmp_path, monkeypatch):
    """A login that cannot persist its cookie must not leave a server session."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(blocker / "sessions.json"))
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/auth/login":
            return httpx.Response(
                200,
                json={"user": {"name": "alice"}},
                headers=[("set-cookie", "session_dev=token-123; Path=/")],
            )
        return httpx.Response(200, json={"status": "ok"})

    import pytest

    with pytest.raises(RuntimeError, match="ASSISTANT_SESSION_FILE"):
        _client(handler).login("alice", "alice-password")

    assert paths == ["/auth/login", "/auth/logout"]


def test_email_test_calls_the_backend_route(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json={"status": "sent", "to": "me@test"})

    result = _client(handler).email_test("me@test")

    assert result["to"] == "me@test"
    assert seen["path"] == "/email/test"


def test_email_test_reports_the_server_error(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "Email is disabled."})

    with pytest.raises(RuntimeError, match="disabled"):
        _client(handler).email_test()


def test_email_test_survives_a_non_json_error_body(tmp_path, monkeypatch):
    """A proxy's HTML error page must read as an error, not a JSON traceback."""
    import pytest

    monkeypatch.setenv("ASSISTANT_SESSION_FILE", str(tmp_path / "sessions.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502, text="<html><body>Bad gateway</body></html>",
            headers={"content-type": "text/html"},
        )

    with pytest.raises(RuntimeError, match="Bad gateway"):
        _client(handler).email_test()
