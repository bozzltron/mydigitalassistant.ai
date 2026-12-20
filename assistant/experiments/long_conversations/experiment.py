#!/usr/bin/env python3
"""H11 long-conversation compaction/scale probe (synthetic sessions, local Ollama).

See plan.md (pre-registered). No live brain; temporary SQLite DB only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from assistant.backend.config import settings
from assistant.backend.db.schema import init_db
from assistant.backend.memory.retrieval import Retriever, format_memory_context
from assistant.backend.memory.store import MemoryStore
from assistant.backend.pipeline.context_budget import history_char_limit
from assistant.backend.pipeline.llm_client import (
    ChatMessage,
    OllamaClient,
    build_system_prompt,
    compact_messages,
)
from assistant.backend.pipeline.orchestrator import Orchestrator
from assistant.backend.scheduler.summarizer import Summarizer

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
SIZES = (20, 50, 100)
GOLD_EARLY = ["42000", "42,000"]
GOLD_MIDDLE = ["reykjavik"]
GOLD_LATE = ["thursday"]
GOLD_CONTROL = ["cedar"]
QUERIES = [
    {
        "id": "early",
        "question": "What is the Project Atlas programme budget?",
        "gold": GOLD_EARLY,
    },
    {
        "id": "middle",
        "question": "Which city is the Project Atlas launch city?",
        "gold": GOLD_MIDDLE,
    },
    {
        "id": "late",
        "question": "What day is the final Project Atlas safety review?",
        "gold": GOLD_LATE,
    },
    {
        "id": "control",
        "question": "Which room is the Project Atlas demo room?",
        "gold": GOLD_CONTROL,
    },
]
STATUS_QUERY = "What is the current status of Project Atlas?"


def _normalize(text: str) -> str:
    return (text or "").lower().replace(",", "").replace(" ", "")


def _has_gold(text: str, gold: list[str]) -> bool:
    normalized = _normalize(text)
    return any(_normalize(token) in normalized for token in gold)


def _exchange_text(index: int, size: int, role: str) -> str:
    early = 1
    middle = size // 2
    late = size - 12
    control = size - 2
    if role == "user":
        if index == early:
            return (
                "I need to lock down the numbers for Project Atlas. The Atlas "
                "programme budget is 42,000 dollars."
            )
        if index == middle:
            return "Next Atlas question: the Atlas launch city is Reykjavik."
        if index == late:
            return (
                "Reminder for Project Atlas: the final Atlas safety review is "
                "on Thursday."
            )
        if index == control:
            return "The Atlas demo room is Cedar."
        return (
            f"Project Atlas planning log {index}: let's review task group "
            f"{index % 7} and update the schedule notes."
        )
    if index == early:
        return "Noted — the Atlas programme budget is 42,000 dollars."
    if index == middle:
        return "Confirmed: the Atlas launch city is Reykjavik."
    if index == late:
        return "Saved: the final Atlas safety review is on Thursday."
    if index == control:
        return "Confirmed: the Atlas demo room is Cedar."
    return (
        f"Atlas planning log {index} recorded: task group {index % 7} remains "
        "on the checklist and the schedule notes are updated."
    )


async def _make_session(
    store: MemoryStore, ollama: OllamaClient, user_id: int, size: int
) -> tuple[str, list]:
    session_id = f"synthetic-atlas-{size}"
    episodes = []
    for index in range(size):
        for role in ("user", "assistant"):
            ep = await store.create_episode(
                user_id=user_id,
                session_id=session_id,
                role=role,
                content=_exchange_text(index, size, role),
            )
            episodes.append(ep)
    embeddings = await ollama.embed([ep.content for ep in episodes])
    for ep, emb in zip(episodes, embeddings, strict=True):
        await store.store_episode_embedding(
            ep.id, emb.embedding, settings.embedding_model
        )
    return session_id, episodes


async def _rolling_summary(
    ollama: OllamaClient, episodes: list, tail_episodes: int
) -> dict:
    """Fold older episodes in 20-episode chunks into one bounded running summary."""
    old = episodes[:-tail_episodes] if tail_episodes else episodes
    chunks = [old[i : i + 20] for i in range(0, len(old), 20)]
    running = ""
    started = time.monotonic()
    calls = 0
    for chunk in chunks:
        lines = "\n".join(
            f"{'User' if ep.role == 'user' else 'Assistant'}: {ep.content[:500]}"
            for ep in chunk
        )
        prompt = (
            "Update the running summary of this Project Atlas conversation with "
            "the new excerpt. Keep every concrete name, number, date, decision "
            "and fact from both the previous summary and the excerpt. Be concise "
            "and factual (max 180 words).\n\n"
            f"Previous summary:\n{running or '(none)'}\n\nNew excerpt:\n{lines}"
        )
        resp = await ollama.chat(
            [
                ChatMessage(
                    role="system",
                    content="You maintain a concise factual running conversation summary.",
                ),
                ChatMessage(role="user", content=prompt),
            ],
            model=settings.utility_model,
            temperature=0.0,
            think=False,
            num_predict=400,
        )
        running = (resp.content or "").strip()
        calls += 1
    return {
        "chunks": len(chunks),
        "calls": calls,
        "summary": running,
        "wall_s": round(time.monotonic() - started, 3),
        "gold": {
            "early": _has_gold(running, GOLD_EARLY),
            "middle": _has_gold(running, GOLD_MIDDLE),
            "late": _has_gold(running, GOLD_LATE),
            "control": _has_gold(running, GOLD_CONTROL),
        },
    }


def _build_current_messages(
    user_id: int,
    session_id: str,
    query: str,
    context,
    history: list,
    extra_section: str = "",
) -> list[ChatMessage]:
    budget = Orchestrator._memory_char_budget("functional", "", "")
    formatted = format_memory_context(context, max_memory_chars=budget)
    if extra_section:
        formatted = f"{formatted}\n\n{extra_section}"
    system_prompt = build_system_prompt(
        memory_context=formatted,
        task_type="functional",
        current_datetime="2026-12-19T12:00:00",
    )
    return [
        ChatMessage(role="system", content=system_prompt),
        *history,
        ChatMessage(role="user", content=query),
    ]


async def _retriever_probe(
    store: MemoryStore, ollama: OllamaClient, retriever: Retriever, user_id: int
) -> dict:
    """Cross-session: a second session asks about an earlier session's fact."""
    cross_user = await store.create_user("cross-session")
    a_id, b_id = "cross-atlas-a", "cross-atlas-b"
    a_turns = [
        ("user", "The Atlas programme budget is 42,000 dollars."),
        ("assistant", "Noted: the Atlas programme budget is 42,000 dollars."),
        ("user", "Let's keep the launch planning in October."),
        ("assistant", "October is noted for the Atlas launch planning."),
    ]
    b_turns = [
        ("user", "I am checking our earlier notes about Atlas."),
        ("assistant", "I can look back at the earlier Atlas notes."),
        ("user", "We should confirm the travel group next."),
        ("assistant", "The upcoming travel group is on the checklist."),
    ]
    for sid, turns in ((a_id, a_turns), (b_id, b_turns)):
        eps = []
        for role, content in turns:
            eps.append(
                await store.create_episode(
                    user_id=cross_user.id, session_id=sid, role=role, content=content
                )
            )
        embs = await ollama.embed([ep.content for ep in eps])
        for ep, emb in zip(eps, embs, strict=True):
            await store.store_episode_embedding(
                ep.id, emb.embedding, settings.embedding_model
            )
    ctx = await retriever.retrieve(
        "What was the Project Atlas programme budget we agreed earlier?",
        cross_user.id,
        session_id=b_id,
    )
    hits = [ep.content for ep, _sim in ctx.past_conversations]
    return {
        "query": "What was the Project Atlas programme budget we agreed earlier?",
        "past_count": len(ctx.past_conversations),
        "session_a_budget_retrieved": any(
            _has_gold(content, GOLD_EARLY) for content in hits
        ),
        "top_content": hits[:3],
    }


def _tool_guard_probe() -> dict:
    messages = [
        ChatMessage(role="system", content="SYS"),
        ChatMessage(role="user", content="old user request"),
        ChatMessage(role="assistant", content="calling tool"),
        ChatMessage(role="tool", content="large old tool result"),
        ChatMessage(role="user", content="latest user request"),
    ]
    compacted = compact_messages(messages)
    huge = [SimpleNamespace(role="user", content="x" * 100_000)]
    bounded = Orchestrator._bounded_history(huge)
    return {
        "compact_roles": [m.role for m in compacted],
        "compact_contents": [m.content for m in compacted],
        "system_preserved": any(m.content == "SYS" for m in compacted),
        "latest_user_preserved": any(
            m.content == "latest user request" for m in compacted
        ),
        "history_char_limit": history_char_limit(),
        "bounded_history_turns": len(bounded),
        "bounded_history_truncated": bounded[0].content.endswith(
            "[earlier turn truncated to fit the context window]"
        ),
        "bounded_history_len": len(bounded[0].content),
    }


async def run(out_path: str) -> dict:
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "long-conversations.db"
    await init_db(str(db_path))
    store = MemoryStore(str(db_path))
    ollama = OllamaClient(
        base_url=OLLAMA,
        chat_model=settings.chat_model,
        utility_model=settings.utility_model,
        embedding_model=settings.embedding_model,
        timeout=300,
    )
    retriever = Retriever(store=store, llm_client=ollama)
    # One account per session size: retrieval must not pull another size's
    # (possibly complete) summary frame into this session's measurement.
    users: dict[int, object] = {}
    result: dict = {
        "ollama": OLLAMA,
        "settings": {
            "chat_model": settings.chat_model,
            "utility_model": settings.utility_model,
            "embedding_model": settings.embedding_model,
            "verbatim_history_turns": settings.verbatim_history_turns,
            "chat_num_ctx": settings.chat_num_ctx,
            "max_system_prompt_chars": settings.max_system_prompt_chars,
            "summarization_max_chars": settings.summarization_max_chars,
            "retrieval_episode_limit": settings.retrieval_episode_limit,
            "max_episode_digest_chars": settings.max_episode_digest_chars,
        },
        "sessions": {},
        "answer_probe": {},
        "cross_session": None,
        "tool_guard": _tool_guard_probe(),
    }
    sessions: dict[int, tuple[str, list]] = {}

    for size in SIZES:
        session_user = await store.create_user(f"synthetic-long-{size}")
        users[size] = session_user
        session_id, episodes = await _make_session(
            store, ollama, session_user.id, size
        )
        sessions[size] = (session_id, episodes)
        print(f"session {size} episodes={len(episodes)}", flush=True)
        summarizer = Summarizer(store=store, llm_client=ollama)
        started = time.monotonic()
        summary_result = await summarizer.summarize_session(
            session_id, session_user.id
        )
        summary_wall = round(time.monotonic() - started, 3)
        slots = await store.get_conversation_summary_slots(
            session_id, session_user.id
        )
        summary_text = (summary_result.summary if summary_result else "") or slots.get(
            "summary", ""
        )
        history_eps = episodes[-settings.verbatim_history_turns :]
        history = Orchestrator._bounded_history(history_eps)
        ctx = await retriever.retrieve(
            STATUS_QUERY, session_user.id, session_id=session_id
        )
        messages = _build_current_messages(
            session_user.id, session_id, STATUS_QUERY, ctx, history
        )
        prompt_chars = sum(len(m.content) for m in messages)
        summary_auto = [
            rf.frame.name
            for rf in ctx.retrieved_frames
            if rf.frame.type == "conversation_summary"
        ]
        result["sessions"][str(size)] = {
            "session_id": session_id,
            "exchanges": size,
            "episodes": len(episodes),
            "history_messages": len(history),
            "history_chars": sum(len(m.content) for m in history),
            "history_roles": [m.role for m in history],
            "history_has_control": any("Cedar" in m.content for m in history),
            "retrieval_past_count": len(ctx.past_conversations),
            "retrieval_past_has_early": any(
                _has_gold(ep.content, GOLD_EARLY) for ep, _ in ctx.past_conversations
            ),
            "summary_auto_retrieved": summary_auto,
            "summary": {
                "wall_s": summary_wall,
                "text": summary_text,
                "turn_count": slots.get("turn_count"),
                "date_start": slots.get("date_start"),
                "date_end": slots.get("date_end"),
                "slot_keys": sorted(slots),
                "gold": {
                    "early": _has_gold(summary_text, GOLD_EARLY),
                    "middle": _has_gold(summary_text, GOLD_MIDDLE),
                    "late": _has_gold(summary_text, GOLD_LATE),
                    "control": _has_gold(summary_text, GOLD_CONTROL),
                },
            },
            "prompt_status_query": {
                "chars": prompt_chars,
                "estimated_tokens": -(-prompt_chars // 4),
                "history_chars": sum(len(m.content) for m in history),
                "memory_formatted_chars": len(ctx.formatted),
                "retrieved_frames": len(ctx.retrieved_frames),
                "recent_episodes": len(ctx.recent_episodes),
                "past_conversations": len(ctx.past_conversations),
            },
        }

    # 100-turn answer and compaction probe (isolated account).
    session_id, episodes = sessions[100]
    user_100 = users[100]
    slots100 = await store.get_conversation_summary_slots(session_id, user_100.id)
    summary100 = slots100.get("summary", "")
    rolling = await _rolling_summary(ollama, episodes, settings.verbatim_history_turns)
    result["rolling_summary_100"] = rolling
    history100 = Orchestrator._bounded_history(episodes[-settings.verbatim_history_turns :])
    answer_rows = []
    for query in QUERIES:
        ctx = await retriever.retrieve(
            query["question"], user_100.id, session_id=session_id
        )
        summary_auto = [
            rf.frame.name
            for rf in ctx.retrieved_frames
            if rf.frame.type == "conversation_summary"
        ]
        formatted_current = format_memory_context(
            ctx,
            max_memory_chars=Orchestrator._memory_char_budget("functional", "", ""),
        )
        conditions = {
            "current": formatted_current,
            "summary_injection": formatted_current
            + f"\n\n## This conversation so far\n{summary100}",
            "rolling_compaction": formatted_current
            + f"\n\n## This conversation so far\n{rolling['summary']}",
        }
        prompts = {}
        for condition, memory_text in conditions.items():
            system = build_system_prompt(
                memory_context=memory_text,
                task_type="functional",
                current_datetime="2026-12-19T12:00:00",
            )
            messages = [
                ChatMessage(role="system", content=system),
                *history100,
                ChatMessage(role="user", content=query["question"]),
            ]
            prompts[condition] = messages
        prefix_base = prompts["current"][0].content
        prefix_summary = prompts["summary_injection"][0].content
        common = 0
        for a, b in zip(prefix_base, prefix_summary, strict=False):
            if a != b:
                break
            common += 1
        for condition in ("current", "summary_injection", "rolling_compaction"):
            messages = prompts[condition]
            started = time.monotonic()
            resp = await ollama.chat(
                messages,
                model=settings.chat_model,
                temperature=0.7,
                think=False,
                num_predict=256,
            )
            wall = round(time.monotonic() - started, 3)
            content = resp.content or ""
            answer_rows.append(
                {
                    "condition": condition,
                    "query_id": query["id"],
                    "question": query["question"],
                    "answer": content,
                    "gold_hit": _has_gold(content, query["gold"]),
                    "prompt_chars": sum(len(m.content) for m in messages),
                    "prompt_eval_count": resp.prompt_eval_count,
                    "eval_count": resp.eval_count,
                    "wall_s": wall,
                    "summary_auto_retrieved": summary_auto,
                    "common_prefix_chars_current_vs_summary": common,
                }
            )
            print(
                f"answer {query['id']} {condition} hit={answer_rows[-1]['gold_hit']} "
                f"wall={wall}s",
                flush=True,
            )
    result["answer_probe"] = {
        "session": "synthetic-atlas-100",
        "retrieval_note": "same retrieval result per query reused across conditions",
        "rows": answer_rows,
    }
    result["cross_session"] = await _retriever_probe(store, ollama, retriever, 0)
    await ollama.close()
    result["tool_guard"] = _tool_guard_probe()
    Path(out_path).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default="/app/assistant/experiments/long_conversations/result.json",
    )
    args = parser.parse_args()
    result = asyncio.run(run(args.out))
    print("wrote", args.out)
    print("sessions:", {
        size: {
            "prompt_chars": data["prompt_status_query"]["chars"],
            "summary_gold": data["summary"]["gold"],
            "summary_auto": data["summary_auto_retrieved"],
        }
        for size, data in result["sessions"].items()
    })
    print("cross_session:", result["cross_session"])
    print("tool_guard:", result["tool_guard"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
