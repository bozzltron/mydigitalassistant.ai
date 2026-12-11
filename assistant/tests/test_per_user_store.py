"""P4 · T3 — per-account brains: routing, isolation, and the tool binding.

The ticket's claim is that a request is served from the signed-in member's own
encrypted DB, and that no route can be made to read another member's. These
tests exercise the wiring end to end (TestClient + lifespan + identity DB), not
just the factory: a `get_store` that resolves the session is the only thing
standing between a route and the wrong file.
"""

import asyncio
import sqlite3
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from assistant.backend import main as main_mod
from assistant.backend.auth.brains import BrainRegistry, brain_path, scheduler_brains
from assistant.backend.auth.identity import IdentityStore
from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import open_checked_db
from assistant.backend.memory.consolidate import run_consolidation
from assistant.backend.memory.store import MemoryStore
from assistant.backend.pipeline.tool_executor import (
    _current_store,
    activate_brain,
)
from assistant.backend.scheduler.runner import _backup_db
from assistant.tests.conftest import requires_db_key


class _Stub:
    """Stands in for the shared LLM client / search tool (never called)."""

    def __init__(self, label: str = "stub") -> None:
        self.label = label


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Two accounts on a throwaway identity DB and a throwaway brain directory."""
    identity = IdentityStore(
        tmp_path / "identity.db", "test-identity-key", scheduler_key=b"k" * 32
    )
    a, key_a, _ = identity.create_account("alice", "alice-password")
    b, key_b, _ = identity.create_account("bob", "bob-password")

    monkeypatch.setattr(main_mod, "_identity_store", identity)
    monkeypatch.setattr(main_mod, "_session_keys", {})
    monkeypatch.setattr(main_mod, "_login_attempts", {})
    monkeypatch.setattr(main_mod, "_turn_progress", {})
    monkeypatch.setattr(main_mod, "_turn_owners", {})
    monkeypatch.setattr(main_mod, "_turn_tasks", {})
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    monkeypatch.setattr(settings, "identity_db_path", str(tmp_path / "identity.db"))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "assistant.db"))

    return {
        "identity": identity,
        "a": a,
        "b": b,
        "key_a": key_a,
        "key_b": key_b,
        "tmp_path": tmp_path,
    }


def _login(client: TestClient, name: str, password: str) -> None:
    r = client.post("/auth/login", json={"name": name, "password": password})
    assert r.status_code == 200, r.text


# --- The route gate -------------------------------------------------------


def test_a_request_without_a_session_is_refused(env):
    """Auth on, no cookie: every data route is 401, not the shared brain."""
    with TestClient(main_mod.app) as client:
        assert client.get("/db/size").status_code == 401
        assert client.get("/memory/frames").status_code == 401
        # The shell and the login endpoint stay reachable, or nobody could sign in.
        assert client.get("/auth/me").status_code == 200
        assert client.get("/chat-ui").status_code == 200


def test_the_session_selects_that_accounts_brain(env):
    """The signed-in member's file is the one the route reads."""
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        size = client.get("/db/size")
        assert size.status_code == 200
        assert size.json()["path"].endswith(f"user-{env['a'].id}.db")

        client.post("/auth/logout")
        _login(client, "bob", "bob-password")
        size = client.get("/db/size")
        assert size.status_code == 200
        assert size.json()["path"].endswith(f"user-{env['b'].id}.db")


def test_the_session_cookie_name_is_per_environment(env, monkeypatch):
    """Dev and prod are both https://localhost; cookies are scoped by host.

    With one name, signing in to :8443 overwrites the cookie :8444 depends on
    (and vice versa), so clicking through both environments looks like being
    logged out constantly. Each environment must name its own cookie.
    """
    monkeypatch.setattr(settings, "session_cookie_name", "session_dev")
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        assert client.cookies.get("session_dev")
        assert client.cookies.get("session") is None
        # The data route reads the same named cookie: a live session, not a 401.
        assert client.get("/db/size").status_code == 200


def test_a_live_session_survives_a_backend_restart(env):
    """Remember-me outlives the process: a valid session recovers its key.

    The unwrapped key is memory-only, so a rebuild/restart empties the cache.
    The session row and cookie survive; the host escrow (which already opens
    this brain for unattended runs) recovers the key for that same account.
    """
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        assert client.get("/db/size").status_code == 200

        # A restart: the in-memory key cache is gone, the cookie is not.
        main_mod._session_keys.clear()

        again = client.get("/db/size")
        assert again.status_code == 200
        assert again.json()["path"].endswith(f"user-{env['a'].id}.db")
        # The recovered key is cached again for the rest of the session.
        assert main_mod.session_data_key(client.cookies.get("session"))


def test_without_the_escrow_a_restart_asks_for_the_password(env, monkeypatch):
    """No escrow means no recovery: a 401, never an unopened brain served."""
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        assert client.get("/db/size").status_code == 200

        main_mod._session_keys.clear()
        monkeypatch.setattr(
            env["identity"], "data_key_for_scheduler", lambda name: None
        )

        assert client.get("/db/size").status_code == 401


def test_one_members_memory_is_invisible_to_another(env):
    """A row written by alice is not in bob's brain, through the same API."""
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        assert client.post("/users", params={"name": "alices_contact"}).status_code == 200
        alice_users = {u["name"] for u in client.get("/users").json()}
        assert "alices_contact" in alice_users

        client.post("/auth/logout")
        _login(client, "bob", "bob-password")
        bob_users = {u["name"] for u in client.get("/users").json()}
        assert "alices_contact" not in bob_users


def test_a_failed_brain_open_does_not_fall_back_to_the_shared_brain(env, monkeypatch):
    """A brain that cannot open is an error, never the legacy file.

    This is the failure mode the whole ticket exists to close: quietly serving
    the old shared brain would show one member another's memory. The failure is
    reported at sign-in, and the session it created is revoked rather than left
    signed in to a brain that does not work.
    """
    async def explode(self, account_id, key, account_name):
        raise RuntimeError("cannot open")

    monkeypatch.setattr(BrainRegistry, "get", explode)
    with TestClient(main_mod.app) as client:
        r = client.post(
            "/auth/login", json={"name": "alice", "password": "alice-password"}
        )
        assert r.status_code == 500
        assert "could not be opened" in r.json()["detail"]
        # No half-signed-in session survives the failure.
        assert client.get("/auth/me").json()["user"] is None
        assert client.get("/memory/frames").status_code == 401


# --- The factory and the tool binding ------------------------------------


@pytest.mark.asyncio
@requires_db_key
async def test_a_brain_is_unreadable_with_another_accounts_key(env):
    """The at-rest guarantee: the file plus a different key does not open."""
    registry = BrainRegistry(llm_client=_Stub(), search_tool=_Stub())
    a = await registry.get(env["a"].id, env["key_a"], "alice")
    b = await registry.get(env["b"].id, env["key_b"], "bob")
    assert a.store.db_path != b.store.db_path

    foreign = MemoryStore(a.store.db_path, key=env["key_b"])
    with pytest.raises(sqlite3.DatabaseError):
        await foreign.list_users()

    await registry.close_all()


@pytest.mark.asyncio
async def test_a_new_brain_is_seeded_with_the_identity_id_as_owner(env):
    """The brain-local user id is the identity id, so the UI's account agrees."""
    registry = BrainRegistry(llm_client=_Stub(), search_tool=_Stub())
    brain = await registry.get(env["b"].id, env["key_b"], "bob")
    users = await brain.store.list_users()
    assert [u.id for u in users] == [env["b"].id]
    await registry.close_all()


@pytest.mark.asyncio
async def test_tool_context_follows_the_task_not_the_process(env):
    """Two accounts in flight at once keep their own store in the tools."""
    a = MemoryStore(str(env["tmp_path"] / "a.db"), key=env["key_a"])
    b = MemoryStore(str(env["tmp_path"] / "b.db"), key=env["key_b"])

    async def alice() -> int | None:
        activate_brain(a, None)
        await asyncio.sleep(0)
        return id(_current_store())

    async def bob() -> int | None:
        activate_brain(b, None)
        await asyncio.sleep(0)
        return id(_current_store())

    seen_a, seen_b = await asyncio.gather(alice(), bob())
    assert seen_a == id(a)
    assert seen_b == id(b)


@pytest.mark.asyncio
async def test_scheduler_provider_opens_one_brain_per_account(env):
    """Unattended runs iterate accounts with each account's escrow key."""

    @dataclass
    class _FakeBrain:
        account_id: int
        key: str
        store: object = None
        orchestrator: object = None

        def activate(self) -> None:
            pass

    class _Registry:
        def __init__(self):
            self.calls: list[tuple[int, str]] = []

        async def get(self, account_id, key, name):
            self.calls.append((account_id, key))
            return _FakeBrain(account_id, key)

    registry = _Registry()
    provide = scheduler_brains(registry, env["identity"])
    brains = await provide()

    assert {b.label for b in brains} == {"alice", "bob"}
    keys = dict(registry.calls)
    assert keys[env["a"].id] == env["key_a"]
    assert keys[env["b"].id] == env["key_b"]
    assert brain_path(env["a"].id).name == f"user-{env['a'].id}.db"


@pytest.mark.asyncio
@requires_db_key
async def test_a_per_user_backup_is_written_with_the_account_key(env):
    """The backup path takes the brain's own key, not the shared DB_KEY."""
    registry = BrainRegistry(llm_client=_Stub(), search_tool=_Stub())
    brain = await registry.get(env["a"].id, env["key_a"], "alice")

    backup = await _backup_db(brain.store.db_path, "probe", brain.store.key)
    async with open_checked_db(str(backup), key=env["key_a"]) as db:
        rows = await db.execute_fetchall("SELECT count(*) FROM frames")
        assert rows[0][0] == 0

    with pytest.raises(sqlite3.DatabaseError):
        async with open_checked_db(str(backup), key=env["key_b"]) as db:
            await db.execute_fetchall("SELECT count(*) FROM frames")

    await registry.close_all()


@pytest.mark.asyncio
@requires_db_key
async def test_consolidation_opens_a_per_user_brain_with_its_key(env):
    """A merge plan is readable with the account key and refuses another."""
    registry = BrainRegistry(llm_client=_Stub(), search_tool=_Stub())
    brain = await registry.get(env["a"].id, env["key_a"], "alice")
    await brain.store.create_frame("Alpha Beta", "entity")
    await brain.store.create_frame("alpha_beta", "entity")

    report = await run_consolidation(
        brain.store.db_path, dry_run=True, db_key=env["key_a"]
    )
    assert len(report.planned_merges) == 1

    with pytest.raises(sqlite3.DatabaseError):
        await run_consolidation(
            brain.store.db_path, dry_run=True, db_key=env["key_b"]
        )

    await registry.close_all()


@pytest.mark.asyncio
async def test_a_background_turn_inherits_the_activated_brain(env):
    """`create_task` copies the context, so a detached turn keeps its account.

    `/chat/stream` runs the turn in a task that outlives the connection (a page
    refresh must not lose the answer). That task is created after the
    dependency activated the brain, and must keep that brain even if another
    request activates a different one afterwards.
    """
    a = MemoryStore(str(env["tmp_path"] / "a2.db"), key=env["key_a"])
    b = MemoryStore(str(env["tmp_path"] / "b2.db"), key=env["key_b"])

    activate_brain(a, None)

    async def turn() -> int | None:
        await asyncio.sleep(0.01)
        return id(_current_store())

    task = asyncio.create_task(turn())
    activate_brain(b, None)  # another request's task, same process
    assert await task == id(a)
    assert _current_store() is b


def test_a_member_cannot_poll_or_stop_another_members_turn(env):
    """Turn ids are client-supplied: possession is not proof of ownership."""
    import time

    with TestClient(main_mod.app) as client:
        _login(client, "bob", "bob-password")
        main_mod._turn_progress["t-shared"] = {
            "stage": "thinking",
            "detail": "",
            "started_at": time.time(),
            "done": False,
        }
        main_mod._turn_owners["t-shared"] = env["a"].id

        assert client.get("/chat/status/t-shared").status_code == 404
        assert client.post("/chat/cancel/t-shared").status_code == 404

        main_mod._turn_owners["t-shared"] = env["b"].id
        assert client.get("/chat/status/t-shared").status_code == 200


@pytest.mark.asyncio
async def test_the_scheduler_provider_skips_a_disabled_account(env):
    """A disabled member's unattended runs stop; the others keep going."""
    env["identity"].set_disabled("alice", True)

    class _FakeBrain:
        store = object()
        orchestrator = object()

        def activate(self) -> None:
            pass

    class _Registry:
        async def get(self, account_id, key, name):
            return _FakeBrain()

    brains = await scheduler_brains(_Registry(), env["identity"])()

    assert [b.label for b in brains] == ["bob"]


@pytest.mark.asyncio
async def test_one_unopenable_brain_does_not_stop_the_others(env):
    """A corrupt/rekeyed file must not take the household's scheduler down.

    The module promises that one member's problem is skipped. Before the
    per-account try, an exception from `registry.get` aborted the whole cycle,
    so *nobody's* due tasks or housekeeping ran — every 30 seconds.
    """
    class _FakeBrain:
        store = object()
        orchestrator = object()

        def activate(self) -> None:
            pass

    class _Registry:
        async def get(self, account_id, key, name):
            if account_id == env["a"].id:
                raise RuntimeError("file is not a database")
            return _FakeBrain()

    brains = await scheduler_brains(_Registry(), env["identity"])()

    assert [b.label for b in brains] == ["bob"]


def test_a_disabled_account_is_refused_at_login(env):
    """Disabling is an auth decision: 403, not a wrong-password 401."""
    env["identity"].set_disabled("alice", True)
    with TestClient(main_mod.app) as client:
        r = client.post(
            "/auth/login", json={"name": "alice", "password": "alice-password"}
        )
        assert r.status_code == 403
        assert "not active" in r.json()["detail"].lower()


def test_disabling_ends_a_live_session(env):
    """A session open when the account is disabled stops working immediately."""
    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        assert client.get("/db/size").status_code == 200

        env["identity"].set_disabled("alice", True)

        assert client.get("/db/size").status_code == 401


def test_the_turn_chain_writes_to_the_session_account(env, monkeypatch):
    """Request → dependency → background turn keeps the account, end to end.

    Two members post `/chat/stream`. The stub orchestrator writes a frame named
    for the account, and the frame is visible only through that member's session.
    This covers the half the unit tests cannot: the context the FastAPI
    dependency activated is the one `asyncio.create_task(run_turn())` inherits.
    """
    from assistant.backend.auth.brains import brain_path
    from assistant.backend.db.schema import init_db

    class _StubOrch:
        def __init__(self, account_id: int, store: MemoryStore):
            self.account_id = account_id
            self.store = store

        async def chat_stream(self, request, progress=None):
            await self.store.create_frame(f"turn_{self.account_id}", "event")
            if False:  # pragma: no cover - makes this an async generator
                yield None

    class _StubBrain:
        def __init__(self, account_id: int, key: str):
            self.account_id = account_id
            self.store = MemoryStore(str(brain_path(account_id)), key=key)
            self.orchestrator = _StubOrch(account_id, self.store)

        def activate(self) -> None:
            activate_brain(self.store, self.orchestrator)

    async def fake_get(account_id, key, name):
        await init_db(str(brain_path(account_id)), db_key=key)
        return _StubBrain(account_id, key)

    with TestClient(main_mod.app) as client:
        monkeypatch.setattr(main_mod._state["brains"], "get", fake_get)

        _login(client, "alice", "alice-password")
        assert (
            client.post(
                "/chat/stream",
                json={"user_id": env["a"].id, "message": "hello", "turn_id": "t1"},
            ).status_code
            == 200
        )
        alice = {f["name"] for f in client.get("/memory/frames").json()}
        assert "turn_1" in alice and "turn_2" not in alice

        client.post("/auth/logout")
        _login(client, "bob", "bob-password")
        assert (
            client.post(
                "/chat/stream",
                json={"user_id": env["b"].id, "message": "hello", "turn_id": "t2"},
            ).status_code
            == 200
        )
        bob = {f["name"] for f in client.get("/memory/frames").json()}
        assert "turn_2" in bob and "turn_1" not in bob


def test_email_test_is_gated_and_disabled_by_default(env, monkeypatch):
    """The route needs a session and refuses while email is off."""
    with TestClient(main_mod.app) as client:
        assert client.post("/email/test").status_code == 401

        _login(client, "alice", "alice-password")
        monkeypatch.setattr(settings, "email_enabled", False)
        r = client.post("/email/test")
        assert r.status_code == 400
        assert "disabled" in r.json()["detail"].lower()


def test_email_test_sends_and_appears_in_the_outbox(env, monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "email_to", "me@test")
    monkeypatch.setattr(main_mod, "_email_test_times", {})

    async def fake_send(to, subject, body, html=None):
        return to

    monkeypatch.setattr("assistant.backend.email.send_message", fake_send)

    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        r = client.post("/email/test")
        assert r.status_code == 200
        assert r.json() == {"status": "sent", "to": "me@test"}

        rows = client.get("/email/outbox").json()["rows"]
        assert rows[0]["status"] == "sent"
        assert rows[0]["subject"] == "MyDigitalAssistant test email"

        # A second immediate test is rate-limited.
        assert client.post("/email/test").status_code == 429


def test_a_recipient_outside_the_allowlist_is_refused_by_the_route(env, monkeypatch):
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_from", "Assistant <assistant@test>")
    monkeypatch.setattr(settings, "email_to", "me@test")
    monkeypatch.setattr(settings, "email_allowed_recipients", "")
    monkeypatch.setattr(main_mod, "_email_test_times", {})

    with TestClient(main_mod.app) as client:
        _login(client, "alice", "alice-password")
        r = client.post("/email/test", params={"to": "someone@else.test"})
        assert r.status_code == 400
        assert "allow" in r.json()["detail"].lower()
