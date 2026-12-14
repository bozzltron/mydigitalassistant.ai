"""B-52: the shared checked-connection helper enforces foreign keys.

`MemoryStore._open` set `PRAGMA foreign_keys = ON`, but `open_checked_db` — used by
consolidation, metadata and the scheduler — did not, so writes through it could
orphan rows. The 2026-10-26 audit found 57 orphan `slot_history` rows and 2 orphan
`episode_embeddings` in the live brain. Controlled import/export sets the pragma OFF
explicitly on its own connection (backup.py) and is unaffected.
"""

from __future__ import annotations

import sqlite3

import pytest

from assistant.backend.db.schema import init_db
from assistant.backend.db.sqlcipher import open_checked_db


@pytest.mark.asyncio
async def test_open_checked_db_enforces_foreign_keys(tmp_path):
    path = str(tmp_path / "b52.db")
    await init_db(path)

    async with open_checked_db(path) as db:
        row = await (await db.execute("PRAGMA foreign_keys")).fetchone()
        assert row[0] == 1, "foreign keys are not enabled on the shared helper"

        # A slot_history row pointing at a slot that does not exist.
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO slot_history (slot_id, frame_id, slot_key, old_value, "
                "new_value, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (999_999, 999_999, "k", None, "v", "test"),
            )
            await db.commit()

    # r-08: the audit's own measure — a delete cascades instead of orphaning, and
    # `PRAGMA foreign_key_check` comes back clean on a healthy brain.
    async with open_checked_db(path) as db:
        frame = await db.execute(
            "INSERT INTO frames (name, type, confidence) VALUES ('fk_probe', 'entity', 0.5)"
        )
        frame_id = frame.lastrowid
        await db.execute(
            "INSERT INTO slots (frame_id, key, value) VALUES (?, 'k', 'v')", (frame_id,)
        )
        await db.execute("DELETE FROM frames WHERE id = ?", (frame_id,))
        await db.commit()
        violations = await db.execute_fetchall("PRAGMA foreign_key_check")
        assert violations == [], f"foreign_key_check reported {violations}"
