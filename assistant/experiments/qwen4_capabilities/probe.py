#!/usr/bin/env python3
"""H7 Qwen4 capabilities audit probes (see plan.md, pre-registered before data).

Read-only against local Ollama. Uses the app's real tool schemas inside the
assistant container; no brain, no model tag/config change, no cloud calls.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import statistics
import struct
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
QWEN4 = "qwen4:35b-a3b-q4_K_M"
UTILITY = "qwen3.5:4b"
OMIT = object()

TOOL_SYSTEM = (
    "You are a helpful household assistant with the tools provided. When the request "
    "needs an action or lookup, call the tool(s) in the same message with valid "
    "arguments. Do not describe the call instead of making it. A message with no tool "
    "call is treated as your final answer."
)
SINGLE_TOOL_CASES = [
    ("List every file in my sandbox.", "list_files"),
    ("Read notes/meeting.txt.", "read_file"),
    ("Create notes/summary.txt with the text 'done'.", "write_file"),
    ("Add the line 'follow up' to notes/log.txt without rewriting the file.", "append_file"),
    ("Delete notes/old-draft.txt.", "delete_file"),
    ("Rename notes/draft.txt to notes/final.txt.", "rename_file"),
    ("Which markdown files match **/*.md?", "glob"),
    ("What do you remember about MailerLite?", "recall"),
]
MULTI_TOOL_CASES = [
    {
        "id": "two_reads",
        "prompt": (
            "Read both notes/a.txt and notes/b.txt now; call the read_file tool for "
            "each file."
        ),
        "expect_names": ["read_file", "read_file"],
    },
    {
        "id": "two_writes",
        "prompt": (
            "Create two files separately: notes/a.txt with 'a' and notes/b.txt with "
            "'b'. Call write_file once for each file."
        ),
        "expect_names": ["write_file", "write_file"],
    },
    {
        "id": "two_searches",
        "prompt": (
            "Run two separate web_search calls: one for the latest Mars rover news and "
            "one for the latest lunar eclipse news."
        ),
        "expect_names": ["web_search", "web_search"],
    },
]

EXTRACT_SYSTEM = (
    "Extract personal facts from the user's sentence into JSON with keys people "
    "(array of strings), places (array of strings), preferences (object of strings), "
    "dates (array of strings) and numbers (array of numbers). Return only JSON."
)
EXTRACT_PAYLOADS = [
    {
        "id": "sister",
        "prompt": "My sister Ana lives in Lisbon and my favourite colour is teal.",
        "expected": ["ana", "lisbon", "teal"],
    },
    {
        "id": "cats",
        "prompt": (
            "I have two cats, Miso and Nori, and my dentist appointment is on "
            "2026-10-14."
        ),
        "expected": ["miso", "nori", "2026-10-14"],
    },
    {
        "id": "bike",
        "prompt": (
            "Our wifi password is not stored here; my bike is a blue Trek and I cycle "
            "12 km on Saturdays."
        ),
        "expected": ["trek", "12"],
    },
]
EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "people": {"type": "array", "items": {"type": "string"}},
        "places": {"type": "array", "items": {"type": "string"}},
        "preferences": {"type": "object", "additionalProperties": {"type": "string"}},
        "dates": {"type": "array", "items": {"type": "string"}},
        "numbers": {"type": "array", "items": {"type": "number"}},
    },
    "required": ["people", "places", "preferences", "dates", "numbers"],
    "additionalProperties": False,
}

THINK_CASES = [
    {
        "id": "snail",
        "prompt": (
            "A snail climbs 3 metres up a 10 metre wall each day but slips 2 metres "
            "each night. On which day does it reach the top?"
        ),
        "expected": "day 8",
        "check": [r"\bday\s*8\b|\b8th\b"],
    },
    {
        "id": "seating",
        "prompt": (
            "Four people A, B, C, D sit in a row. A is not at either end; B is "
            "immediately to the right of A; C is to the left of A; D is nearest the "
            "right end. What is their left-to-right order?"
        ),
        "expected": "C A B D",
        "check": [r"C\D*A\D*B\D*D"],
    },
    {
        "id": "sequence",
        "prompt": "What is the next number in the sequence 2, 6, 12, 20, 30, ?",
        "expected": "42",
        "check": [r"\b42\b"],
    },
]
THINK_CONDITIONS = [
    ("omitted", OMIT),
    ("false", False),
    ("true", True),
    ("low", "low"),
    ("high", "high"),
    ("xhigh", "xhigh"),
]
CHAT_CONSTRAINTS = [
    ("ready", "Reply with exactly one word: ready"),
    ("math", "What is 12 * 7? Reply with only the number."),
    ("fruits", "Name exactly two fruits, separated by a comma, and nothing else."),
]
CHAT_SAMPLING_CONDITIONS = [
    ("temp_0.3", {"temperature": 0.3}),
    ("temp_0.7", {"temperature": 0.7}),
    ("temp_0.7_top_p_0.8", {"temperature": 0.7, "top_p": 0.8}),
]
SUMMARY_SYSTEM = "Summarise the user's note in one clear sentence. Do not invent details."
SUMMARY_USER = (
    "My sister Ana lives in Lisbon. My bike is a blue Trek and I cycle 12 km on "
    "Saturdays."
)
VISION_PROMPT = (
    "How many red squares are in this image, and what colour is the background? "
    "Answer in one short sentence."
)


def _request(path: str, payload: dict | None = None, timeout: int = 600) -> dict:
    request = urllib.request.Request(
        f"{OLLAMA}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _chat(
    model: str,
    messages: list[dict],
    *,
    think=OMIT,
    options: dict | None = None,
    format: str | dict | None = None,
    tools: list[dict] | None = None,
    keep_alive: str | int | None = None,
    timeout: int = 600,
) -> dict:
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if think is not OMIT:
        payload["think"] = think
    if options:
        payload["options"] = options
    if format is not None:
        payload["format"] = format
    if tools:
        payload["tools"] = tools
    if keep_alive is not None:
        payload["keep_alive"] = keep_alive
    started = time.monotonic()
    try:
        data = _request("/api/chat", payload, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        return {
            "error": f"HTTP {exc.code}: {body}",
            "status": exc.code,
            "wall_s": round(time.monotonic() - started, 3),
        }
    except Exception as exc:
        return {"error": str(exc)[:500], "wall_s": round(time.monotonic() - started, 3)}
    message = data.get("message") or {}
    return {
        "content": message.get("content") or "",
        "thinking": message.get("thinking") or "",
        "tool_calls": message.get("tool_calls") or [],
        "response_message_keys": sorted(message.keys()),
        "done_reason": data.get("done_reason"),
        "wall_s": round(time.monotonic() - started, 3),
        "total_duration_ms": _ms(data.get("total_duration")),
        "load_duration_ms": _ms(data.get("load_duration")),
        "prompt_eval_count": data.get("prompt_eval_count"),
        "prompt_eval_duration_ms": _ms(data.get("prompt_eval_duration")),
        "eval_count": data.get("eval_count"),
        "eval_duration_ms": _ms(data.get("eval_duration")),
    }


def _ms(value) -> float | None:
    return round(int(value) / 1e6, 1) if value is not None else None


def _parse_json(text: str):
    try:
        return json.loads(text), None
    except Exception as exc:
        return None, str(exc)


def _schema_valid(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    if not set(EXTRACT_SCHEMA["required"]) <= set(obj):
        return False
    if set(obj) - set(EXTRACT_SCHEMA["properties"]):
        return False
    if not isinstance(obj.get("people"), list) or not all(
        isinstance(v, str) for v in obj["people"]
    ):
        return False
    if not isinstance(obj.get("places"), list) or not all(
        isinstance(v, str) for v in obj["places"]
    ):
        return False
    if not isinstance(obj.get("preferences"), dict) or not all(
        isinstance(v, str) for v in obj["preferences"].values()
    ):
        return False
    if not isinstance(obj.get("dates"), list) or not all(
        isinstance(v, str) for v in obj["dates"]
    ):
        return False
    if not isinstance(obj.get("numbers"), list) or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in obj["numbers"]
    ):
        return False
    return True


def _fact_hits(parsed, expected: list[str]) -> int:
    haystack = json.dumps(parsed, ensure_ascii=False).lower()
    return sum(1 for value in expected if value.lower() in haystack)


def _median(values: list[float]):
    return round(statistics.median(values), 3) if values else None


def _mean(values: list[float]):
    return round(statistics.mean(values), 3) if values else None


def _tool_names(tool_calls: list[dict]) -> list[str]:
    return [
        ((call.get("function") or {}).get("name") or "") for call in tool_calls or []
    ]


def _tool_args_valid(tool_calls: list[dict], known: set[str]) -> bool:
    if not tool_calls:
        return False
    for call in tool_calls:
        name = (call.get("function") or {}).get("name")
        args = (call.get("function") or {}).get("arguments")
        if name not in known:
            return False
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                return False
        if not isinstance(args, dict):
            return False
    return True


def _chat_pass(case_id: str, content: str) -> bool:
    text = content.strip().strip('"\'').rstrip(".!").strip().lower()
    if case_id == "ready":
        return text == "ready"
    if case_id == "math":
        return text == "84"
    if case_id == "fruits":
        parts = [part.strip() for part in content.strip().rstrip(".").split(",")]
        return len(parts) == 2 and all(parts)
    return False


def _png_two_red_squares() -> bytes:
    width = height = 128

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            red = (
                (16 <= x < 48 and 48 <= y < 80)
                or (80 <= x < 112 and 48 <= y < 80)
            )
            raw.extend(b"\xff\x00\x00" if red else b"\xff\xff\xff")
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def _long_context_prompt(lines: int = 900) -> str:
    needle = "Q4-NEEDLE-7319"
    parts = [
        f"Archive note 0000: the garden is quiet and the river is low. "
        f"The code {needle} is recorded here."
    ]
    middle = lines // 2
    for index in range(1, lines):
        line = f"Archive note {index:04d}: the garden is quiet and the river is low."
        if index in (middle, lines - 1):
            line += f" The code {needle} is recorded here."
        parts.append(line)
    body = "\n".join(parts)
    return (
        "Read the archive notes below and answer the question.\n\n"
        f"{body}\n\nQuestion: What is the unique code in the archive? "
        "Reply with only the code."
    )


def _cache_system(lines: int = 160) -> str:
    filler = "\n".join(
        f"Reference line {i:04d}: The quick brown fox jumps over the lazy dog while "
        "the archive records the calendar, the garden and the river."
        for i in range(lines)
    )
    return (
        "You are a concise assistant. Use the reference notes when relevant.\n\n"
        + filler
    )


def _ps_summary() -> list[dict]:
    try:
        ps = _request("/api/ps", None, timeout=30)
    except Exception as exc:
        return [{"error": str(exc)[:200]}]
    return [
        {
            "name": entry.get("name") or entry.get("model"),
            "size_gb": round((entry.get("size") or 0) / 1e9, 2),
            "size_vram_gb": round((entry.get("size_vram") or 0) / 1e9, 2),
            "context_length": entry.get("context_length"),
        }
        for entry in ps.get("models", [])
    ]


def _metadata() -> dict:
    from assistant.backend.config import settings

    tags = _request("/api/tags", None, timeout=30)
    show = _request("/api/show", {"model": QWEN4}, timeout=30)
    details = show.get("details") or {}
    info = show.get("model_info") or {}
    keys = (
        "chat_model",
        "tools_model",
        "utility_model",
        "embedding_model",
        "math_model",
        "max_model",
        "chat_num_ctx",
        "utility_num_ctx",
        "tools_num_ctx",
        "math_num_ctx",
        "max_num_ctx",
        "chat_think_default",
        "think_num_predict_cap",
        "ollama_keep_alive",
        "tools_keep_alive",
        "max_tool_rounds",
        "max_tool_rounds_deep",
    )
    return {
        "qwen4_tag": next(
            (m for m in tags.get("models", []) if m.get("name") == QWEN4), None
        ),
        "show": {
            "capabilities": show.get("capabilities"),
            "thinking": show.get("thinking"),
            "renderer": show.get("renderer"),
            "parser": show.get("parser"),
            "template": show.get("template"),
            "template_source": show.get("template_source"),
            "parameters": show.get("parameters"),
            "serving_context_length": show.get("serving_context_length"),
            "requires": show.get("requires"),
            "details": details,
            "projector_info": show.get("projector_info"),
            "model_info": {
                key: value
                for key, value in info.items()
                if key.startswith(("general.", "qwen4exp.context", "qwen4exp.expert",
                                   "qwen4exp.block", "qwen4exp.embedding_length",
                                   "qwen4exp.attention.head_count", "qwen4exp.rope"))
            },
        },
        "settings": {key: getattr(settings, key, None) for key in keys},
        "ps_start": _ps_summary(),
    }


def probe_tools() -> dict:
    from assistant.backend.pipeline.search import WebSearchTool
    from assistant.backend.pipeline.tools import builtin_tools

    tools = builtin_tools(WebSearchTool(enabled=True))
    known = {tool["function"]["name"] for tool in tools}
    schema_chars = len(json.dumps(tools))
    opts = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 512}
    messages_system = {"role": "system", "content": TOOL_SYSTEM}
    singles = []
    for prompt, expected in SINGLE_TOOL_CASES:
        out = _chat(
            QWEN4,
            [messages_system, {"role": "user", "content": prompt}],
            think=False,
            options=opts,
            tools=tools,
        )
        names = _tool_names(out.get("tool_calls") or [])
        row = {
            "prompt": prompt,
            "expected": expected,
            "called": names,
            "valid_call": bool(names) and _tool_args_valid(out.get("tool_calls") or [], known),
            "expected_first": bool(names) and names[0] == expected,
            **{k: out.get(k) for k in ("wall_s", "error", "done_reason",
                                       "prompt_eval_count", "eval_count")},
        }
        if isinstance(out.get("tool_calls"), list):
            row["tool_call_count"] = len(out["tool_calls"])
        singles.append(row)
    multi = []
    for case in MULTI_TOOL_CASES:
        out = _chat(
            QWEN4,
            [messages_system, {"role": "user", "content": case["prompt"]}],
            think=False,
            options=opts,
            tools=tools,
        )
        names = _tool_names(out.get("tool_calls") or [])
        multi.append(
            {
                "id": case["id"],
                "prompt": case["prompt"],
                "expect_names": case["expect_names"],
                "called": names,
                "call_count": len(names),
                "more_than_one": len(names) > 1,
                "valid_call": _tool_args_valid(out.get("tool_calls") or [], known),
                **{k: out.get(k) for k in ("wall_s", "error", "done_reason")},
            }
        )
    return {
        "tool_count": len(tools),
        "tool_names": sorted(known),
        "schema_chars": schema_chars,
        "single": singles,
        "single_valid": sum(1 for row in singles if row["valid_call"]),
        "single_expected_first": sum(1 for row in singles if row["expected_first"]),
        "multi": multi,
        "multi_prompts_with_multiple_calls": sum(
            1 for row in multi if row["more_than_one"]
        ),
    }


def _extract_call(model: str, prompt: str, mode: str, num_ctx: int, seed=42) -> dict:
    options = {"temperature": 0, "num_ctx": num_ctx, "num_predict": 256}
    if seed is not None:
        options["seed"] = seed
    format_value = EXTRACT_SCHEMA if mode == "schema" else "json"
    out = _chat(
        model,
        [
            {"role": "system", "content": EXTRACT_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        think=False,
        options=options,
        format=format_value,
    )
    parsed, parse_error = _parse_json(out.get("content") or "")
    return {
        **out,
        "parsed": parsed,
        "parse_ok": parsed is not None,
        "parse_error": parse_error,
        "schema_ok": _schema_valid(parsed),
    }


def probe_structured() -> dict:
    rows = []
    for mode in ("json", "schema"):
        for spec in EXTRACT_PAYLOADS:
            out = _extract_call(QWEN4, spec["prompt"], mode, 8192)
            rows.append(
                {
                    "mode": mode,
                    "id": spec["id"],
                    "wall_s": out.get("wall_s"),
                    "error": out.get("error"),
                    "parse_ok": out.get("parse_ok"),
                    "schema_ok": out.get("schema_ok"),
                    "fact_hits": _fact_hits(out.get("parsed"), spec["expected"]),
                    "fact_total": len(spec["expected"]),
                    "eval_count": out.get("eval_count"),
                    "done_reason": out.get("done_reason"),
                    "content": out.get("content"),
                }
            )
    summary = {}
    for mode in ("json", "schema"):
        selected = [row for row in rows if row["mode"] == mode]
        summary[mode] = {
            "parse_ok": sum(1 for row in selected if row["parse_ok"]),
            "schema_ok": sum(1 for row in selected if row["schema_ok"]),
            "median_wall_s": _median([row["wall_s"] for row in selected if row.get("wall_s")]),
            "fact_hits": sum(r["fact_hits"] for r in selected),
            "fact_total": sum(r["fact_total"] for r in selected),
        }
    return {"rows": rows, "summary": summary}


def probe_thinking() -> dict:
    rows = []
    opts = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 512}
    for condition, think in THINK_CONDITIONS:
        for case in THINK_CASES:
            out = _chat(
                QWEN4,
                [
                    {"role": "system", "content": "Answer accurately and concisely."},
                    {"role": "user", "content": case["prompt"]},
                ],
                think=think,
                options=opts,
            )
            content = out.get("content") or ""
            rows.append(
                {
                    "condition": condition,
                    "id": case["id"],
                    "expected": case["expected"],
                    "check_ok": any(
                        re.search(pattern, content, re.IGNORECASE)
                        for pattern in case["check"]
                    ),
                    "thinking_chars": len(out.get("thinking") or ""),
                    "content_has_think_tag": "<think>" in content,
                    "message_keys": out.get("response_message_keys"),
                    **{k: out.get(k) for k in (
                        "wall_s", "error", "done_reason", "eval_count",
                        "thinking",
                    )},
                    "content_head": content[:260],
                }
            )
    summary = {}
    for condition, _ in THINK_CONDITIONS:
        selected = [row for row in rows if row["condition"] == condition]
        ok = [row for row in selected if row.get("wall_s") and not row.get("error")]
        summary[condition] = {
            "errors": sum(1 for row in selected if row.get("error")),
            "truncated": sum(1 for row in selected if row["done_reason"] == "length"),
            "correct_checks": sum(1 for row in selected if row["check_ok"]),
            "median_wall_s": _median([r["wall_s"] for r in ok]),
            "median_eval_tokens": _median(
                [r["eval_count"] for r in ok if r.get("eval_count") is not None]
            ),
            "thinking_present": sum(
                1 for row in selected if (row.get("thinking_chars") or 0) > 0
            ),
        }
    tool_rows = []
    from assistant.backend.pipeline.search import WebSearchTool
    from assistant.backend.pipeline.tools import builtin_tools

    tools = builtin_tools(WebSearchTool(enabled=True))
    known = {tool["function"]["name"] for tool in tools}
    for condition, think in (("false", False), ("true", True)):
        out = _chat(
            QWEN4,
            [
                {"role": "system", "content": TOOL_SYSTEM},
                {"role": "user", "content": "List every file in my sandbox."},
            ],
            think=think,
            options=opts,
            tools=tools,
        )
        names = _tool_names(out.get("tool_calls") or [])
        tool_rows.append(
            {
                "condition": condition,
                "called": names,
                "valid_call": _tool_args_valid(out.get("tool_calls") or [], known),
                "thinking_chars": len(out.get("thinking") or ""),
                **{k: out.get(k) for k in ("wall_s", "error", "done_reason")},
            }
        )
    return {"rows": rows, "summary": summary, "thinking_tools": tool_rows}


def probe_long_context() -> dict:
    prompt = _long_context_prompt(900)
    out = _chat(
        QWEN4,
        [
            {"role": "system", "content": "Answer only from the supplied archive."},
            {"role": "user", "content": prompt},
        ],
        think=False,
        options={"temperature": 0, "seed": 42, "num_ctx": 32768, "num_predict": 64},
        timeout=900,
    )
    needle = "Q4-NEEDLE-7319"
    prefix = _cache_system(160)
    cache_calls = []
    for index, word in enumerate(("alpha", "beta")):
        call = _chat(
            QWEN4,
            [
                {"role": "system", "content": prefix},
                {"role": "user", "content": f"Reply with the single word: {word}"},
            ],
            think=False,
            options={"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 16},
        )
        cache_calls.append(
            {
                "index": index,
                "requested_word": word,
                "content": (call.get("content") or "").strip()[:80],
                **{k: call.get(k) for k in (
                    "wall_s", "error", "done_reason", "prompt_eval_count",
                    "prompt_eval_duration_ms", "eval_count", "load_duration_ms",
                )},
            }
        )
    first, second = cache_calls
    prefill_ratio = (
        round(second["prompt_eval_duration_ms"] / first["prompt_eval_duration_ms"], 3)
        if first.get("prompt_eval_duration_ms") and second.get("prompt_eval_duration_ms")
        else None
    )
    wall_ratio = (
        round(second["wall_s"] / first["wall_s"], 3)
        if first.get("wall_s") and second.get("wall_s")
        else None
    )
    return {
        "needle": {
            "prompt_chars": len(prompt),
            "answer_contains_needle": needle in (out.get("content") or ""),
            "content": (out.get("content") or "")[:200],
            **{k: out.get(k) for k in (
                "wall_s", "error", "done_reason", "prompt_eval_count",
                "prompt_eval_duration_ms", "eval_count", "load_duration_ms",
            )},
        },
        "cache_pair": cache_calls,
        "cache_prefill_ratio_second_over_first": prefill_ratio,
        "cache_wall_ratio_second_over_first": wall_ratio,
    }


def probe_sampling() -> dict:
    extraction = []
    for temp in (0.0, 0.7):
        for spec in EXTRACT_PAYLOADS:
            for repeat in range(3):
                out = _chat(
                    QWEN4,
                    [
                        {"role": "system", "content": EXTRACT_SYSTEM},
                        {"role": "user", "content": spec["prompt"]},
                    ],
                    think=False,
                    options={
                        "temperature": temp,
                        "num_ctx": 8192,
                        "num_predict": 256,
                    },
                    format="json",
                )
                parsed, _ = _parse_json(out.get("content") or "")
                extraction.append(
                    {
                        "temperature": temp,
                        "id": spec["id"],
                        "repeat": repeat,
                        "parse_ok": parsed is not None,
                        "schema_ok": _schema_valid(parsed),
                        "normalized": json.dumps(parsed, sort_keys=True)
                        if parsed is not None
                        else None,
                        "fact_hits": _fact_hits(parsed, spec["expected"]),
                        "fact_total": len(spec["expected"]),
                        "wall_s": out.get("wall_s"),
                        "error": out.get("error"),
                    }
                )
    extraction_summary = {}
    for temp in (0.0, 0.7):
        selected = [row for row in extraction if row["temperature"] == temp]
        per_prompt_unique = {}
        for spec in EXTRACT_PAYLOADS:
            prompt_rows = [r for r in selected if r["id"] == spec["id"]]
            per_prompt_unique[spec["id"]] = len(
                {r["normalized"] for r in prompt_rows if r["normalized"] is not None}
            )
        extraction_summary[str(temp)] = {
            "parse_ok": sum(1 for row in selected if row["parse_ok"]),
            "schema_ok": sum(1 for row in selected if row["schema_ok"]),
            "fact_hits": sum(row["fact_hits"] for row in selected),
            "fact_total": sum(row["fact_total"] for row in selected),
            "unique_outputs_per_prompt": per_prompt_unique,
            "median_wall_s": _median(
                [row["wall_s"] for row in selected if row.get("wall_s")]
            ),
        }

    chat_rows = []
    for condition, base_options in CHAT_SAMPLING_CONDITIONS:
        for repeat in range(2):
            for case_id, prompt in CHAT_CONSTRAINTS:
                options = {"seed": 42, "num_ctx": 8192, "num_predict": 64, **base_options}
                out = _chat(
                    QWEN4,
                    [{"role": "user", "content": prompt}],
                    think=False,
                    options=options,
                )
                content = out.get("content") or ""
                chat_rows.append(
                    {
                        "condition": condition,
                        "repeat": repeat,
                        "id": case_id,
                        "passed": _chat_pass(case_id, content),
                        "content": content[:120],
                        "wall_s": out.get("wall_s"),
                        "error": out.get("error"),
                        "eval_count": out.get("eval_count"),
                    }
                )
    chat_summary = {}
    for condition, _ in CHAT_SAMPLING_CONDITIONS:
        selected = [row for row in chat_rows if row["condition"] == condition]
        chat_summary[condition] = {
            "passed": sum(1 for row in selected if row["passed"]),
            "total": len(selected),
            "median_wall_s": _median(
                [row["wall_s"] for row in selected if row.get("wall_s")]
            ),
            "errors": sum(1 for row in selected if row.get("error")),
        }
    return {
        "extraction_rows": extraction,
        "extraction_summary": extraction_summary,
        "chat_rows": chat_rows,
        "chat_summary": chat_summary,
    }


def probe_vision() -> dict:
    png = _png_two_red_squares()
    image_b64 = base64.b64encode(png).decode("ascii")
    out = _chat(
        QWEN4,
        [
            {
                "role": "user",
                "content": VISION_PROMPT,
                "images": [image_b64],
            }
        ],
        think=False,
        options={"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 128},
    )
    content = (out.get("content") or "").lower()
    return {
        "image_png_bytes": len(png),
        "answer": out.get("content"),
        "mentions_two": "two" in content or "2" in content,
        "mentions_red": "red" in content,
        "mentions_white_background": "white" in content,
        **{k: out.get(k) for k in ("wall_s", "error", "done_reason", "eval_count")},
    }


def probe_role_allocation() -> dict:
    utility_extract = []
    for spec in EXTRACT_PAYLOADS:
        out = _chat(
            UTILITY,
            [
                {"role": "system", "content": EXTRACT_SYSTEM},
                {"role": "user", "content": spec["prompt"]},
            ],
            think=False,
            options={"temperature": 0, "seed": 42, "num_ctx": 4096, "num_predict": 256},
            format="json",
        )
        parsed, _ = _parse_json(out.get("content") or "")
        utility_extract.append(
            {
                "id": spec["id"],
                "parse_ok": parsed is not None,
                "schema_ok": _schema_valid(parsed),
                "fact_hits": _fact_hits(parsed, spec["expected"]),
                "fact_total": len(spec["expected"]),
                "wall_s": out.get("wall_s"),
                "error": out.get("error"),
                "content": (out.get("content") or "")[:240],
            }
        )
    summary_rows = []
    for model, num_ctx in ((UTILITY, 4096), (QWEN4, 8192)):
        out = _chat(
            model,
            [
                {"role": "system", "content": SUMMARY_SYSTEM},
                {"role": "user", "content": SUMMARY_USER},
            ],
            think=False,
            options={"temperature": 0.3, "seed": 42, "num_ctx": num_ctx,
                     "num_predict": 128},
        )
        text = (out.get("content") or "").lower()
        summary_rows.append(
            {
                "model": model,
                "mentions_ana": "ana" in text,
                "mentions_lisbon": "lisbon" in text,
                "mentions_trek": "trek" in text,
                "content": out.get("content"),
                "wall_s": out.get("wall_s"),
                "error": out.get("error"),
            }
        )
    return {
        "utility_extract": utility_extract,
        "utility_summary": summary_rows,
        "ps_after": _ps_summary(),
    }


def _restore_qwen4_context() -> None:
    """Leave qwen4 loaded at the app's 32k window for the next real turn."""
    _chat(
        QWEN4,
        [{"role": "user", "content": "Reply with the single word: ok"}],
        think=False,
        options={"temperature": 0, "num_ctx": 32768, "num_predict": 4},
        keep_alive=-1,
        timeout=300,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default="/app/assistant/experiments/qwen4_capabilities/result.json",
    )
    args = parser.parse_args()
    output: dict = {"model": QWEN4, "utility_model": UTILITY}
    output["metadata"] = _metadata()
    print("metadata recorded", flush=True)
    output["tools"] = probe_tools()
    print("tools:", output["tools"]["single_valid"], "valid;",
          output["tools"]["multi_prompts_with_multiple_calls"], "multi", flush=True)
    output["structured"] = probe_structured()
    print("structured:", output["structured"]["summary"], flush=True)
    output["thinking"] = probe_thinking()
    print("thinking:", output["thinking"]["summary"], flush=True)
    output["long_context"] = probe_long_context()
    print("long_context needle:", output["long_context"]["needle"].get("wall_s"),
          "cache ratio:", output["long_context"].get("cache_prefill_ratio_second_over_first"),
          flush=True)
    output["sampling"] = probe_sampling()
    print("sampling:", output["sampling"]["extraction_summary"],
          output["sampling"]["chat_summary"], flush=True)
    output["vision"] = probe_vision()
    print("vision:", output["vision"].get("answer"), flush=True)
    output["role_allocation"] = probe_role_allocation()
    print("role ps:", output["role_allocation"]["ps_after"], flush=True)
    _restore_qwen4_context()
    Path(args.out).write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print("wrote", args.out, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
