"""A plain brain can be encrypted in place without losing a row, and only then.

The 2026-12-12 rule change made a per-account brain's key decide encryption. A
brain created while `DB_KEY` was unset is plain but has a key, so it has to be
encrypted before it opens again. These tests pin the properties that make that
safe to run on a real brain: verify before swapping, keep the original, be
idempotent, and touch nothing when the source is unreadable.
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from assistant.backend.config import settings
from assistant.backend.db import sqlcipher
from assistant.backend.memory.encrypt import encrypt_in_place

pytest.importorskip("sqlcipher3")

KEY = "ab" * 32
PLAIN_HEADER = b"SQLite format 3\x00"


def write_plain_brain(path: Path, rows: int = 3) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("create table frames (id integer primary key, payload text)")
    conn.execute("create table slots (id integer primary key, key text, value text)")
    conn.execute("create table metadata (k text, v text)")
    conn.executemany(
        "insert into frames (payload) values (?)", [(f"frame-{i}",) for i in range(rows)]
    )
    conn.executemany(
        "insert into slots (key, value) values (?, ?)",
        [(f"k{i}", f"v{i}") for i in range(rows)],
    )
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


def test_a_plain_brain_becomes_encrypted_with_every_row_kept(tmp_path, no_db_key):
    brain = write_plain_brain(tmp_path / "brain.db")

    result = encrypt_in_place(brain, KEY)

    assert result["status"] == "encrypted"
    assert result["rows"]["frames"] == 3
    assert brain.read_bytes()[:16] != PLAIN_HEADER, "the file on disk is encrypted now"

    conn = sqlcipher.connect(brain, key=KEY)
    assert conn.execute("select count(*) from frames").fetchone()[0] == 3
    assert conn.execute("select count(*) from slots").fetchone()[0] == 3
    conn.close()


def test_the_original_is_kept_beside_it(tmp_path, no_db_key):
    brain = write_plain_brain(tmp_path / "brain.db")
    stamp = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)

    result = encrypt_in_place(brain, KEY, now=stamp)

    backup = Path(result["backup"])
    assert backup.exists()
    assert backup.name == "brain.plain-20261212-093000.db"
    assert backup.read_bytes()[:16] == PLAIN_HEADER, "the backup is the plain original"


def test_it_is_idempotent(tmp_path, no_db_key):
    brain = write_plain_brain(tmp_path / "brain.db")
    encrypt_in_place(brain, KEY)

    again = encrypt_in_place(brain, KEY)

    assert again["status"] == "already-encrypted"
    assert len(list(tmp_path.glob("*.db"))) == 2, "no second backup is written"


def test_a_missing_brain_is_an_error_not_an_empty_file(tmp_path, no_db_key):
    with pytest.raises(FileNotFoundError):
        encrypt_in_place(tmp_path / "nope.db", KEY)


def test_a_file_that_is_not_a_database_is_refused(tmp_path, no_db_key):
    junk = tmp_path / "brain.db"
    junk.write_text("not a database at all, just some text longer than sixteen bytes")

    with pytest.raises(ValueError):
        encrypt_in_place(junk, KEY)


def test_an_empty_key_is_refused(tmp_path, no_db_key):
    brain = write_plain_brain(tmp_path / "brain.db")
    with pytest.raises(ValueError):
        encrypt_in_place(brain, "")


def test_the_wal_is_folded_in_before_the_export(tmp_path, no_db_key):
    """A row committed to the WAL must survive: the export reads the main file."""
    brain = tmp_path / "brain.db"
    conn = sqlite3.connect(brain)
    conn.execute("pragma journal_mode=wal")
    conn.execute("create table frames (id integer primary key, payload text)")
    conn.commit()
    conn.executemany("insert into frames (payload) values (?)", [("wal-row",)])
    conn.commit()  # committed but not checkpointed
    conn.close()

    result = encrypt_in_place(brain, KEY)

    assert result["rows"]["frames"] == 1
    encrypted = sqlcipher.connect(brain, key=KEY)
    assert encrypted.execute("select payload from frames").fetchone()[0] == "wal-row"
    encrypted.close()


def test_a_stale_wal_is_not_left_beside_the_encrypted_brain(tmp_path, no_db_key):
    brain = write_plain_brain(tmp_path / "brain.db")
    stale = brain.with_name(brain.name + "-wal")
    stale.write_bytes(b"stale")

    encrypt_in_place(brain, KEY)

    assert not stale.exists(), "a stale WAL beside the encrypted file corrupts the next open"


def test_a_failed_swap_leaves_the_plain_brain_openable_at_its_path(
    tmp_path, no_db_key, monkeypatch
):
    """F2: a crash at the replace must not strand the data off the path.

    The old swap renamed the source aside and then renamed the export in; a crash
    between the two left *no file* at the brain path, and the next init_db created
    a fresh empty brain there. Copy-and-replace keeps a complete database at the
    path at every instant — this injects the replace failure and checks it.
    """
    import assistant.backend.memory.encrypt as encrypt_mod

    brain = write_plain_brain(tmp_path / "brain.db")

    def boom(src, dst):
        raise OSError("simulated crash at the replace")

    monkeypatch.setattr(encrypt_mod.os, "replace", boom)

    with pytest.raises(OSError, match="simulated crash"):
        encrypt_in_place(brain, KEY)

    assert brain.read_bytes()[:16] == PLAIN_HEADER, "the plain brain is no longer at its path"
    conn = sqlite3.connect(brain)
    try:
        rows = conn.execute("select count(*) from frames").fetchone()[0]
    finally:
        conn.close()
    assert rows == 3, "rows lost when the replace failed"
    # The handled failure removes the copy it had just made.
    assert not list(tmp_path.glob("brain.plain-*.db"))


def test_a_row_written_during_the_export_aborts_rather_than_being_lost(
    tmp_path, no_db_key, monkeypatch
):
    """F2: a writer that lands after the export would lose its rows to the swap.

    The re-count just before the swap is what catches it; this injects a commit
    between the export and that count and asserts the abort and the kept row.
    """
    import assistant.backend.memory.encrypt as encrypt_mod

    brain = write_plain_brain(tmp_path / "brain.db")
    original_counts = encrypt_mod._counts
    calls = {"n": 0}

    def counts_with_a_late_writer(conn, tables):
        calls["n"] += 1
        result = original_counts(conn, tables)
        if calls["n"] == 2:  # exported_counts: after the export, before the re-count
            late = sqlite3.connect(str(brain))
            late.execute("insert into frames (payload) values ('late-writer')")
            late.commit()
            late.close()
        return result

    monkeypatch.setattr(encrypt_mod, "_counts", counts_with_a_late_writer)

    with pytest.raises(RuntimeError, match="changed during the export"):
        encrypt_in_place(brain, KEY)

    assert brain.read_bytes()[:16] == PLAIN_HEADER, "the brain was swapped despite the late write"
    conn = sqlite3.connect(brain)
    try:
        rows = conn.execute("select count(*) from frames").fetchone()[0]
    finally:
        conn.close()
    assert rows == 4, "the row committed during the export was lost"
