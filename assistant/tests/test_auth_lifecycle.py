"""P4 · T5 — account lifecycle: disable, enable, delete, purge.

The ticket's rule is that a member can be turned off without losing the thing
that makes the household safe: the encrypted brain is kept unless the operator
explicitly purges it, and a disabled account cannot authenticate or keep a
session alive.
"""

import pytest

from assistant.backend.auth.brains import brain_path
from assistant.backend.auth.identity import (
    AccountDisabledError,
    IdentityStore,
)
from assistant.backend.config import settings


@pytest.fixture
def identity(tmp_path):
    return IdentityStore(
        tmp_path / "identity.db", "test-identity-key", scheduler_key=b"k" * 32
    )


def test_a_disabled_account_cannot_sign_in(identity):
    identity.create_account("alice", "alice-password")
    identity.set_disabled("alice", True)

    with pytest.raises(AccountDisabledError):
        identity.authenticate("alice", "alice-password")

    # A wrong password stays indistinguishable from an unknown name, even for a
    # disabled account: only the credential holder learns it is off.
    assert identity.authenticate("alice", "wrong") is None


def test_disabling_revokes_live_sessions(identity):
    account, _, _ = identity.create_account("alice", "alice-password")
    token, _ = identity.create_session(account.id, remember=True)
    assert identity.resolve_session(token) is not None

    identity.set_disabled("alice", True)

    assert identity.resolve_session(token) is None


def test_enable_restores_sign_in(identity):
    identity.create_account("alice", "alice-password")
    identity.set_disabled("alice", True)
    identity.set_disabled("alice", False)

    account, key = identity.authenticate("alice", "alice-password")

    assert account.disabled_at is None
    assert key


def test_recovery_refuses_an_inactive_account(identity):
    identity.create_account("alice", "alice-password")
    _, _, recovery = identity.create_account("bob", "bob-password")
    identity.set_disabled("bob", True)

    with pytest.raises(AccountDisabledError):
        identity.reset_with_recovery("bob", recovery, "new-password")


def test_the_scheduler_list_omits_disabled_accounts(identity):
    identity.create_account("alice", "alice-password")
    identity.create_account("bob", "bob-password")
    identity.set_disabled("alice", True)

    assert [a.name for a in identity.list_accounts()] == ["bob"]
    assert {a.name for a in identity.list_accounts(include_disabled=True)} == {
        "alice",
        "bob",
    }


def test_delete_retires_the_account_and_restore_undoes_it(identity):
    """A plain delete keeps the row: it holds the only wrapped copy of the key."""
    account, _, _ = identity.create_account("alice", "alice-password")
    token, _ = identity.create_session(account.id, remember=True)

    removed = identity.delete_account("alice")

    assert removed.id == account.id
    retired = identity.get_account("alice")
    assert retired is not None and retired.deleted_at
    with pytest.raises(AccountDisabledError):
        identity.authenticate("alice", "alice-password")
    assert identity.resolve_session(token) is None
    assert "alice" not in {a.name for a in identity.list_accounts()}

    identity.restore_account("alice")

    account, key = identity.authenticate("alice", "alice-password")
    assert account.deleted_at is None and account.disabled_at is None
    assert key


def test_restore_does_not_lift_a_separate_admin_disable(identity):
    identity.create_account("alice", "alice-password")
    identity.set_disabled("alice", True)
    identity.delete_account("alice")

    restored = identity.restore_account("alice")

    assert restored.deleted_at is None
    assert restored.disabled_at is not None
    with pytest.raises(AccountDisabledError):
        identity.authenticate("alice", "alice-password")


def test_purge_requires_the_brain_file_to_be_out_of_the_way(identity, tmp_path):
    identity.create_account("alice", "alice-password")
    brain = tmp_path / "user-1.db"
    brain.write_bytes(b"ciphertext")

    with pytest.raises(ValueError, match="still in place"):
        identity.delete_account("alice", purge=True, brain_file=brain)

    # The row and the file are both untouched: no half-done purge.
    assert identity.get_account("alice") is not None
    assert brain.exists()


def test_purge_removes_the_account_and_its_sessions(identity, tmp_path):
    account, _, _ = identity.create_account("alice", "alice-password")
    token, _ = identity.create_session(account.id, remember=True)

    identity.delete_account("alice", purge=True, brain_file=tmp_path / "user-1.db")

    assert identity.get_account("alice") is None
    assert identity.authenticate("alice", "alice-password") is None
    assert identity.resolve_session(token) is None
    assert identity.count() == 0


def test_a_regenerated_scheduler_key_is_rewrapped_at_login(tmp_path):
    """A moved install with a new scheduler.key self-heals on the next login.

    Without this, the old escrow never unwraps again and unattended runs are
    skipped forever.
    """
    path = tmp_path / "identity.db"
    first = IdentityStore(path, "test-key", scheduler_key=b"a" * 32)
    first.create_account("alice", "alice-password")
    first.close()

    second = IdentityStore(path, "test-key", scheduler_key=b"b" * 32)
    assert second.data_key_for_scheduler("alice") is None

    _, key = second.authenticate("alice", "alice-password")

    assert second.data_key_for_scheduler("alice") == key


def test_opening_an_old_identity_db_adds_the_lifecycle_columns(tmp_path):
    """Dev/prod identity DBs predate T5; opening one must not lose a row."""
    import sqlcipher3

    path = tmp_path / "identity.db"
    conn = sqlcipher3.connect(str(path))
    conn.execute("PRAGMA key = 'old-key'")
    conn.execute(
        """CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            display_name TEXT,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'adult',
            password_salt TEXT NOT NULL,
            password_params TEXT NOT NULL,
            wrapped_key_password TEXT NOT NULL,
            password_nonce TEXT NOT NULL,
            wrapped_key_recovery TEXT NOT NULL,
            recovery_nonce TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )"""
    )
    conn.execute(
        "INSERT INTO users (name, password_hash, password_salt, password_params, "
        "wrapped_key_password, password_nonce, wrapped_key_recovery, recovery_nonce) "
        "VALUES ('legacy', 'x', 'x', '{}', 'x', 'x', 'x', 'x')"
    )
    conn.commit()
    conn.close()

    store = IdentityStore(path, "old-key", scheduler_key=b"k" * 32)
    columns = {r[1] for r in store._conn.execute("PRAGMA table_info(users)")}
    assert {"disabled_at", "deleted_at"} <= columns
    assert store.count() == 1


def test_the_cli_keeps_the_brain_unless_purged(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "identity_key", "cli-identity-key")
    monkeypatch.setattr(settings, "identity_db_path", str(tmp_path / "identity.db"))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "assistant.db"))
    monkeypatch.setattr(settings, "scheduler_key_file", str(tmp_path / "scheduler.key"))

    from scripts.auth_admin import main as admin_main

    store = IdentityStore(
        tmp_path / "identity.db", "cli-identity-key", scheduler_key=b"k" * 32
    )
    alice, _, _ = store.create_account("alice", "alice-password")
    bob, _, _ = store.create_account("bob", "bob-password")
    alice_brain = brain_path(alice.id)
    bob_brain = brain_path(bob.id)
    alice_brain.write_bytes(b"alice-ciphertext")
    bob_brain.write_bytes(b"bob-ciphertext")

    assert admin_main(["delete", "--name", "alice"]) == 0
    assert alice_brain.exists(), "a plain delete must keep the encrypted brain"
    assert store.get_account("alice").deleted_at, "the row (and wrapped key) stays"

    assert admin_main(["delete", "--name", "bob", "--purge"]) == 0
    assert not bob_brain.exists(), "--purge must remove the encrypted brain"
    assert store.get_account("bob") is None
    assert not list(tmp_path.glob("user-*.db.purging")), "no purge leftovers"


def test_a_retried_purge_sweeps_an_orphaned_purging_file(tmp_path, monkeypatch):
    """A purge that died between the rename and the row delete leaves residue.

    The file is unreadable (the key row is gone), but a retry must not leave it
    behind forever.
    """
    monkeypatch.setattr(settings, "identity_key", "cli-identity-key")
    monkeypatch.setattr(settings, "identity_db_path", str(tmp_path / "identity.db"))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "assistant.db"))
    monkeypatch.setattr(settings, "scheduler_key_file", str(tmp_path / "scheduler.key"))

    from scripts.auth_admin import main as admin_main

    store = IdentityStore(
        tmp_path / "identity.db", "cli-identity-key", scheduler_key=b"k" * 32
    )
    alice, _, _ = store.create_account("alice", "alice-password")
    path = brain_path(alice.id)
    orphan = path.with_name(path.name + ".purging")
    orphan.write_bytes(b"orphaned-ciphertext")

    assert admin_main(["delete", "--name", "alice", "--purge"]) == 0

    assert store.get_account("alice") is None
    assert not orphan.exists(), "the retry must sweep the orphan"


def _cli_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "identity_key", "cli-identity-key")
    monkeypatch.setattr(settings, "identity_db_path", str(tmp_path / "identity.db"))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "assistant.db"))
    monkeypatch.setattr(settings, "scheduler_key_file", str(tmp_path / "scheduler.key"))
    return IdentityStore(
        tmp_path / "identity.db", "cli-identity-key", scheduler_key=b"k" * 32
    )


def test_the_cli_enable_refuses_a_retired_account(tmp_path, monkeypatch, capsys):
    from scripts.auth_admin import main as admin_main

    store = _cli_env(tmp_path, monkeypatch)
    store.create_account("alice", "alice-password")
    store.delete_account("alice")

    assert admin_main(["enable", "--name", "alice"]) == 1
    assert "retired" in capsys.readouterr().err.lower()


def test_the_cli_warns_when_the_last_admin_is_disabled(tmp_path, monkeypatch, capsys):
    from scripts.auth_admin import main as admin_main

    store = _cli_env(tmp_path, monkeypatch)
    store.create_account("root", "root-password", role="admin")

    assert admin_main(["disable", "--name", "root"]) == 0

    assert "no enabled admin" in capsys.readouterr().err.lower()
