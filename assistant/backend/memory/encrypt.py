"""Encrypt a plain brain in place, with the key it now has.

This exists because of the 2026-12-12 rule change: a connection is encrypted when
it has a key, so a per-account brain that was created while `DB_KEY` was unset is
now a *plain* file holding a key. It must be encrypted before it can be opened,
and the operation has to leave the data intact or not touch it at all.

The shape is export → verify → swap:

1. export the plain database into a sibling file through SQLCipher;
2. open the export with the key and compare `integrity_check` and every table's
   row count against the source;
3. only then rename: original to `<stem>.plain-<timestamp>.db`, export to the
   original path. If the second rename fails, the first is undone.

Nothing happens in place: the original is never written to.
"""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _quote(value: str) -> str:
    """SQL-escape a literal for the ATTACH/PRAGMA statements SQLCipher needs."""
    return "'" + value.replace("'", "''") + "'"


def _tables(conn: Any) -> list[str]:
    """Every real table in the database.

    A hardcoded list silently misses tables added after it was written — `users`,
    `email_outbox` and the chunked embeddings were all absent from the original
    thirteen, so their rows could go missing and the counts still matched.
    """
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return sorted(row[0] for row in rows)


def _counts(conn: Any, tables: list[str] | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables if tables is not None else _tables(conn):
        try:
            counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        except Exception:
            # A table this brain does not have yet: absent on both sides is fine,
            # present on one side only is caught by the comparison.
            counts[table] = -1
    return counts


def _wal_siblings(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]


def encrypt_in_place(path: str | Path, key: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Encrypt `path` with `key`, then swap it in. Returns a summary.

    Raises `FileNotFoundError` for a missing brain, `ValueError` for a file that is
    not a SQLite database, and `RuntimeError` when the export does not match the
    source. A brain that is already encrypted is a no-op with
    `status="already-encrypted"`.
    """
    from assistant.backend.db import sqlcipher

    if not key:
        raise ValueError("A key is required to encrypt a brain.")

    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(f"No brain at {source}")

    state = sqlcipher._looks_encrypted(source)
    if state is None:
        raise ValueError(f"{source} is empty or not a database; refusing to encrypt it.")

    sqlcipher3 = sqlcipher._sqlcipher_module()
    if state is True:
        # "Not plain" is not the same as "this key opens it": a corrupt or foreign
        # file has no plaintext header either. Only a real open proves it, and
        # reporting success on garbage would hide a broken brain.
        probe = sqlcipher3.connect(str(source))
        try:
            probe.execute(f"PRAGMA key = {_quote(key)}")
            if probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok":
                return {"status": "already-encrypted", "path": str(source)}
        except Exception:
            pass
        finally:
            probe.close()
        raise ValueError(
            f"{source} is neither plain SQLite nor a brain this key opens; refusing to "
            "touch it."
        )

    partial = source.with_name(source.name + ".encrypting")
    backup = source.with_name(
        f"{source.stem}.plain-{(now or datetime.now(UTC)).strftime('%Y%m%d-%H%M%S')}"
        f"{source.suffix}"
    )
    partial.unlink(missing_ok=True)

    source_counts: dict[str, int]
    # Opened through SQLCipher, not sqlite3: it reads a plaintext database natively,
    # and `sqlcipher_export` only exists on a SQLCipher connection.
    plain = sqlcipher3.connect(str(source))
    try:
        # Fold the WAL into the main file so the export sees every committed row.
        # busy != 0 means a reader pinned the log and the main file is incomplete:
        # refuse rather than swap in a copy that is silently missing rows.
        busy, _, _ = plain.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy != 0:
            raise RuntimeError("wal_checkpoint busy — stop the backend and retry")
        tables = _tables(plain)
        source_counts = _counts(plain, tables)
        plain.execute(f"ATTACH DATABASE {_quote(str(partial))} AS enc KEY {_quote(key)}")
        plain.execute("SELECT sqlcipher_export('enc')")
        plain.execute("DETACH DATABASE enc")
    finally:
        plain.close()

    exported = sqlcipher3.connect(str(partial))
    try:
        exported.execute(f"PRAGMA key = {_quote(key)}")
        integrity = exported.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"The encrypted export failed integrity_check: {integrity}")
        exported_counts = _counts(exported, tables)
    finally:
        exported.close()

    mismatched = {
        table: (source_counts[table], exported_counts[table])
        for table in source_counts
        if source_counts[table] != exported_counts[table]
    }
    if mismatched:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"The encrypted export does not match the source: {mismatched}")

    # A writer that slipped in after the export would lose its rows when the WAL
    # goes: count once more before touching anything.
    late = sqlcipher3.connect(str(source))
    try:
        if _counts(late, tables) != source_counts:
            partial.unlink(missing_ok=True)
            raise RuntimeError("the brain changed during the export; refusing to swap")
    finally:
        late.close()

    # WAL files belong to the plain database; leaving them beside the encrypted
    # file would make the next open read a stale log.
    for leftover in _wal_siblings(source):
        leftover.unlink(missing_ok=True)

    # Copy, then one atomic replace. Renaming the source aside first left a window
    # with *no* file at the path: a crash there stranded the data in sibling files
    # and the next open created an empty brain over it. With the copy first,
    # `source` is always a complete database — plain until the replace, encrypted
    # after it — and the backup is the plain original either way.
    shutil.copy2(source, backup)
    try:
        os.replace(partial, source)
    except OSError:
        backup.unlink(missing_ok=True)  # the plain original is still at `source`
        raise

    return {
        "status": "encrypted",
        "path": str(source),
        "backup": str(backup),
        "rows": source_counts,
    }
