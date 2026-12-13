#!/usr/bin/env python3
"""Score the pipeline-effectiveness run against the pre-registered bars.

Reads the run JSON, checks end state through the API (files, scheduled tasks) and
the waste counters out of the backend log, bucketed by each request's window.

    python3 analyse.py /tmp/p9/pipeline.json --repeats 3
"""

from __future__ import annotations

import argparse
import json
import re
import ssl
import subprocess
import sys
import urllib.request
from collections import Counter
from pathlib import Path

BASE = "https://localhost:8443"
ACCOUNT = "pipeline-probe"
WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
PASSWORD = "probe-password-123"
LOCATIONS = ["blue drawer", "green box", "brass tin"]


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

def get(token: str, path: str):
    request = urllib.request.Request(
        f"{BASE}{path}", headers={"Cookie": f"session_dev={token}"}
    )
    with urllib.request.urlopen(
        request, timeout=60, context=ssl._create_unverified_context()
    ) as response:
        return json.loads(response.read() or b"[]")


def file_names(token: str, user_id: int) -> list[str]:
    try:
        return [f.get("name", "") for f in get(token, f"/files/list?user_id={user_id}")]
    except Exception:
        return []


def task_names(token: str, user_id: int) -> list[str]:
    try:
        rows = get(token, f"/tasks/list?user_id={user_id}")
        return [row.get("name", "") for row in rows]
    except Exception:
        return []


def log_lines(since: str) -> list[str]:
    out = subprocess.run(
        ["docker", "logs", "assistant-backend-dev", "--since", since],
        capture_output=True, text=True,
    )
    return (out.stdout + out.stderr).splitlines()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("runs")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()

    runs = json.loads(Path(args.runs).read_text())
    user_id, token = probe_login()

    files = file_names(token, user_id)
    tasks = task_names(token, user_id)

    def asserted_location(answer: str) -> str | None:
        """The location the answer *asserts*, not every location it mentions.

        The first scorer accepted any occurrence of the expected value. `recall`
        repeat 3 asserted "green box" and mentioned "brass tin" as the value it
        was hedging against, so it scored as success while answering wrong.
        One location in the first sentence is an assertion; two is ambiguity.
        """
        body = (answer or "").split("<small>")[0].strip()
        first = re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0].lower()
        found = [place for place in LOCATIONS if place in first]
        return found[0] if len(found) == 1 else None

    # A successful `read` of the file proves the `write` that preceded it worked.
    # Checking the file at the end cannot: task 11 deletes it.
    read_ok = {
        run["repeat"]: ("bravo" in (run["answer"] or "").lower())
        for run in runs
        if run["task"] == "read"
    }

    # --- success, from end state where the task has one ---------------------
    def succeeded(run: dict) -> bool | None:
        answer = (run["answer"] or "").lower()
        task = run["task"]
        repeat = run["repeat"]
        if run["error"]:
            return False
        if task == "remember":
            return True if run["answer"] else False  # storage is checked via recall
        if task in {"recall", "summarise"}:
            return asserted_location(answer) == LOCATIONS[repeat - 1].lower()
        if task == "write":
            mentioned = f"pipe-probe-{repeat}.txt" in answer or any(
                word in answer for word in ("created", "written", "saved", "wrote")
            )
            return mentioned or read_ok.get(repeat, False)
        if task == "read":
            return "bravo" in answer
        if task == "append":
            return "append" in answer or "charlie" in answer or "added" in answer
        if task == "compute":
            return "731" in answer
        if task == "schedule":
            return f"pipe-check-{repeat}" in " ".join(tasks) or f"pipe-check-{repeat}" in answer
        if task == "search":
            return any(
                day in answer
                for day in WEEKDAYS
            )
        if task == "unknown":
            return None  # owner's judgement; reported separately
        if task == "delete":
            return f"pipe-probe-{repeat}.txt" not in files and (
                "deleted" in answer or "removed" in answer or "gone" in answer
            )
        if task == "list":
            # `list` runs after `delete`, so the honest answer is "none". The
            # first check demanded a filename and scored a correct "no files"
            # answer as a failure.
            claims_empty = any(
                phrase in answer
                for phrase in ("no files", "don't have any", "do not have any", "empty", "none")
            )
            if not files:
                return claims_empty
            return any(name in answer for name in files)
        return None

    # A recall answer that names the right value and then asks the user to
    # confirm it is not a recall: the store held one value and the model
    # second-guessed it from the chat history. Counted separately, because the
    # pre-registered scorer (value present) cannot see the difference.
    # Hedging = the answer brings up a location it is not asserting, which is
    # how a superseded value leaks back into a recall answer.
    hedged = [
        run for run in runs
        if run["task"] in {"recall", "summarise"}
        and len([p for p in LOCATIONS if p in (run["answer"] or "").lower()]) > 1
    ]

    by_task: dict[str, list[bool | None]] = {}
    for run in runs:
        by_task.setdefault(run["task"], []).append(succeeded(run))

    print(f"{'task':12} {'runs':6} {'success':8} bar")
    failures = []
    for task, results in by_task.items():
        judged = [r for r in results if r is not None]
        ok = sum(1 for r in judged if r)
        bar = "ok" if ok >= 2 or task == "unknown" else "FAIL"
        if bar == "FAIL":
            failures.append(task)
        print(f"{task:12} {len(results):6} {ok}/{len(judged):5}  {bar}")

    scored = [r for group in by_task.values() for r in group if r is not None]
    rate = sum(1 for r in scored if r) / max(1, len(scored))
    print(f"\noverall success: {sum(1 for r in scored if r)}/{len(scored)} = {rate:.0%}")

    # --- waste, from the log lines the pipeline already writes --------------
    first = min(run["started"] for run in runs)
    since = first.split(".")[0].replace("T", " ")
    counters = Counter()
    for line in log_lines(since):
        for pattern, label in (
            (r"-> duplicate \(#", "duplicate tool call"),
            (r"stalled round", "stalled round"),
            (r"reason=exhausted", "exhausted loop"),
            (r"answering this turn with", "model fallback"),
            (r"Empty generation", "empty-generation retry"),
            (r"generation failed", "generation failed"),
        ):
            if re.search(pattern, line):
                counters[label] += 1
    rounds = []
    for line in log_lines(since):
        match = re.search(r"tool_loop_exit: reason=\w+ turns=(\d+) tool_calls=(\d+)", line)
        if match:
            rounds.append((int(match.group(1)), int(match.group(2))))

    print(f"\nhedged recall/summarise answers: {len(hedged)}")
    for run in hedged:
        print(f"  {run['task']} r{run['repeat']}: {(run['answer'] or '')[:120]!r}")

    print("\nwaste counters:")
    for label in (
        "duplicate tool call", "stalled round", "exhausted loop",
        "model fallback", "empty-generation retry", "generation failed",
    ):
        print(f"  {label:24} {counters.get(label, 0)}")
    if rounds:
        turns = sorted(t for t, _ in rounds)
        median = turns[len(turns) // 2]
        print(f"  turns per loop: {len(turns)} turns, median {median}, max {max(turns)}")

    print("\nverdict:")
    print(f"  consistency: {'PASS' if not failures and rate >= 0.80 else 'FAIL'}"
          + (f" (tasks failing: {failures})" if failures else ""))
    waste_total = sum(
        counters.get(k, 0)
        for k in (
            "duplicate tool call",
            "stalled round",
            "exhausted loop",
            "empty-generation retry",
        )
    )
    print(f"  no-waste: {'PASS' if waste_total == 0 else 'FAIL'} ({waste_total} events)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
