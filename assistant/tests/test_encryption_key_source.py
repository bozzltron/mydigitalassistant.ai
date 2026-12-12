"""Encryption follows the key a connection has, not a global switch.

Owner decision 2026-12-12: the per-account system derives its key from the
account, and `DB_KEY` stays as the legacy key for installs that have one. Four
properties are pinned here:

1. a per-account key encrypts, whatever `DB_KEY` says;
2. no key but `DB_KEY` present still encrypts (legacy, unchanged);
3. no key and no `DB_KEY` is plain (a fresh install without encryption);
4. a **plain** brain opened with a key is refused, and the error names the
   migration. It must never open plain: that is how the guarantee was lost.
"""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from assistant.backend.config import settings
from assistant.backend.db import sqlcipher

pytest.importorskip("sqlcipher3")

PLAIN_HEADER = b"SQLite format 3\x00"
ACCOUNT_KEY = "ab" * 32
OTHER_KEY = "cd" * 32


def header(path: Path) -> bytes:
    return Path(path).read_bytes()[:16]


def plain_brain(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("create table t (x)")
    conn.commit()
    conn.close()
    return path


def encrypted_brain(path: Path, key: str) -> Path:
    conn = sqlcipher.connect_encrypted(path, key=key)
    conn.execute("create table t (x)")
    conn.commit()
    conn.close()
    return path


@pytest.fixture(autouse=True)
def _fresh_cache():
    sqlcipher._encryption_checked.clear()
    yield
    sqlcipher._encryption_checked.clear()


@pytest.fixture
def no_db_key(monkeypatch):
    monkeypatch.setattr(settings, "db_key", "")


def test_a_per_account_key_encrypts_without_db_key(tmp_path, no_db_key):
    path = tmp_path / "brain.db"

    async def write() -> None:
        db = await sqlcipher.aiosqlite_connect(path, key=ACCOUNT_KEY)
        await db.execute("create table t (x)")
        await db.commit()
        await db.close()

    asyncio.run(write())
    assert header(path) != PLAIN_HEADER, "the account key must encrypt on its own"


def test_the_sync_driver_follows_the_same_rule(tmp_path, no_db_key):
    path = tmp_path / "brain.db"
    conn = sqlcipher.connect(path, key=ACCOUNT_KEY)
    conn.execute("create table t (x)")
    conn.commit()
    conn.close()
    assert header(path) != PLAIN_HEADER


def test_db_key_still_encrypts_when_no_key_is_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_key", OTHER_KEY)
    path = tmp_path / "shared.db"
    conn = sqlcipher.connect(path)
    conn.execute("create table t (x)")
    conn.commit()
    conn.close()
    assert header(path) != PLAIN_HEADER, "a single-brain install is unchanged"


def test_no_key_anywhere_stays_plain(tmp_path, no_db_key):
    path = tmp_path / "brain.db"

    async def write() -> None:
        db = await sqlcipher.aiosqlite_connect(path)
        await db.execute("create table t (x)")
        await db.commit()
        await db.close()

    asyncio.run(write())
    assert header(path) == PLAIN_HEADER


def test_a_plain_brain_with_a_key_is_refused_and_names_the_migration(tmp_path, no_db_key):
    path = plain_brain(tmp_path / "brain.db")

    with pytest.raises(RuntimeError) as excinfo:
        sqlcipher.connect(path, key=ACCOUNT_KEY)

    message = str(excinfo.value)
    assert "NOT encrypted" in message
    assert "this account's key" in message
    assert "db encrypt" in message, "the error has to say how to fix it"
    assert not path.with_suffix(".db-wal").exists()


def test_an_encrypted_brain_with_no_key_says_no_key_rather_than_corruption(tmp_path, no_db_key):
    path = encrypted_brain(tmp_path / "brain.db", ACCOUNT_KEY)

    with pytest.raises(RuntimeError) as excinfo:
        sqlcipher.connect(path)

    message = str(excinfo.value)
    assert "ENCRYPTED" in message
    assert "no key is available" in message
    assert "DB_KEY" in message


def test_the_right_key_opens_the_brain_it_encrypted(tmp_path, no_db_key):
    path = encrypted_brain(tmp_path / "brain.db", ACCOUNT_KEY)
    conn = sqlcipher.connect(path, key=ACCOUNT_KEY)
    assert conn.execute("select count(*) from t").fetchone()[0] == 0
    conn.close()


def test_a_foreign_key_cannot_open_it(tmp_path, no_db_key):
    path = encrypted_brain(tmp_path / "brain.db", ACCOUNT_KEY)
    # The file is encrypted, so the format check passes and SQLCipher rejects the
    # key itself — the at-rest guarantee, not a configuration mismatch.
    conn = sqlcipher.connect(path, key=OTHER_KEY)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("select count(*) from t").fetchone()
    finally:
        conn.close()


async def test_the_backup_route_copies_with_the_stores_key(tmp_path, no_db_key):
    """The route's copy must be encrypted like the brain it copies.

    The earlier version of this test opened an empty file with `store.key` by hand,
    which asserted the rule again rather than the backup path — it passed even if
    the route used DB_KEY.
    """
    import asyncio

    from assistant.backend.main import db_backup
    from assistant.backend.memory.store import MemoryStore

    brain = encrypted_brain(tmp_path / "brain.db", ACCOUNT_KEY)
    store = MemoryStore(str(brain), key=ACCOUNT_KEY)

    result = await db_backup(store=store)
    await asyncio.to_thread(store.close) if hasattr(store, "close") else None

    backup = Path(result["backup_path"])
    assert backup.exists()
    assert header(backup) != PLAIN_HEADER, "the backup must be encrypted"
    # And it must open with the account key, which is the only key it has.
    conn = sqlcipher.connect(backup, key=ACCOUNT_KEY)
    try:
        assert conn.execute("select count(*) from t").fetchone()[0] == 0
    finally:
        conn.close()
