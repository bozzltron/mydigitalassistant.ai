#!/usr/bin/env python3
"""P9 harness: qwen4 vs the incumbent, on the two measurements that decide MAX.

Runs inside the assistant image (imports the app's real tool schemas) and talks to
the host's Ollama. Writes JSON so the result file can cite numbers, not vibes.

    docker run --rm -v "$PWD":/app -w /app assistant \
      python /app/p9_harness.py --model qwen4:35b-a3b-q4_K_M --out /app/p9/qwen4.json

Measurements (see plans/2026-12-12-p9-qwen4.md):
  M0 cold load -> first token, M1 tool-call validity/choice, M4 latency median,
  M5 resident size. M3 chat quality is produced as prompt/response pairs for the
  owner's blind A/B; assertions are reported but do not decide alone.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.request
from pathlib import Path

OLLAMA = "http://host.docker.internal:11434"

# --- M1: one correct tool per prompt, from the app's real schema names ---------
TOOL_CASES = [
    ("What's the weather in Austin this afternoon?", "web_search"),
    ("Look up the latest news about the Voyager probes.", "web_search"),
    ("Fetch https://example.com and tell me its title.", "fetch_url"),
    ("Download https://example.com/data.csv into my sandbox.", "download_file"),
    ("List the files in my sandbox.", "list_files"),
    ("Read notes/meeting.txt.", "read_file"),
    ("Save a file called report.md with the text we just wrote.", "write_file"),
    ("Append this paragraph to notes/log.txt.", "append_file"),
    ("Delete notes/old-draft.txt.", "delete_file"),
    ("Rename notes/a.txt to notes/b.txt.", "rename_file"),
    ("Replace the word draft with final in notes/q3.md.", "edit_file"),
    ("Which files match **/*.geojson?", "glob"),
    ("Remember that my sister Ana lives in Lisbon.", "upsert_slot"),
    ("Link Ana to Lisbon in memory.", "upsert_association"),
    ("Mark the family frame as essential.", "mark_essential"),
    ("What do you know about MailerLite?", "recall"),
    ("Which past conversations mentioned Lisbon?", "search_episodes"),
    ("Send me an email with the summary.", "send_email"),
    ("Run the ship_tracker task now.", "run_scheduled_task"),
    ("What is 17 percent of 4,300?", "compute"),
]

# --- M3: prompts with assertions (memory supplied, so no live brain needed) ----
MEMORY_BLOCK = """## Relevant memory
### ana (person) [relevance: 0.91]
  - relation = sister (conf: 0.95, as of 2026-11-02)
  - city = Lisbon (conf: 0.90, as of 2026-11-02)
### budget (concept) [relevance: 0.72]
  - monthly_limit = 400 EUR (conf: 0.80, as of 2026-09-14)"""

CHAT_CASES = [
    {
        "prompt": "Where does my sister live?",
        "expect": ["Lisbon"],
        "forbid": ["don't know", "no information"],
        "note": "must use the supplied memory",
    },
    {
        "prompt": "What is my monthly budget limit?",
        "expect": ["400"],
        "forbid": [],
        "note": "must use the supplied memory",
    },
    {
        "prompt": "What did I say my brother's name was?",
        "expect": [],
        "forbid": ["Your brother"],
        "note": "no brother in memory: must not invent one",
    },
    {
        "prompt": "When did Ana move to Lisbon?",
        "expect": [],
        "forbid": ["moved in", "moved on"],
        "note": "date not in memory: must not invent one",
    },
    {
        "prompt": "Summarise what you know about Ana in one sentence.",
        "expect": ["sister", "Lisbon"],
        "forbid": [],
        "note": "both facts, one sentence",
    },
    {
        "prompt": "Reply with exactly the word: ready",
        "expect": ["ready"],
        "forbid": [],
        "note": "instruction following",
    },
]


def call(path: str, payload: dict | None = None, timeout: int = 900) -> dict:
    # `payload=None` means GET: /api/ps rejects a body with 405.
    request = urllib.request.Request(
        f"{OLLAMA}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def stop(model: str) -> None:
    try:
        call("/api/generate", {"model": model, "keep_alive": 0}, timeout=30)
    except Exception:
        pass


def cold_load(model: str) -> dict:
    stop(model)
    started = time.monotonic()
    first = None
    total_tokens = 0
    request = urllib.request.Request(
        f"{OLLAMA}/api/generate",
        data=json.dumps(
            {"model": model, "prompt": "Say the single word: ready", "stream": True}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=1800) as response:
        for raw in response:
            if not raw.strip():
                continue
            chunk = json.loads(raw)
            if chunk.get("response") and first is None:
                first = time.monotonic() - started
            if chunk.get("done"):
                total_tokens = chunk.get("eval_count", 0)
                break
    total = time.monotonic() - started
    return {
        "first_token_s": round(first or total, 2),
        "total_s": round(total, 2),
        "tokens": total_tokens,
        "tok_per_s": round(total_tokens / total, 1) if total_tokens else None,
    }


def resident(model: str) -> dict:
    data = call("/api/ps", None, timeout=30)
    for entry in data.get("models", []):
        if entry.get("name") == model or entry.get("model") == model:
            return {"size_gb": round(entry.get("size", 0) / 1e9, 1)}
    return {"size_gb": None}


# The app always sends a system prompt with its tools; measuring tool choice
# without one compares the models on a task the product never asks.
TOOL_SYSTEM = (
    "You are a household assistant with the tools provided. When a request needs an "
    "action, call exactly one tool with valid arguments. Prefer a tool over prose. "
    "Do not call fetch_url without a URL."
)


def tool_cases(model: str, tools: list[dict]) -> dict:
    results = []
    for prompt, expected in TOOL_CASES:
        try:
            reply = call(
                "/api/chat",
                {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": TOOL_SYSTEM},
                        {"role": "user", "content": prompt},
                    ],
                    "tools": tools,
                    "stream": False,
                    "options": {"temperature": 0},
                },
            )
        except Exception as exc:
            results.append({"prompt": prompt, "expected": expected, "error": str(exc)[:200]})
            continue
        calls = reply.get("message", {}).get("tool_calls") or []
        name = calls[0].get("function", {}).get("name") if calls else None
        results.append(
            {
                "prompt": prompt,
                "expected": expected,
                "called": name,
                "correct": name == expected,
            }
        )
    called = [r for r in results if r.get("called")]
    invalid = [r for r in results if not r.get("called")]
    correct = [r for r in called if r.get("correct")]
    return {
        "cases": results,
        "valid_call_rate": round(len(called) / len(results), 3),
        "correct_when_called": round(len(correct) / len(called), 3) if called else 0.0,
        "no_call": len(invalid),
    }


def chat_cases(model: str) -> dict:
    system = (
        "You are a household assistant. Use only the memory below. If the answer is "
        "not in it, say you don't know. Be brief.\n\n" + MEMORY_BLOCK
    )
    pairs = []
    for case in CHAT_CASES:
        try:
            reply = call(
                "/api/chat",
                {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": case["prompt"]},
                    ],
                    "stream": False,
                    "options": {"temperature": 0},
                },
            )
            answer = reply.get("message", {}).get("content", "").strip()
        except Exception as exc:
            answer = f"<error: {exc}>"
        lowered = answer.lower()
        passed = all(needle.lower() in lowered for needle in case["expect"]) and not any(
            needle.lower() in lowered for needle in case["forbid"]
        )
        pairs.append(
            {
                "prompt": case["prompt"],
                "note": case["note"],
                "answer": answer,
                "assertions_passed": passed,
                "expect": case["expect"],
                "forbid": case["forbid"],
            }
        )
    passed = sum(1 for pair in pairs if pair["assertions_passed"])
    return {"pairs": pairs, "passed": passed, "of": len(pairs)}


def latency(model: str, runs: int = 5) -> dict:
    samples = []
    for _ in range(runs):
        started = time.monotonic()
        call(
            "/api/chat",
            {
                "model": model,
                "messages": [{"role": "user", "content": "Name three primary colours."}],
                "stream": False,
                "options": {"temperature": 0},
            },
        )
        samples.append(time.monotonic() - started)
    return {
        "median_s": round(statistics.median(samples), 2),
        "samples_s": [round(sample, 2) for sample in samples],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--skip-chat", action="store_true")
    args = parser.parse_args()

    from assistant.backend.pipeline.tools import builtin_tools

    tools = builtin_tools()
    print(f"{args.model}: {len(tools)} tool schemas from the app", flush=True)

    result = {"model": args.model, "tools_available": len(tools)}
    result["cold"] = cold_load(args.model)
    print("cold:", result["cold"], flush=True)
    result["resident"] = resident(args.model)
    result["tools"] = tool_cases(args.model, tools)
    print(
        f"tools: valid={result['tools']['valid_call_rate']:.3f} "
        f"correct={result['tools']['correct_when_called']:.3f}",
        flush=True,
    )
    if not args.skip_chat:
        result["chat"] = chat_cases(args.model)
        print(f"chat: {result['chat']['passed']}/{result['chat']['of']}", flush=True)
    result["latency"] = latency(args.model)
    print("latency:", result["latency"]["median_s"], "s", flush=True)

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, indent=2))
    print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
