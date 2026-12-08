"""P4 · T5 — account lifecycle: disable, enable, delete, purge.

The ticket's rule is that a member can be turned off without losing the thing
that makes the household safe: the encrypted brain is kept unless the operator
explicitly purges it, and a disabled account cannot authenticate or keep a
session alive.
"""

import pytest

from assistant.backend.auth.brains import brain_path
from assistant.backend.auth.identity import AccountDisabledError, IdentityStore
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


def test_purge_removes_the_account_and_its_sessions(identity):
    account, _, _ = identity.create_account("alice", "alice-password")
    token, _ = identity.create_session(account.id, remember=True)

    identity.delete_account("alice", purge=True)

    assert identity.get_account("alice") is None
    assert identity.authenticate("alice", "alice-password") is None
    assert identity.resolve_session(token) is None
    assert identity.count() == 0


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
