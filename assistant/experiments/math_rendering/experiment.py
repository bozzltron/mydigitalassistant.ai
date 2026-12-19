#!/usr/bin/env python3
"""H6 model probe: plain vs TeX notation contract on qwen4.

See plan.md (pre-registered before any data was collected). Calls only the local
Ollama endpoint; no dependency is installed and no app config/prompt is changed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import time
import urllib.request
from pathlib import Path

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("MATH_EXPERIMENT_MODEL", "qwen4:35b-a3b-q4_K_M")

SYSTEM_PLAIN = "You are a helpful assistant. Answer concisely."
SYSTEM_TEX = (
    "You are a helpful assistant. Answer concisely. "
    "For mathematics, use TeX delimiters: $...$ for inline math and $$...$$ for "
    "display math. Use plain text/Unicode when TeX is not needed. Keep currency "
    "amounts as plain text (for example $5) and do not wrap them in math "
    "delimiters."
)

PROMPTS = [
    {
        "id": "fraction",
        "prompt": "Add 1/3 and 1/2, showing the steps.",
        "expected": "5/6",
        "check": [r"5\s*/\s*6", r"\\frac\{5\}\{6\}"],
    },
    {
        "id": "quadratic_equation",
        "prompt": "Solve x^2 - 5x + 6 = 0, showing the steps.",
        "expected": "x = 2 or x = 3",
        "check": [r"x\s*=\s*2", r"x\s*=\s*3"],
    },
    {
        "id": "sum_formula",
        "prompt": "Give the formula for the sum of the first n positive integers.",
        "expected": "n(n+1)/2",
        "check": [
            r"n\s*\(\s*n\s*\+\s*1\s*\)\s*/\s*2",
            r"\\frac\{n\s*\(\s*n\s*\+\s*1\s*\)\}\{2\}",
        ],
    },
    {
        "id": "quadratic_formula",
        "prompt": "Give the quadratic formula and its discriminant.",
        "expected": "x = (-b +/- sqrt(b^2-4ac))/(2a), discriminant b^2-4ac",
        "check": [r"sqrt", r"2\s*a|2a", r"4\s*a\s*c|4ac"],
    },
    {
        "id": "matrix_product",
        "prompt": (
            "Multiply the 2x2 matrices [[1, 2], [3, 4]] and [[5, 6], [7, 8]] "
            "and show the result."
        ),
        "expected": "[[19, 22], [43, 50]]",
        "check": [r"19", r"22", r"43", r"50"],
    },
    {
        "id": "derivative",
        "prompt": "What is the derivative of sin(x^2) with respect to x?",
        "expected": "2x cos(x^2)",
        "check": [r"2\s*x", r"cos", r"x\^2|x\s*\^?\s*2|x\s*²"],
    },
    {
        "id": "currency",
        "prompt": "A coffee costs $5 and a pastry costs $3. What is the total?",
        "expected": "$8",
        "check": [r"\b8\b"],
    },
]

# TeX delimiter detection with the proposed currency-safe parser rule:
# an inline opener `$` is not followed by whitespace, and its closer is not
# preceded by whitespace. `$$...$$` is display math.
_DISPLAY_RE = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_INLINE_RE = re.compile(r"(?<!\$)\$(?![\s$])([^$\n]+?)(?<![\s$])\$(?!\$)")


def _delimiter_metrics(text: str) -> dict:
    display = len(_DISPLAY_RE.findall(text))
    without_display = _DISPLAY_RE.sub("", text)
    inline = len(_INLINE_RE.findall(without_display))
    leftover = _INLINE_RE.sub("", without_display)
    return {
        "display_pairs": display,
        "inline_pairs": inline,
        "tex_used": (display + inline) > 0,
        "stray_dollars": leftover.count("$"),
        "balanced_under_rule": leftover.count("$") == 0,
        "currency_dollars": len(re.findall(r"\$\d[\d,.]*", text)),
    }


def _call(path: str, payload: dict | None = None, timeout: int = 900) -> dict:
    request = urllib.request.Request(
        f"{OLLAMA}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _chat(system: str, prompt: str, *, stream: bool = True) -> dict:
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": stream,
        "think": False,
        "options": {
            "temperature": 0,
            "seed": 42,
            "num_ctx": 4096,
            "num_predict": 512,
        },
    }
    started = time.monotonic()
    content = ""
    first_token = None
    final: dict = {}
    request = urllib.request.Request(
        f"{OLLAMA}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=900) as response:
        for raw in response:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            chunk = json.loads(line)
            delta = (chunk.get("message") or {}).get("content") or ""
            if delta and first_token is None:
                first_token = time.monotonic() - started
            content += delta
            if chunk.get("done"):
                final = chunk
                break
    total = time.monotonic() - started
    return {
        "response": content,
        "first_token_s": round(first_token if first_token is not None else total, 3),
        "total_s": round(total, 3),
        "eval_count": final.get("eval_count"),
        "eval_duration_ns": final.get("eval_duration"),
        "done_reason": final.get("done_reason"),
        "prompt_eval_count": final.get("prompt_eval_count"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default="/app/assistant/experiments/math_rendering/result.json",
    )
    args = parser.parse_args()

    tags = _call("/api/tags", None, timeout=30)
    model_info = next(
        (m for m in tags.get("models", []) if m.get("name") == MODEL),
        None,
    )
    ps = _call("/api/ps", None, timeout=30)

    results: list[dict] = []
    for spec in PROMPTS:
        for condition, system in (("plain", SYSTEM_PLAIN), ("tex", SYSTEM_TEX)):
            call = _chat(system, spec["prompt"])
            metrics = _delimiter_metrics(call["response"])
            checks = [
                bool(re.search(pattern, call["response"], re.IGNORECASE))
                for pattern in spec["check"]
            ]
            results.append(
                {
                    "condition": condition,
                    "id": spec["id"],
                    "prompt": spec["prompt"],
                    "expected": spec["expected"],
                    "response": call["response"],
                    **metrics,
                    "check_hits": sum(checks),
                    "check_total": len(checks),
                    "auto_correct_hint": all(checks),
                    **{
                        key: call[key]
                        for key in (
                            "first_token_s",
                            "total_s",
                            "eval_count",
                            "eval_duration_ns",
                            "done_reason",
                            "prompt_eval_count",
                        )
                    },
                }
            )

    summary: dict = {}
    for condition in ("plain", "tex"):
        rows = [r for r in results if r["condition"] == condition]
        math_rows = [r for r in rows if r["id"] != "currency"]
        total_times = [r["total_s"] for r in rows]
        ttft = [r["first_token_s"] for r in rows]
        tokens = [r["eval_count"] or 0 for r in rows]
        summary[condition] = {
            "prompts": len(rows),
            "auto_correct": sum(1 for r in rows if r["auto_correct_hint"]),
            "truncated": sum(1 for r in rows if r["done_reason"] == "length"),
            "median_total_s": round(statistics.median(total_times), 3),
            "mean_total_s": round(statistics.mean(total_times), 3),
            "max_total_s": round(max(total_times), 3),
            "median_first_token_s": round(statistics.median(ttft), 3),
            "total_eval_tokens": sum(tokens),
            "median_eval_tokens": statistics.median(tokens),
            "math_tex_used": sum(1 for r in math_rows if r["tex_used"]),
            "math_balanced": sum(1 for r in math_rows if r["balanced_under_rule"]),
            "math_display_pairs": sum(r["display_pairs"] for r in math_rows),
            "math_inline_pairs": sum(r["inline_pairs"] for r in math_rows),
            "currency_stray_dollars": next(
                (r["stray_dollars"] for r in rows if r["id"] == "currency"), None
            ),
        }
    plain_median = summary["plain"]["median_total_s"]
    tex_median = summary["tex"]["median_total_s"]
    summary["median_latency_ratio_tex_over_plain"] = (
        round(tex_median / plain_median, 3) if plain_median else None
    )

    output = {
        "model": {
            "name": MODEL,
            "declared": {
                key: model_info.get(key) for key in ("digest", "size", "modified_at")
            }
            if model_info
            else None,
            "details": model_info.get("details") if model_info else None,
            "loaded": next(
                (
                    {
                        "context_length": entry.get("context_length"),
                        "size_vram": entry.get("size_vram"),
                    }
                    for entry in ps.get("models", [])
                    if entry.get("name") == MODEL
                ),
                None,
            ),
        },
        "conditions": {"plain": SYSTEM_PLAIN, "tex": SYSTEM_TEX},
        "options": {
            "temperature": 0,
            "seed": 42,
            "num_ctx": 4096,
            "num_predict": 512,
            "think": False,
        },
        "summary": summary,
        "results": results,
    }
    Path(args.out).write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")

    print(f"model={MODEL} declared={output['model']['declared']}")
    print(json.dumps(summary, indent=2))
    for condition in ("plain", "tex"):
        print(f"\n=== {condition} ===")
        for row in results:
            if row["condition"] != condition:
                continue
            print(
                f"[{row['id']}] {row['total_s']:.2f}s ttft={row['first_token_s']:.2f}s "
                f"tok={row['eval_count']} delims=$${row['display_pairs']}/${row['inline_pairs']} "
                f"stray={row['stray_dollars']} auto={row['check_hits']}/{row['check_total']} "
                f"done={row['done_reason']}"
            )
            print(row["response"].strip())
            print("-" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
