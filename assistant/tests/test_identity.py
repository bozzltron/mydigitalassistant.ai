"""P4 · T1: accounts, Argon2id passwords, and the wrapped per-user data key."""

from __future__ import annotations

import pytest

from assistant.backend.auth.identity import IdentityStore

KEY = "test-identity-server-key"
SCHED_KEY = b"\x07" * 32


def _store(tmp_path, scheduler_key: bytes | None = SCHED_KEY) -> IdentityStore:
    return IdentityStore(tmp_path / "identity.db", KEY, scheduler_key=scheduler_key)


def test_create_and_authenticate_returns_the_same_data_key(tmp_path):
    store = _store(tmp_path)
    account, data_key, recovery = store.create_account("michael", "correct horse")
    assert account.name == "michael"
    assert account.role == "adult"
    assert len(bytes.fromhex(data_key)) == 32
    assert len(bytes.fromhex(recovery)) == 32

    auth = store.authenticate("michael", "correct horse")
    assert auth is not None
    assert auth[0].id == account.id
    assert auth[1] == data_key, "login must derive the same brain key"


def test_a_wrong_password_does_not_authenticate(tmp_path):
    store = _store(tmp_path)
    store.create_account("michael", "correct horse")
    assert store.authenticate("michael", "wrong") is None
    assert store.authenticate("nobody", "whatever") is None


def test_a_name_is_unique(tmp_path):
    store = _store(tmp_path)
    store.create_account("michael", "one")
    with pytest.raises(ValueError, match="taken"):
        store.create_account("michael", "two")


def test_only_one_admin_can_be_created(tmp_path):
    store = _store(tmp_path)
    store.create_first_admin("michael", "one")
    assert store.admin_exists()
    with pytest.raises(ValueError, match="admin already exists"):
        store.create_first_admin("other", "two")


def test_a_password_change_keeps_the_data_key(tmp_path):
    store = _store(tmp_path)
    _, data_key, _ = store.create_account("michael", "old-pass")

    account, new_key = store.change_password("michael", "old-pass", "new-pass")

    assert new_key == data_key, "no DB rekey: only the wrapping changes"
    assert store.authenticate("michael", "old-pass") is None
    auth = store.authenticate("michael", "new-pass")
    assert auth is not None and auth[1] == data_key
    assert auth[0].id == account.id


def test_a_recovery_key_resets_the_password(tmp_path):
    store = _store(tmp_path)
    _, data_key, recovery = store.create_account("michael", "forgotten")

    account, new_key = store.reset_with_recovery("michael", recovery, "remembered")

    assert new_key == data_key
    assert store.authenticate("michael", "forgotten") is None
    auth = store.authenticate("michael", "remembered")
    assert auth is not None and auth[1] == data_key
    assert auth[0].id == account.id


def test_a_wrong_recovery_key_is_refused(tmp_path):
    store = _store(tmp_path)
    store.create_account("michael", "forgotten")
    with pytest.raises(ValueError, match="recovery"):
        store.reset_with_recovery("michael", "00" * 32, "new")


def test_the_identity_db_is_encrypted(tmp_path):
    store = _store(tmp_path)
    store.create_account("michael", "one")
    store.close()

    import sqlcipher3

    with pytest.raises(sqlcipher3.dbapi2.DatabaseError):
        IdentityStore(tmp_path / "identity.db", "wrong-server-key").count()


def test_a_recovery_reset_does_not_leak_the_old_hash(tmp_path):
    store = _store(tmp_path)
    _, _, recovery = store.create_account("michael", "old")
    before = store._conn.execute(
        "SELECT password_hash FROM users WHERE name = 'michael'"
    ).fetchone()[0]
    store.reset_with_recovery("michael", recovery, "new")
    after = store._conn.execute(
        "SELECT password_hash FROM users WHERE name = 'michael'"
    ).fetchone()[0]
    assert before != after


def test_a_session_resolves_to_its_account_and_revokes(tmp_path):
    store = _store(tmp_path)
    account, _, _ = store.create_account("michael", "one")

    token, max_age = store.create_session(account.id)
    assert max_age == 3600, "a normal session is one hour"

    assert store.resolve_session(token) == account
    store.revoke_session(token)
    assert store.resolve_session(token) is None


def test_remember_me_is_thirty_days(tmp_path):
    store = _store(tmp_path)
    account, _, _ = store.create_account("michael", "one")
    token, max_age = store.create_session(account.id, remember=True)
    assert max_age == 30 * 24 * 3600
    assert store.resolve_session(token) == account


def test_an_idle_session_expires(tmp_path):
    store = _store(tmp_path)
    account, _, _ = store.create_account("michael", "one")
    token, _ = store.create_session(account.id)
    # No real sleeping: an idle cap of zero makes "idle" true immediately.
    store.IDLE_SECONDS = 0
    assert store.resolve_session(token) is None


def test_a_password_change_revokes_existing_sessions(tmp_path):
    store = _store(tmp_path)
    account, _, _ = store.create_account("michael", "old")
    token, _ = store.create_session(account.id)
    store.change_password("michael", "old", "new")
    assert store.resolve_session(token) is None


def test_a_recovery_reset_revokes_existing_sessions(tmp_path):
    store = _store(tmp_path)
    account, _, recovery = store.create_account("michael", "old")
    token, _ = store.create_session(account.id)
    store.reset_with_recovery("michael", recovery, "new")
    assert store.resolve_session(token) is None


def test_the_scheduler_key_unwraps_the_same_data_key(tmp_path):
    store = _store(tmp_path)
    _, data_key, _ = store.create_account("michael", "one")
    assert store.data_key_for_scheduler("michael") == data_key


def test_an_account_without_escrow_is_wrapped_on_next_login(tmp_path):
    # An identity DB created before the scheduler key existed.
    old = IdentityStore(tmp_path / "identity.db", KEY, scheduler_key=None)
    _, data_key, _ = old.create_account("michael", "one")
    old.close()

    store = _store(tmp_path)
    auth = store.authenticate("michael", "one")
    assert auth is not None and auth[1] == data_key
    assert store.data_key_for_scheduler("michael") == data_key, "lazy escrow did not run"


def test_a_wrong_scheduler_key_cannot_unwrap(tmp_path):
    store = _store(tmp_path)
    store.create_account("michael", "one")
    store.close()

    other = IdentityStore(
        tmp_path / "identity.db", KEY, scheduler_key=b"\x08" * 32
    )
    assert other.data_key_for_scheduler("michael") is None


def test_the_scheduler_key_file_is_created_0600_and_reused(tmp_path):
    from assistant.backend.auth.identity import load_or_create_scheduler_key

    path = tmp_path / "brain" / "scheduler.key"
    first = load_or_create_scheduler_key(path)
    assert len(first) == 32
    assert (path.stat().st_mode & 0o777) == 0o600
    assert load_or_create_scheduler_key(path) == first
