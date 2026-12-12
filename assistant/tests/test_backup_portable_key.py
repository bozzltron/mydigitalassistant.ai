"""A per-account brain's portable backup is keyed by that account's key.

The portable bundle (JSON tables, AES-GCM) derived its key from `DB_KEY` only and
opened the source database with `encrypted=True`, so with household sign-in it
either refused (no DB_KEY) or opened the account's brain with the shared key and
died on the raw `hmac check failed` that the sqlcipher module exists to translate.
Every in-app brain path already threads the account key; this is the backup family
catching up (backlog B-45).
"""

import sqlite3

import pytest

from assistant.backend.config import settings
from assistant.backend.db import sqlcipher
from assistant.backend.db.schema import init_db
from assistant.backend.memory.backup import (
    _key_id,
    create_encrypted_backup,
    restore_encrypted_backup,
)

pytest.importorskip("sqlcipher3")

ACCOUNT_KEY = "ab" * 32
OTHER_KEY = "cd" * 32


@pytest.fixture(autouse=True)
def _fresh_cache():
    sqlcipher._encryption_checked.clear()
    yield
    sqlcipher._encryption_checked.clear()


@pytest.fixture
def no_db_key(monkeypatch):
    """A household install: no shared DB_KEY at all."""
    monkeypatch.setattr(settings, "db_key", "")


async def _brain_with_a_row(path, key: str) -> None:
    await init_db(str(path), db_key=key)
    conn = sqlcipher.connect(str(path), key=key)
    try:
        conn.execute(
            "INSERT INTO frames (name, type, priority, confidence) "
            "VALUES ('ana', 'entity', 0.5, 0.9)"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_an_account_brain_bundles_and_restores_with_its_own_key(tmp_path, no_db_key):
    brain = tmp_path / "user-1.db"
    await _brain_with_a_row(brain, ACCOUNT_KEY)
    bundle = tmp_path / "user-1.backup.json"

    result = await create_encrypted_backup(bundle, db_path=str(brain), key=ACCOUNT_KEY)

    assert result["key_id"] == _key_id(ACCOUNT_KEY), "the bundle is keyed by the brain's key"
    assert bundle.exists()

    # Restore replaces an existing brain (it renames the target aside first), which
    # is how the app and CLI use it: over the live database, not into a new path.
    restored = tmp_path / "restored.db"
    await init_db(str(restored), db_key=ACCOUNT_KEY)
    await restore_encrypted_backup(bundle, db_path=str(restored), key=ACCOUNT_KEY)

    conn = sqlcipher.connect(str(restored), key=ACCOUNT_KEY)
    try:
        assert conn.execute("SELECT name FROM frames").fetchone()[0] == "ana"
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_the_shared_key_cannot_open_an_account_bundle(tmp_path, no_db_key, monkeypatch):
    brain = tmp_path / "user-1.db"
    await _brain_with_a_row(brain, ACCOUNT_KEY)
    bundle = tmp_path / "user-1.backup.json"
    await create_encrypted_backup(bundle, db_path=str(brain), key=ACCOUNT_KEY)

    restored = tmp_path / "restored.db"
    with pytest.raises(ValueError, match="different key"):
        await restore_encrypted_backup(bundle, db_path=str(restored), key=OTHER_KEY)


@pytest.mark.asyncio
async def test_a_bundle_without_any_key_says_so(tmp_path, no_db_key):
    brain = tmp_path / "brain.db"
    sqlite3.connect(brain).close()

    with pytest.raises(ValueError, match="No key"):
        await create_encrypted_backup(tmp_path / "b.json", db_path=str(brain))
