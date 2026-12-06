#!/usr/bin/env python3
"""Migrate the existing single brain into the admin's per-user DB (P4 · T4).

The app keeps using the old DB until T3 switches over; this writes a new
`brain/user-<id>.db` encrypted with the admin's data key, verifies every table
count, and leaves the old brain untouched.

    docker exec -it assistant-backend python3 scripts/migrate_brain.py

It asks for the admin's name and password (the data key is unwrapped from the
password). A SQLite backup snapshots the running brain first, so the migration
reads a consistent copy, not the live file.
"""

from __future__ import annotations

import getpass
import json
import shutil
import sys
import tempfile
from pathlib import Path

import sqlcipher3

from assistant.backend.auth.identity import IdentityStore, load_or_create_scheduler_key
from assistant.backend.config import settings
from assistant.backend.db.schema import SCHEMA_SQL

TABLES = [
    "frames", "slots", "slot_history", "associations", "sessions", "episodes",
    "conflicts", "feedback", "frame_embeddings", "episode_embeddings",
    "frame_aliases", "working_memory", "metadata",
]


def _columns(conn, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _copy(src, dst, table: str, where: str = "1=1", params: tuple = ()) -> int:
    cols = [c for c in _columns(dst, table) if c in _columns(src, table)]
    if not cols:
        return 0
    rows = src.execute(
        f"SELECT {', '.join(cols)} FROM {table} WHERE {where}", params
    ).fetchall()
    if rows:
        placeholders = ",".join("?" * len(cols))
        dst.executemany(
            f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({placeholders})",
            rows,
        )
    return len(rows)


def _count(src, dst, table: str, where: str = "1=1", params: tuple = ()) -> tuple[int, int]:
    src_n = src.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
    dst_n = dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return int(src_n), int(dst_n)


def main() -> int:
    if not settings.db_key:
        print("DB_KEY is not set; the existing brain cannot be opened.", file=sys.stderr)
        return 2
    if not settings.identity_key:
        print("IDENTITY_KEY is not set.", file=sys.stderr)
        return 2

    identity = IdentityStore(
        settings.identity_db_path,
        settings.identity_key,
        scheduler_key=load_or_create_scheduler_key(settings.scheduler_key_file),
    )
    name = input("Admin name: ").strip()
    password = getpass.getpass("Admin password: ")
    auth = identity.authenticate(name, password)
    if auth is None:
        print("Wrong name or password.", file=sys.stderr)
        return 1
    account, data_key = auth

    source_path = Path(settings.database_path)
    dest_path = source_path.parent / f"user-{account.id}.db"
    if dest_path.exists():
        print(
            f"{dest_path} already exists. Remove it or use a new account; refusing to "
            "overwrite a brain.",
            file=sys.stderr,
        )
        return 1

    # Consistent snapshot of the running brain, encrypted with the same DB_KEY.
    snapshot = Path(tempfile.mkdtemp(prefix="p4-migrate-")) / "snapshot.db"
    src = sqlcipher3.connect(str(source_path), check_same_thread=False)
    src.execute(f"PRAGMA key = '{settings.db_key}'")
    snap = sqlcipher3.connect(str(snapshot))
    snap.execute(f"PRAGMA key = '{settings.db_key}'")
    src.backup(snap)
    snap.close()
    src.close()

    src = sqlcipher3.connect(str(snapshot), check_same_thread=False)
    src.execute(f"PRAGMA key = '{settings.db_key}'")

    partial = dest_path.with_suffix(".db.migrating")
    partial.unlink(missing_ok=True)
    dst = sqlcipher3.connect(str(partial))
    dst.execute(f"PRAGMA key = '{data_key}'")
    dst.executescript(SCHEMA_SQL)

    # Identity: every existing user account, so owner FKs resolve.
    users = src.execute("SELECT id, name FROM users").fetchall()
    dst.executemany("INSERT INTO users (id, name) VALUES (?, ?)", users)
    # The identity account id is the owner the per-user store will filter by; the
    # old single-user brain may carry a different user id. Make them agree.
    dst.execute(
        "INSERT OR REPLACE INTO users (id, name) VALUES (?, ?)",
        (account.id, account.name),
    )

    frame_ids = [r[0] for r in src.execute("SELECT id FROM frames").fetchall()]
    report: dict[str, dict] = {}
    if frame_ids:
        ph = ",".join("?" * len(frame_ids))
        _copy(src, dst, "frames")
        for table, column in [
            ("slots", "frame_id"), ("slot_history", "frame_id"),
            ("conflicts", "frame_id"), ("frame_embeddings", "frame_id"),
            ("frame_aliases", "frame_id"), ("working_memory", "frame_id"),
        ]:
            _copy(src, dst, table, f"{column} IN ({ph})", tuple(frame_ids))
        _copy(
            src, dst, "associations",
            f"from_frame_id IN ({ph}) AND to_frame_id IN ({ph})",
            tuple(frame_ids) * 2,
        )
        for table, column in [
            ("slots", "frame_id"), ("slot_history", "frame_id"),
            ("conflicts", "frame_id"), ("frame_embeddings", "frame_id"),
            ("frame_aliases", "frame_id"), ("working_memory", "frame_id"),
        ]:
            a, b = _count(src, dst, table, f"{column} IN ({ph})", tuple(frame_ids))
            report[table] = {"source": a, "dest": b, "ok": a == b}
        a, b = _count(
            src, dst, "associations",
            f"from_frame_id IN ({ph}) AND to_frame_id IN ({ph})", tuple(frame_ids) * 2,
        )
        report["associations"] = {"source": a, "dest": b, "ok": a == b}
    a, b = _count(src, dst, "frames")
    report["frames"] = {"source": a, "dest": b, "ok": a == b}
    _copy(src, dst, "sessions")
    a, b = _count(src, dst, "sessions")
    report["sessions"] = {"source": a, "dest": b, "ok": a == b}
    episode_ids = [r[0] for r in src.execute("SELECT id FROM episodes").fetchall()]
    _copy(src, dst, "episodes")
    if episode_ids:
        eph = ",".join("?" * len(episode_ids))
        for table in ("feedback", "episode_embeddings"):
            _copy(src, dst, table, f"episode_id IN ({eph})", tuple(episode_ids))
            a, b = _count(src, dst, table, f"episode_id IN ({eph})", tuple(episode_ids))
            report[table] = {"source": a, "dest": b, "ok": a == b}
    a, b = _count(src, dst, "episodes")
    report["episodes"] = {"source": a, "dest": b, "ok": a == b}
    _copy(src, dst, "metadata")
    a, b = _count(src, dst, "metadata")
    report["metadata"] = {"source": a, "dest": b, "ok": a == b}
    # Everything in the single-user brain belongs to the admin.
    dst.execute("UPDATE frames SET owner_user_id = ?", (account.id,))
    dst.execute("UPDATE sessions SET user_id = ?", (account.id,))
    dst.execute("UPDATE episodes SET user_id = ?", (account.id,))
    dst.commit()

    failed = {t: c for t, c in report.items() if not c["ok"]}
    if failed:
        print("Count mismatch; leaving the partial file for inspection:", file=sys.stderr)
        print(json.dumps(failed, indent=2), file=sys.stderr)
        dst.close()
        src.close()
        return 1
    dst.close()
    src.close()
    partial.rename(dest_path)
    snapshot.unlink(missing_ok=True)
    shutil.rmtree(snapshot.parent, ignore_errors=True)

    print(f"Migrated into {dest_path} for {account.name!r} (id {account.id}).")
    print(json.dumps(report, indent=2))
    print(
        "The old brain is untouched. T3 will switch the app to the per-user DB; "
        "until then the app keeps reading the old one."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
