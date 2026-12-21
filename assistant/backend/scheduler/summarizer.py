"""Background conversation summarization.

Periodically compresses conversation episodes into structured frame summaries
using the utility model. Runs as a scheduled task off the hot path.
"""

import asyncio
import json
import logging
from dataclasses import dataclass

from assistant.backend.config import settings
from assistant.backend.memory.store import MemoryStore
from assistant.backend.pipeline.llm_client import ChatMessage, OllamaClient

logger = logging.getLogger(__name__)


@dataclass
class SummaryResult:
    """Result of a summarization operation."""
    session_id: str
    summary: str
    key_entities: list[str]
    open_questions: list[str]
    turn_count: int
    date_range: tuple[str, str]
    created: bool  # True if new, False if updated
    total_turns: int = 0
    summarized_through_episode_id: int | None = None


class Summarizer:
    """Summarizes conversation sessions into structured frames."""

    def __init__(
        self,
        store: MemoryStore,
        llm_client: OllamaClient,
    ):
        self.store = store
        self.llm_client = llm_client

    async def summarize_session(
        self,
        session_id: str,
        user_id: int,
    ) -> SummaryResult | None:
        """Summarize a single session's episodes into a structured frame.

        Returns None if session has insufficient turns or doesn't exist.
        """
        # Fetch episodes for this session (all of them: a summary needs the
        # whole session, and the call is owner-scoped in SQL).
        episodes = await self.store.get_episodes_for_session(
            session_id, user_id=user_id
        )

        if len(episodes) < settings.summarization_min_turns:
            logger.debug(
                "Session %s has %d turns, below minimum %d; skipping",
                session_id, len(episodes), settings.summarization_min_turns
            )
            return None

        slots = await self.store.get_conversation_summary_slots(session_id, user_id)
        prior_summary = slots.get("summary") or None
        prior_entities = self._split_list_slot(slots.get("key_entities"))
        prior_questions = self._split_list_slot(slots.get("open_questions"))
        watermark = self._parse_episode_id(slots.get("summarized_through_episode_id"))

        # Summarize every episode not covered by the stored watermark. A long
        # session can be larger than one summarization budget, so older ranges
        # are folded in oldest-first in bounded chunks. The old code read only
        # the recent tail but still claimed the whole session was covered, so
        # the scheduler never revisited the skipped opening/middle.
        pending = [
            ep for ep in episodes
            if watermark is None or ep.id is None or ep.id > watermark
        ]

        if not pending:
            # Nothing new. A manual /summarize may still ask for a refresh; keep
            # the existing coverage watermark and fold the recent tail + prior.
            if not prior_summary:
                return None
            return await self._refresh_current_summary(
                session_id=session_id,
                user_id=user_id,
                episodes=episodes,
                prior_summary=prior_summary,
                prior_entities=prior_entities,
                prior_questions=prior_questions,
                watermark=watermark,
            )

        return await self._summarize_pending(
            session_id=session_id,
            user_id=user_id,
            episodes=episodes,
            pending=pending,
            prior_summary=prior_summary,
            prior_entities=prior_entities,
            prior_questions=prior_questions,
            watermark=watermark,
        )

    async def _refresh_current_summary(
        self,
        session_id: str,
        user_id: int,
        episodes: list,
        prior_summary: str,
        prior_entities: list[str],
        prior_questions: list[str],
        watermark: int | None,
    ) -> SummaryResult | None:
        """Regenerate a current summary from the recent tail + prior summary."""
        summary_data = await self._generate_summary(
            session_id=session_id,
            turn_count=len(episodes),
            first_ts=episodes[0].timestamp,
            last_ts=episodes[-1].timestamp,
            episodes_text=self._recent_episodes_text(episodes),
            prior_summary=prior_summary,
            prior_entities=prior_entities,
            prior_open_questions=prior_questions,
        )
        if not summary_data:
            logger.warning("Failed to generate summary for session %s", session_id)
            return None
        summary_data["summary"] = self._cap_summary(summary_data["summary"])
        return await self._store_result(
            session_id=session_id,
            user_id=user_id,
            summary_data=summary_data,
            covered=episodes,
            total_turns=len(episodes),
            watermark=watermark if watermark is not None else episodes[-1].id,
        )

    async def _summarize_pending(
        self,
        session_id: str,
        user_id: int,
        episodes: list,
        pending: list,
        prior_summary: str | None,
        prior_entities: list[str],
        prior_questions: list[str],
        watermark: int | None,
    ) -> SummaryResult | None:
        """Fold every unsummarized chunk into one running summary.

        Each chunk is summarized independently, then the chunk summaries are
        joined (with any prior summary for already-covered turns). Asking the
        utility model to rewrite a growing running summary across many chunks
        dropped earlier facts in the H11 probe; independent chunk summaries keep
        the opening and middle facts instead of relying on a small model to
        carry them through every fold.
        """
        chunks = self._chunk_episodes(pending)
        chunk_summaries: list[str] = []
        running_entities = prior_entities
        running_questions = prior_questions
        last_processed = None
        chunks_done = 0

        for chunk in chunks:
            summary_data = await self._generate_summary(
                session_id=session_id,
                turn_count=len(episodes),
                first_ts=episodes[0].timestamp,
                last_ts=chunk[-1].timestamp,
                episodes_text=self._episodes_text(chunk),
            )
            if not summary_data:
                if chunks_done == 0:
                    logger.warning(
                        "Failed to generate summary for session %s", session_id
                    )
                    return None
                logger.warning(
                    "Summarization for session %s stopped after %d/%d chunk(s); "
                    "will resume from the stored watermark",
                    session_id, chunks_done, len(chunks),
                )
                break
            chunk_summary = self._cap_summary(summary_data["summary"])
            if chunk_summary.strip():
                chunk_summaries.append(chunk_summary.strip())
            running_entities = self._merge_unique(
                running_entities, summary_data.get("key_entities") or []
            )
            running_questions = self._merge_unique(
                running_questions, summary_data.get("open_questions") or []
            )
            last_processed = chunk[-1]
            chunks_done += 1

        if last_processed is None:
            return None

        new_watermark = (
            last_processed.id if last_processed.id is not None else watermark
        )
        covered = self._covered_episodes(episodes, new_watermark)
        summary = await self._combine_summaries(
            session_id=session_id,
            prior_summary=prior_summary if watermark is not None else None,
            chunk_summaries=chunk_summaries,
            turn_count=len(episodes),
            first_ts=covered[0].timestamp,
            last_ts=covered[-1].timestamp,
        )
        summary_data = {
            "summary": summary,
            "key_entities": running_entities,
            "open_questions": running_questions,
        }
        return await self._store_result(
            session_id=session_id,
            user_id=user_id,
            summary_data=summary_data,
            covered=covered,
            total_turns=len(episodes),
            watermark=new_watermark,
        )

    async def _combine_summaries(
        self,
        session_id: str,
        prior_summary: str | None,
        chunk_summaries: list[str],
        turn_count: int,
        first_ts: str,
        last_ts: str,
    ) -> str:
        """Join covered summaries, condensing only if the cap is exceeded."""
        parts: list[str] = []
        if prior_summary and prior_summary.strip():
            parts.append(prior_summary.strip())
        parts.extend(summary for summary in chunk_summaries if summary.strip())
        combined = "\n\n".join(parts)
        if len(combined) <= settings.summarization_max_chars:
            return combined
        # Only when the joined text exceeds the configured cap do we ask the
        # model to condense it; below the cap nothing is lost to a rewrite.
        data = await self._generate_summary(
            session_id=session_id,
            turn_count=turn_count,
            first_ts=first_ts,
            last_ts=last_ts,
            episodes_text="(No new turns; consolidate the previous summary.)",
            prior_summary=combined,
        )
        if data and isinstance(data.get("summary"), str) and data["summary"].strip():
            return self._cap_summary(data["summary"])
        return self._cap_summary(combined)

    @staticmethod
    def _merge_unique(existing: list[str], new_items: list[str]) -> list[str]:
        merged = [str(item).strip() for item in existing if str(item).strip()]
        seen = {item.lower() for item in merged}
        for item in new_items:
            text = str(item).strip()
            if text and text.lower() not in seen:
                merged.append(text)
                seen.add(text.lower())
        return merged

    @staticmethod
    def _covered_episodes(episodes: list, watermark: int | None) -> list:
        if watermark is None:
            return episodes
        covered = [
            ep for ep in episodes
            if ep.id is not None and ep.id <= watermark
        ]
        return covered or episodes

    async def _store_result(
        self,
        session_id: str,
        user_id: int,
        summary_data: dict,
        covered: list,
        total_turns: int,
        watermark: int | None,
    ) -> SummaryResult:
        """Persist the generated summary with accurate coverage metadata."""
        date_range = (covered[0].timestamp, covered[-1].timestamp)
        created = await self._upsert_summary_frame(
            session_id=session_id,
            user_id=user_id,
            summary=summary_data["summary"],
            key_entities=summary_data["key_entities"],
            open_questions=summary_data["open_questions"],
            turn_count=len(covered),
            date_range=date_range,
            summarized_through_episode_id=watermark,
            total_turns=total_turns,
        )
        return SummaryResult(
            session_id=session_id,
            summary=summary_data["summary"],
            key_entities=summary_data["key_entities"],
            open_questions=summary_data["open_questions"],
            turn_count=len(covered),
            date_range=date_range,
            created=created,
            total_turns=total_turns,
            summarized_through_episode_id=watermark,
        )

    @staticmethod
    def _episode_line(ep) -> str:
        prefix = "User" if ep.role == "user" else "Assistant"
        return f"{prefix}: {ep.content[:500]}"  # cap per-turn

    @classmethod
    def _episodes_text(cls, episodes: list) -> str:
        return "\n".join(cls._episode_line(ep) for ep in episodes)

    def _chunk_episodes(self, episodes: list) -> list[list]:
        """Group oldest-first episodes into chunks that fit the input budget."""
        budget = max(1, int(settings.summarization_max_chars))
        chunks: list[list] = []
        current: list = []
        used = 0
        for ep in episodes:
            line_len = len(self._episode_line(ep)) + 1
            if current and used + line_len > budget:
                chunks.append(current)
                current = []
                used = 0
            current.append(ep)
            used += line_len
        if current:
            chunks.append(current)
        return chunks

    def _recent_episodes_text(self, episodes: list) -> str:
        """The most recent turns that fit the budget, oldest-first.

        A long session's *recent* turns are where the conversation is; the prior
        summary (folded in by the caller) carries the earlier context forward.
        The previous head-truncation summarized the opening and never advanced.
        """
        budget = settings.summarization_max_chars
        chosen: list[str] = []
        used = 0
        for ep in reversed(episodes):
            line = self._episode_line(ep)
            if chosen and used + len(line) > budget:
                break
            chosen.append(line)
            used += len(line) + 1
        chosen.reverse()
        return "\n".join(chosen)

    @staticmethod
    def _parse_episode_id(value: str | None) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _split_list_slot(value: str | None) -> list[str]:
        if not value:
            return []
        return [part.strip() for part in value.split(",") if part.strip()]

    @staticmethod
    def _cap_summary(text: str) -> str:
        """Keep generated prose within the configured summary cap."""
        cap = max(1, int(settings.summarization_max_chars))
        if len(text) <= cap:
            return text
        return text[: cap - 1].rstrip() + "…"

    async def _existing_summary(self, session_id: str, user_id: int) -> str | None:
        """The session's current summary prose, or None if there is none."""
        slots = await self.store.get_conversation_summary_slots(session_id, user_id)
        return slots.get("summary") or None

    async def _generate_summary(
        self,
        session_id: str,
        turn_count: int,
        first_ts: str,
        last_ts: str,
        episodes_text: str,
        prior_summary: str | None = None,
        prior_entities: list[str] | None = None,
        prior_open_questions: list[str] | None = None,
    ) -> dict | None:
        """Call utility model to generate structured summary."""
        prior_lines: list[str] = []
        if prior_summary:
            prior_lines.append(
                "\nPrevious summary of the earlier part of this conversation "
                "(carry it forward, preserving all concrete facts, and update "
                "it with what is new):\n"
                f"{prior_summary}\n"
            )
        if prior_entities:
            prior_lines.append(
                "Previously noted key entities: " + ", ".join(prior_entities) + "\n"
            )
        if prior_open_questions:
            prior_lines.append(
                "Previously noted open questions: "
                + "; ".join(prior_open_questions)
                + "\n"
            )
        prior_block = "".join(prior_lines)
        prompt = f"""Summarize the following conversation session into a structured summary.

Session ID: {session_id}
Turns: {turn_count}
Date Range: {first_ts} to {last_ts}
{prior_block}
Conversation excerpt:
{episodes_text}

Produce a JSON object with these fields:
- "summary": 3-5 sentence narrative capturing key topics, decisions, and outcomes so far.
  Preserve every concrete name, number, date and decision from the excerpt.
- "key_entities": list of important people, projects, concepts mentioned
- "open_questions": list of unresolved topics or follow-ups needed"""

        try:
            timeout = settings.summarization_timeout_seconds
            request = self.llm_client.chat(
                [
                    ChatMessage(role="system", content=(
                        "You are a precise summarizer. Output ONLY valid JSON. "
                        "No markdown, no extra text. Be concise and factual."
                    )),
                    ChatMessage(role="user", content=prompt),
                ],
                model=self.llm_client.utility_model,
                think=False,
            )
            resp = await asyncio.wait_for(request, timeout=timeout) if timeout else await request
        except TimeoutError:
            logger.warning(
                "Utility model summarization timed out for session %s after %ss",
                session_id, settings.summarization_timeout_seconds,
            )
            return None
        except Exception as e:
            logger.warning("Utility model summarization failed for session %s: %s", session_id, e)
            return None

        if not resp.content:
            logger.warning("Empty summary response for session %s", session_id)
            return None

        try:
            data = json.loads(resp.content)
            # Validate required fields
            required = {"summary", "key_entities", "open_questions"}
            if not isinstance(data, dict) or not all(k in data for k in required):
                logger.warning("Summary missing required fields: %s", data)
                return None
            return data
        except json.JSONDecodeError as e:
            logger.warning("Failed to parse summary JSON for session %s: %s", session_id, e)
            return None

    async def _upsert_summary_frame(
        self,
        session_id: str,
        user_id: int,
        summary: str,
        key_entities: list[str],
        open_questions: list[str],
        turn_count: int,
        date_range: tuple[str, str],
        summarized_through_episode_id: int | None = None,
        total_turns: int | None = None,
    ) -> bool:
        """Upsert the summary frame. Returns True if created, False if updated.

        Every slot on a summary frame is **derived**, not asserted. The frame is a
        view of the session's episodes: its prose, entities, and questions are
        regenerated from the conversation on each run, so comparing this run's
        output to the last run's output is the summarizer disagreeing with itself,
        not a conflict between sources.

        The first attempt at this split the slots into "bookkeeping" (counters and
        timestamps) and "content" (prose, entities, questions), and put content
        through `upsert_slot` on the reasoning that prose is a belief. That was the
        wrong line: a belief is *asserted by a source*, and a summary is *computed
        from* episodes. Live behaviour settled it -- the first summarization pass
        after the scheduler was re-enabled produced exactly one conflict per
        content slot per session (`summary`, `key_entities`, `open_questions`),
        which is the signature of regeneration, not disagreement.

        So every slot here is written directly. Values still update and `updated_at`
        still records when, but a regenerated summary stops claiming to be a
        disputed fact. The conflicts ledger is left for genuine disagreements.
        """
        frame_name = f"conversation_summary_{session_id}"

        # Check if frame exists
        existing = await self.store.get_frame_by_name(frame_name)

        derived_slots = {
            "summary": summary,
        }
        if key_entities:
            derived_slots["key_entities"] = ", ".join(key_entities)
        if open_questions:
            derived_slots["open_questions"] = ", ".join(open_questions)

        derived_slots.update(
            {
                "session_id": session_id,
                "turn_count": str(turn_count),
                "total_turns": str(
                    total_turns if total_turns is not None else turn_count
                ),
                "date_start": date_range[0],
                "date_end": date_range[1],
            }
        )
        if summarized_through_episode_id is not None:
            derived_slots["summarized_through_episode_id"] = str(
                summarized_through_episode_id
            )

        if existing:
            # Update existing frame
            frame_id = existing.id
            for key, value in derived_slots.items():
                await self.store.set_derived_slot(
                    frame_id=frame_id,
                    key=key,
                    value=value,
                    source_type="summarization",
                )
            # Update embedding
            await self.store.embed_frames(
                [existing.id], self.llm_client.embed_one, settings.embedding_model
            )
            logger.info("Updated summary frame for session %s", session_id)
            return False
        else:
            # Create new frame
            frame = await self.store.create_frame(
                name=frame_name,
                type="conversation_summary",
                confidence=0.8,
                owner_user_id=user_id,
                source_type="summarization",
                source_reliability=0.8,
            )
            for key, value in derived_slots.items():
                await self.store.set_derived_slot(
                    frame_id=frame.id,
                    key=key,
                    value=value,
                    source_type="summarization",
                )
            # Generate embedding for new summary frame
            await self.store.embed_frames(
                [frame.id], self.llm_client.embed_one, settings.embedding_model
            )
            logger.info("Created summary frame for session %s", session_id)
            return True
