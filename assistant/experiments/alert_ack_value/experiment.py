"""T0: do users actually have nothing to say about their alerts?

The acknowledge button is only worth building if most alerts are genuinely
answer-free. That is a claim about the data, so it is measured before the code.

Read-only: every statement is a SELECT, the DB opened is a copy taken from the
brain volume's scheduled snapshots, and the copy's SHA-256 is compared before
and after. Nothing here prints alert titles, messages, names or any other
content — only counts by mechanism kind, which is the unit the decision is made
in (`assistant/AGENTS.md`, "No brain-derived values outside `.agents/runs/`").

Usage (inside the app image, brain copy at /exp, identity DB beside it):
    EXP_DB=/exp/assistant.db python -m assistant.experiments.alert_ack_value.experiment
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from assistant.backend.auth.identity import IdentityStore, load_or_create_scheduler_key
from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import aiosqlite_connect_checked

DB_PATH = os.environ.get("EXP_DB", "/exp/assistant.db")
IDENTITY_PATH = os.environ.get("EXP_IDENTITY", "/exp/identity.db")
SCHEDULER_KEY = os.environ.get("EXP_SCHEDULER_KEY", "/exp/scheduler.key")
ACCOUNT_ID = int(os.environ.get("EXP_ACCOUNT_ID", "1"))
WINDOW_DAYS = int(os.environ.get("EXP_WINDOW_DAYS", "90"))
OUT = Path(__file__).parent / "result.json"


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hours_between(start: str | None, end: str | None) -> float | None:
    """Hours between two SQLite `datetime('now')` stamps, or None if unusable.

    Those stamps are UTC by contract, but they carry no zone, so the clock is
    attached explicitly rather than inferred — the container runs UTC and the
    reader does not (`timeutil`).
    """
    if not start or not end:
        return None
    try:
        a = datetime.fromisoformat(str(start)[:19]).replace(tzinfo=UTC)
        b = datetime.fromisoformat(str(end)[:19]).replace(tzinfo=UTC)
    except ValueError:
        return None
    return round((b - a).total_seconds() / 3600, 2)


def _latency_bucket(hours: float | None) -> str | None:
    if hours is None:
        return None
    if hours < 1:
        return "<1h"
    if hours < 24:
        return "1-24h"
    if hours < 24 * 7:
        return "1-7d"
    return ">7d"


def data_key() -> str:
    """The account's brain key, unwrapped through the host scheduler escrow.

    This is the same path unattended scheduled runs use, so it needs no password
    and no signed-in session — which is exactly why it is safe to run offline.
    """
    identities = IdentityStore(
        IDENTITY_PATH,
        settings.identity_key,
        scheduler_key=load_or_create_scheduler_key(SCHEDULER_KEY),
    )
    try:
        row = identities._conn.execute(
            "SELECT name FROM users WHERE id = ?", (ACCOUNT_ID,)
        ).fetchone()
        if row is None:
            raise SystemExit(f"no account with id {ACCOUNT_ID} in {IDENTITY_PATH}")
        key = identities.data_key_for_scheduler(row[0])
        if not key:
            raise SystemExit(
                "no scheduler escrow for this account: the data key cannot be "
                "unwrapped, so the brain copy is unreadable without a password"
            )
        return key
    finally:
        identities.close()


async def measure() -> dict:
    key = data_key()
    db = await aiosqlite_connect_checked(DB_PATH, key=key)
    try:
        await db.execute("PRAGMA query_only = ON")

        # Every alert is a frame of type `alert`; its fields are slots.
        rows = await db.execute_fetchall(
            "SELECT f.id, f.owner_user_id, f.created_at, "
            "       (SELECT value FROM slots WHERE frame_id = f.id AND key = 'status'), "
            "       (SELECT value FROM slots WHERE frame_id = f.id AND key = 'kind'), "
            "       (SELECT value FROM slots WHERE frame_id = f.id AND key = 'session_id'), "
            "       (SELECT updated_at FROM slots WHERE frame_id = f.id AND key = 'status') "
            "FROM frames f WHERE f.type = 'alert' AND f.owner_user_id = ?",
            (ACCOUNT_ID,),
        )
        alerts = [
            {
                "id": r[0],
                "created_at": r[2],
                "status": (r[3] or "unknown"),
                "kind": (r[4] or "unknown"),
                "session_id": r[5],
                "resolved_at": r[6],
            }
            for r in rows
        ]

        # Did the user ever reply in the conversation the alert was attached to,
        # after the alert was raised? That is the difference between "discussed"
        # and "closed without a word".
        #
        # "Discussed" alone is too coarse to answer the question: a one-word "ok"
        # and a paragraph of instructions are both a reply, and only the first is
        # what a button should replace. So the *effort* of the first reply is
        # bucketed by word count and by whether it asks something. Aggregate
        # buckets only — no reply text is read into the result.
        async def first_reply(alert: dict) -> tuple[int, bool] | None:
            session_id = alert.get("session_id")
            if not session_id:
                return None
            hits = await db.execute_fetchall(
                "SELECT length(content), "
                "       length(trim(content)) - length(replace(trim(content), ' ', '')) + 1, "
                "       instr(content, '?') "
                "FROM episodes "
                "WHERE session_id = ? AND user_id = ? AND role = 'user' "
                "AND timestamp >= ? ORDER BY timestamp LIMIT 1",
                (session_id, ACCOUNT_ID, alert["created_at"]),
            )
            if not hits:
                return None
            return int(hits[0][1]), bool(hits[0][2])

        def effort_bucket(words: int) -> str:
            if words <= 2:
                return "<=2 words"
            if words <= 5:
                return "3-5 words"
            if words <= 15:
                return "6-15 words"
            return "16+ words"

        for alert in alerts:
            reply = await first_reply(alert) if alert["status"] == "resolved" else None
            alert["discussed"] = reply is not None
            alert["effort"] = effort_bucket(reply[0]) if reply else None
            alert["asked_question"] = reply[1] if reply else None
            # A dedicated thread is the only place a reply is unambiguously about
            # the alert; in a shared conversation the "first reply" may simply be
            # the next message of an ongoing chat. The split is what makes the
            # difference between evidence and a confound.
            alert["venue"] = (
                "alert_thread"
                if str(alert.get("session_id") or "").startswith("conv_alert_")
                else ("shared_conversation" if alert.get("session_id") else "unattached")
            )
            alert["latency_hours"] = _hours_between(
                alert["created_at"], alert["resolved_at"]
            )

        # How many alerts wait at once — the other half of "triage is slow":
        # one alert is a sentence, twenty is an inbox.
        by_day: Counter[str] = Counter()
        by_month: Counter[str] = Counter()
        for alert in alerts:
            by_day[str(alert["created_at"])[:10]] += 1
            by_month[str(alert["created_at"])[:7]] += 1

        # Alerts sharing one conversation were batched: the user answered several
        # in a single thread, which is the behaviour the button formalises.
        sessions = Counter(a["session_id"] for a in alerts if a.get("session_id"))

        cutoff = (datetime.now(UTC) - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
        recent = [a for a in alerts if str(a["created_at"])[:10] >= cutoff]
    finally:
        await db.close()

    def tally(items: list[dict], key: str) -> dict[str, int]:
        return dict(sorted(Counter(a[key] for a in items).items(), key=lambda kv: -kv[1]))

    resolved = [a for a in recent if a["status"] == "resolved"]
    open_ = [a for a in recent if a["status"] != "resolved"]
    discussed = [a for a in resolved if a["discussed"]]
    silent = [a for a in resolved if not a["discussed"]]
    quick = [a for a in discussed if a["effort"] in ("<=2 words", "3-5 words")
             and not a["asked_question"]]
    # The clean subsample: a dedicated alert thread has nothing else in it.
    dedicated = [a for a in resolved if a["venue"] == "alert_thread"]
    dedicated_quick = [
        a for a in dedicated
        if a["effort"] in ("<=2 words", "3-5 words") and not a["asked_question"]
    ]
    latencies = [a["latency_hours"] for a in resolved if a["latency_hours"] is not None]

    return {
        "window_days": WINDOW_DAYS,
        "alerts_total": len(alerts),
        "alerts_in_window": len(recent),
        "open_in_window": len(open_),
        "resolved_in_window": len(resolved),
        "open_by_kind": tally(open_, "kind"),
        "resolved_by_kind": tally(resolved, "kind"),
        "discussed_by_kind": tally(discussed, "kind"),
        "silent_by_kind": tally(silent, "kind"),
        "silent_share": round(len(silent) / len(resolved), 4) if resolved else None,
        "reply_effort": dict(sorted(Counter(
            a["effort"] for a in discussed).items(), key=lambda kv: -kv[1])),
        "replies_asking_a_question": sum(1 for a in discussed if a["asked_question"]),
        # The decisive number: a reply short enough and flat enough that a button
        # would have served. Anything longer, or carrying a question, is a
        # conversation the button must not replace.
        "quick_acknowledgement_share": (
            round(len(quick) / len(resolved), 4) if resolved else None
        ),
        "quick_acknowledgement_by_kind": tally(quick, "kind"),
        "venue": tally(resolved, "venue"),
        # Confound-free subsample.
        "dedicated_threads": len(dedicated),
        "dedicated_thread_quick_replies": len(dedicated_quick),
        "dedicated_thread_quick_share": (
            round(len(dedicated_quick) / len(dedicated), 4) if dedicated else None
        ),
        "resolution_latency": dict(sorted(Counter(
            _latency_bucket(h) for h in latencies if h is not None
        ).items(), key=lambda kv: -kv[1])),
        "resolution_latency_median_hours": (
            round(sorted(latencies)[len(latencies) // 2], 2) if latencies else None
        ),
        # Which kinds sit longest is what says whether the burden is in the alert
        # or in the kinds of alert being raised.
        "latency_by_kind": {
            kind: {
                "n": len(group),
                "median_hours": round(sorted(g["latency_hours"] for g in group)[
                    len(group) // 2], 2),
            }
            for kind in sorted({a["kind"] for a in resolved})
            if (group := [
                a for a in resolved
                if a["kind"] == kind and a["latency_hours"] is not None
            ])
        },
        "shared_conversations": sum(1 for _, n in sessions.items() if n > 1),
        "alerts_in_shared_conversations": sum(n for _, n in sessions.items() if n > 1),
        "busiest_days": dict(by_day.most_common(5)),
        "by_month": dict(sorted(by_month.items())),
        "latest_alert": max((str(a["created_at"]) for a in alerts), default=None),
    }


def main() -> int:
    before = sha256(DB_PATH)
    result = asyncio.run(measure())
    after = sha256(DB_PATH)
    result["copy_sha256_before"] = before
    result["copy_sha256_after"] = after
    result["copy_unmodified"] = before == after
    OUT.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
    return 0 if result["copy_unmodified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
