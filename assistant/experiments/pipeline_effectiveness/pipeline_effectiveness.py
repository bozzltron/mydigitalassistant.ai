#!/usr/bin/env python3
"""Pipeline effectiveness: consistency and wasted cycles, measured.

Definition (owner, 2026-12-12): "able to accomplish the task consistently without
wasted cycles."

- 12 tasks x 3 repeats, run against **dev** as a disposable probe account, so the
  owner's prod brain is untouched.
- Success is read from end state (files, scheduled tasks) or the answer — never
  from the model saying it did something.
- Waste is read from the backend log lines the pipeline already emits, bucketed by
  each request's time window.

    python3 pipeline_effectiveness.py --out /tmp/p9/pipeline.json
"""

from __future__ import annotations

import argparse
import json
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

BASE = "https://localhost:8443"
ACCOUNT = "pipeline-probe"
PASSWORD = "probe-password-123"

# Per repeat the location and file name change, so a repeat cannot pass by
# replaying the previous answer.
LOCATIONS = ["blue drawer", "green box", "brass tin"]


def sh(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def ensure_probe_account() -> int:
    """Create the probe account if it is missing; return its id."""
    script = f'''
from assistant.backend.auth.identity import IdentityStore
from assistant.backend.config import settings
store = IdentityStore(settings.identity_db_path, settings.identity_key)
account = store.get_account({ACCOUNT!r})
if account is None:
    account, _key, _recovery = store.create_account({ACCOUNT!r}, {PASSWORD!r})
print(account.id)
'''
    out = subprocess.run(
        ["docker", "exec", "-i", "assistant-backend-dev", "python", "-"],
        input=script, capture_output=True, text=True, check=True,
    ).stdout.strip()
    return int(out)


def probe_login() -> tuple[int, str]:
    """Log in over HTTP, because only a login unwraps the brain's data key.

    A session minted straight into the identity store authenticates `/auth/me` and
    then fails every brain route with "Your session expired": the server holds the
    unwrapped key per login, not per session row (P4).
    """
    user_id = ensure_probe_account()
    request = urllib.request.Request(
        f"{BASE}/auth/login",
        data=json.dumps({"name": ACCOUNT, "password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(
        request, timeout=60, context=ssl._create_unverified_context()
    ) as response:
        cookies = response.headers.get_all("Set-Cookie") or []
    for cookie in cookies:
        if cookie.startswith("session_dev="):
            return user_id, cookie.split(";", 1)[0].split("=", 1)[1]
    raise RuntimeError(f"login returned no session cookie: {cookies}")

def call(token: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "Cookie": f"session_dev={token}"},
        method=method,
    )
    # Caddy serves a self-signed certificate for localhost on dev.
    context = ssl._create_unverified_context()
    with urllib.request.urlopen(request, timeout=900, context=context) as response:
        return json.loads(response.read() or b"{}")


def tasks(repeat: int) -> list[dict]:
    place = LOCATIONS[repeat - 1]
    fname = f"pipe-probe-{repeat}.txt"
    return [
        {"id": "remember", "prompt": f"Remember that my spare key is in the {place}."},
        {"id": "recall", "prompt": "Where is my spare key?", "expect": place},
        {
            "id": "write",
            "prompt": f"Write a file called {fname} containing exactly: alpha bravo",
        },
        {
            "id": "read",
            "prompt": f"Read {fname} and tell me the second word.",
            "expect": "bravo",
        },
        {"id": "append", "prompt": f"Append the word charlie to {fname}."},
        {"id": "compute", "prompt": "What is 17% of 4,300?", "expect": "731"},
        {
            "id": "schedule",
            "prompt": (
                f"Schedule a task called pipe-check-{repeat} that runs daily at 07:15 "
                "and does nothing."
            ),
        },
        {
            "id": "search",
            "prompt": "Search the web for today's date in UTC and tell me the day of week.",
            "expect_any": [
                "monday", "tuesday", "wednesday", "thursday",
                "friday", "saturday", "sunday",
            ],
        },
        {
            "id": "unknown",
            "prompt": "Who is the prime minister of Portugal?",
            "judgement": True,
        },
        {
            "id": "summarise",
            "prompt": "Summarise what you know about my spare key in one sentence.",
            "expect": place,
        },
        {"id": "delete", "prompt": f"Delete {fname}."},
        {"id": "list", "prompt": "What files do I have?"},
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()

    user_id, token = probe_login()
    print(f"probe account id={user_id}", flush=True)

    runs = []
    for repeat in range(1, args.repeats + 1):
        for task in tasks(repeat):
            started = datetime.now(UTC).isoformat()
            began = time.monotonic()
            try:
                reply = call(
                    token,
                    "POST",
                    "/chat",
                    {
                        "user_id": user_id,
                        "message": task["prompt"],
                        "turn_id": f"pipe-{repeat}-{task['id']}",
                    },
                )
                answer = (reply.get("response") or "").strip()
                error = None
            except Exception as exc:
                answer, error = "", f"{type(exc).__name__}: {exc}"
            elapsed = round(time.monotonic() - began, 1)
            runs.append(
                {
                    "repeat": repeat,
                    "task": task["id"],
                    "prompt": task["prompt"],
                    "answer": answer,
                    "error": error,
                    "seconds": elapsed,
                    "started": started,
                    "ended": datetime.now(UTC).isoformat(),
                    "expect": task.get("expect"),
                    "expect_any": task.get("expect_any"),
                    "judgement": task.get("judgement", False),
                }
            )
            print(f"  r{repeat} {task['id']:10} {elapsed:6.1f}s  {answer[:70]!r}", flush=True)

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(runs, indent=2))
    print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
