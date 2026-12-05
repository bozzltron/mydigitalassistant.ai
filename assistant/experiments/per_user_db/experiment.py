#!/usr/bin/env python3
"""T0 spike: split a brain copy into one encrypted DB per user.

Pre-registered in `plan.md`. The live brain is mounted read-only at `/source`; this
script copies it to `/work/source.db` and opens only the copy. The destination is
`/work/auth.db` plus `/work/brains/user-<id>.db`, each with a distinct test
passphrase. No production code is imported except the schema.

Run:
  docker run --rm -v <dev-volume>:/source:ro -v $PWD:/app:ro -v <work>:/work \
    -e DB_KEY=... -w /app assistant python3 assistant/experiments/per_user_db/experiment.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import sqlcipher3

sys.path.insert(0, "/app")
from assistant.backend.db.schema import SCHEMA_SQL

SOURCE = Path("/source/assistant.dev.db")
WORK = Path("/work")
SOURCE_COPY = WORK / "source.db"
AUTH_DB = WORK / "auth.db"
BRAINS = WORK / "brains"

SOURCE_KEY = os.environ["DB_KEY"]
# The spike does not implement registration; two fixed passphrases stand in for
# user-supplied keys. Production derives/wraps per-user keys (T1).
PASS = {"1": "spike-user-1-passphrase", "2": "spike-user-2-passphrase"}

TABLES = [
    "frames", "slots", "slot_history", "associations", "sessions", "episodes", "conflicts",
    "feedback", "frame_embeddings", "episode_embeddings", "frame_aliases",
    "working_memory", "metadata",
]


def load_vec(conn) -> None:
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        conn.load_extension(sqlite_vec.loadable_path())
    except Exception as exc:  # the probe leg degrades, the copy does not
        print(f"sqlite-vec not loaded: {exc}")


def open_keyed(path: Path, key: str) -> sqlcipher3.Connection:
    conn = sqlcipher3.connect(str(path))
    conn.execute(f"PRAGMA key = '{key}'")
    # Touch the file so a wrong key fails now rather than at the first query.
    conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    load_vec(conn)
    return conn


def columns(conn, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def copy_rows(src, dst, table: str, where: str, params: tuple = ()) -> int:
    cols = [c for c in columns(dst, table) if c in columns(src, table)]
    if not cols:
        return 0
    rows = src.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE {where}", params).fetchall()
    if not rows:
        return 0
    placeholders = ",".join("?" * len(cols))
    dst.executemany(
        f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({placeholders})", rows
    )
    return len(rows)


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    BRAINS.mkdir(parents=True, exist_ok=True)
    for path in [SOURCE_COPY, AUTH_DB, *BRAINS.glob("*.db")]:
        path.unlink(missing_ok=True)

    digest = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    shutil.copy2(SOURCE, SOURCE_COPY)
    copy_digest = hashlib.sha256(SOURCE_COPY.read_bytes()).hexdigest()
    assert digest == copy_digest, "the copy differs from the source"

    src = open_keyed(SOURCE_COPY, SOURCE_KEY)
    users = src.execute("SELECT id, name FROM users ORDER BY id").fetchall()
    if not users:
        raise SystemExit("no users in the source brain")
    admin = users[0][0]
    # The dev brain has one account. Add a synthetic second member so H2 (key
    # isolation) is measured between two distinct keys, not a key against itself.
    if len(users) < 2:
        users = list(users) + [(max(u[0] for u in users) + 1, "spike_tester")]

    auth = sqlcipher3.connect(str(AUTH_DB))
    auth.execute(f"PRAGMA key = '{PASS.get(str(admin), 'spike-auth')}'")
    auth.executescript(SCHEMA_SQL)
    auth.executemany("INSERT INTO users (id, name) VALUES (?, ?)", users)
    auth.commit()

    started = time.time()
    result = {
        "source_sha256": digest,
        "users": [{"id": u[0], "name": u[1]} for u in users],
        "admin": admin,
        "tables": {},
        "keys": {},
        "retrieval": {},
    }

    for user_id, _name in users:
        uid = str(user_id)
        db_path = BRAINS / f"user-{uid}.db"
        dst = sqlcipher3.connect(str(db_path))
        dst.execute(f"PRAGMA key = '{PASS.get(uid, f'spike-user-{uid}-passphrase')}'")
        dst.executescript(SCHEMA_SQL)
        # All users in every brain DB so owner_user_id FKs resolve.
        dst.executemany(
            "INSERT INTO users (id, name) VALUES (?, ?)", [(u[0], u[1]) for u in users]
        )

        # Unowned frames belong to the admin; another user's DB gets only theirs.
        if user_id == admin:
            frame_where = "(owner_user_id = ? OR owner_user_id IS NULL)"
        else:
            frame_where = "owner_user_id = ?"
        frame_rows = src.execute(
            f"SELECT id FROM frames WHERE {frame_where}", (user_id,)
        ).fetchall()
        frame_ids = [r[0] for r in frame_rows]
        result["tables"][f"user-{uid}"] = {"frames_in_scope": len(frame_ids)}

        copy_rows(src, dst, "frames", frame_where, (user_id,))
        if frame_ids:
            placeholders = ",".join("?" * len(frame_ids))
            for table, column in [
                ("slots", "frame_id"),
                ("slot_history", "frame_id"),
                ("conflicts", "frame_id"),
                ("frame_embeddings", "frame_id"),
                ("frame_aliases", "frame_id"),
                ("working_memory", "frame_id"),
            ]:
                copy_rows(src, dst, table, f"{column} IN ({placeholders})", tuple(frame_ids))

            # An association survives only when both endpoints are present.
            assoc_where = (
                f"from_frame_id IN ({placeholders}) AND to_frame_id IN ({placeholders})"
            )
            copy_rows(src, dst, "associations", assoc_where, tuple(frame_ids) * 2)

        copy_rows(src, dst, "sessions", "user_id = ?", (user_id,))
        if user_id == admin:
            episode_where = "(user_id = ? OR user_id IS NULL)"
        else:
            episode_where = "user_id = ?"
        episode_rows = src.execute(
            f"SELECT id FROM episodes WHERE {episode_where}", (user_id,)
        ).fetchall()
        episode_ids = [r[0] for r in episode_rows]
        copy_rows(src, dst, "episodes", episode_where, (user_id,))
        if episode_ids:
            placeholders = ",".join("?" * len(episode_ids))
            copy_rows(src, dst, "feedback", f"episode_id IN ({placeholders})", tuple(episode_ids))
            copy_rows(
                src, dst, "episode_embeddings",
                f"episode_id IN ({placeholders})", tuple(episode_ids),
            )
        copy_rows(src, dst, "metadata", "1=1")
        dst.commit()

        # H1: counts for the same scope on both sides.
        counts = {}
        for table in TABLES:
            if table in ("frames",):
                src_n = src.execute(
                    f"SELECT COUNT(*) FROM frames WHERE {frame_where}", (user_id,)
                ).fetchone()[0]
            elif table in ("slots", "slot_history", "conflicts", "frame_embeddings",
                           "frame_aliases", "working_memory") and frame_ids:
                ph = ",".join("?" * len(frame_ids))
                src_n = src.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE frame_id IN ({ph})", tuple(frame_ids)
                ).fetchone()[0]
            elif table == "episodes":
                src_n = src.execute(
                    f"SELECT COUNT(*) FROM episodes WHERE {episode_where}", (user_id,)
                ).fetchone()[0]
            elif table == "sessions":
                src_n = src.execute(
                    "SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
            elif table in ("feedback", "episode_embeddings") and episode_ids:
                ph = ",".join("?" * len(episode_ids))
                src_n = src.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE episode_id IN ({ph})",
                    tuple(episode_ids),
                ).fetchone()[0]
            elif table == "associations" and frame_ids:
                ph = ",".join("?" * len(frame_ids))
                src_n = src.execute(
                    f"SELECT COUNT(*) FROM associations WHERE from_frame_id IN ({ph}) "
                    f"AND to_frame_id IN ({ph})",
                    tuple(frame_ids) * 2,
                ).fetchone()[0]
            elif table == "metadata":
                src_n = src.execute("SELECT COUNT(*) FROM metadata").fetchone()[0]
            else:
                src_n = 0
            dst_n = dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            counts[table] = {"source": src_n, "dest": dst_n, "ok": src_n == dst_n}
        result["tables"][f"user-{uid}"]["counts"] = counts
        dst.close()

    # H2: another user's passphrase must not open this DB.
    for open_user, key_user in ((admin, users[-1][0]), (users[-1][0], admin)):
        path = BRAINS / f"user-{open_user}.db"
        wrong = PASS.get(str(key_user), f"spike-user-{key_user}-passphrase")
        conn = sqlcipher3.connect(str(path))
        conn.execute(f"PRAGMA key = '{wrong}'")
        try:
            conn.execute("SELECT COUNT(*) FROM frames").fetchone()
            ok = False
            detail = "OPENED with the wrong key"
        except Exception as exc:  # sqlcipher raises its own DatabaseError class
            ok = True
            detail = f"refused the wrong key ({type(exc).__name__})"
        result["keys"][f"user-{open_user}_with_user-{key_user}_key"] = {
            "ok": ok, "detail": detail,
        }
        conn.close()

    # H3: top-5 frame neighbours for 10 admin frames, source vs admin DB.
    model = src.execute(
        "SELECT embedding_model FROM frame_embeddings GROUP BY embedding_model "
        "ORDER BY COUNT(*) DESC LIMIT 1"
    ).fetchone()
    overlaps = []
    if model:
        model = model[0]
        probes = src.execute(
            "SELECT frame_id FROM frame_embeddings WHERE embedding_model = ? "
            "AND chunk_index = 0 LIMIT 10", (model,),
        ).fetchall()
        admin_db = sqlcipher3.connect(str(BRAINS / f"user-{admin}.db"))
        admin_db.execute(f"PRAGMA key = '{PASS.get(str(admin), 'spike-admin')}'")
        load_vec(admin_db)
        q = (
            "SELECT f.name FROM frame_embeddings e JOIN frames f ON f.id = e.frame_id "
            "WHERE e.embedding_model = ? AND e.chunk_index = 0 AND e.frame_id != ? "
            "ORDER BY vec_distance_cosine(e.embedding, "
            "(SELECT embedding FROM frame_embeddings WHERE frame_id = ? AND "
            "embedding_model = ? AND chunk_index = 0)) LIMIT 5"
        )
        for (fid,) in probes:
            a = [r[0] for r in src.execute(q, (model, fid, fid, model)).fetchall()]
            b = [r[0] for r in admin_db.execute(q, (model, fid, fid, model)).fetchall()]
            overlaps.append({"frame_id": fid, "source": a, "dest": b, "same": a == b})
        admin_db.close()
    result["retrieval"] = {
        "model": model,
        "probes": len(overlaps),
        "same": sum(1 for p in overlaps if p["same"]),
        "detail": overlaps,
    }

    result["elapsed_s"] = round(time.time() - started, 1)
    (WORK / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("users", "admin", "keys", "retrieval")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
