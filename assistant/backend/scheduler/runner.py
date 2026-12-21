"""Daily-list task runner — background loop inside the backend.

The agent wakes once a day at the configured tick (DAILY_TASKS_TIME) and runs
every enabled "daily" task; "once" tasks run at the next tick and disable
themselves. Housekeeping (heartbeat every 30 min, embedding top-up and memory
consolidation every few hours) is plain timer logic here — not tasks, no LLM
calls beyond embeddings for maintenance.

User tasks execute through the same Orchestrator instance as chat so results
become memory normally. Started via `start_scheduler(provide_brains)`
from the FastAPI lifespan.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import open_checked_db
from assistant.backend.email.notifications import (
    notify_agent_alert,
    notify_task_failure,
)
from assistant.backend.email.outbox import drain_outbox
from assistant.backend.memory.store import MemoryStore
from assistant.backend.pipeline.orchestrator import SCHEDULED_TASK_ALERT_PREFIX, Orchestrator
from assistant.backend.pipeline.transcript import strip_response_footers
from assistant.backend.scheduler.summarizer import Summarizer

logger = logging.getLogger(__name__)

SHUTDOWN = False

# Set by /tasks/run-due (or anything else wanting the loop to look now) to cut a
# poll wait short. Without it the manual endpoint had to run tasks itself, inside
# the request: a full daily list is 11 tasks through the LLM, which outlasts
# Caddy's response_header_timeout of 300s and returned 504 while the work still
# completed. The endpoint now asks the loop to wake and returns immediately, so
# there is one execution path for due tasks instead of two.
#
# A plain flag rather than an asyncio.Event, deliberately: an Event binds to the
# first event loop that awaits it and raises if another loop touches it, which
# both tests and a backend restart would hit. The loop polls this flag every
# `_POLL_SLICE` seconds, so a wake is noticed within that slice -- well under the
# 20s interval, and without binding the module to a loop's lifetime.
_WAKE = False
_LOOP_RUNNING = False

# How often the loop checks the wake flag while waiting out its poll interval.
_POLL_SLICE = 0.1


def wake_scheduler() -> bool:
    """Ask the scheduler loop to run its due check now.

    Returns False when no loop is running, so a caller can tell "handed off" from
    "nothing will happen" rather than silently doing nothing.
    """
    global _WAKE
    if not _LOOP_RUNNING:
        return False
    _WAKE = True
    return True

POLL_SECONDS = 20
HEARTBEAT_INTERVAL_S = 30 * 60
CONSOLIDATION_BACKUPS_TO_KEEP = 5

# Summarization: runs at configured interval (default 24h)
SUMMARIZATION_INTERVAL_S = 0  # will be set from settings in _scheduler_loop


def _is_new_day(last: datetime | None, now: datetime) -> bool:
    """UTC date comparison so summarization runs once per calendar day."""
    if last is None:
        return True
    local_last = last.astimezone()
    local_now = now.astimezone()
    return local_last.date() != local_now.date()


async def _run_summarization(
    store: MemoryStore,
    orchestrator: Orchestrator,
) -> None:
    """Run conversation summarization for all users with eligible sessions."""
    if not settings.summarization_enabled:
        return

    try:
        users = await store.list_users()
        for user in users:
            sessions = await store.get_sessions_for_user(user.id)

            # B-53: prioritise what is missing, then what is stale — do not spend
            # the per-run cap on the newest sessions just because they are newest.
            # `get_sessions_for_user` is last-activity order, so the five newest
            # were re-summarized every six hours while older sessions with no
            # summary at all were never reached (the audit found two such sessions,
            # 22 and 39 episodes).
            candidates: list[tuple[tuple[int, int], dict]] = []
            for sess in sessions:
                summary_slots = await store.get_conversation_summary_slots(
                    sess["id"], user.id
                )
                try:
                    watermark = int(
                        summary_slots.get("summarized_through_episode_id", "")
                    )
                except (TypeError, ValueError):
                    watermark = None
                total_episodes, lag = await store.get_session_episode_counts(
                    sess["id"],
                    user_id=user.id,
                    after_episode_id=watermark if watermark is not None else 0,
                )
                if total_episodes < settings.summarization_min_turns:
                    continue
                if not summary_slots:
                    # Missing summary: the largest gap, first in the queue.
                    candidates.append(((0, 0), sess))
                    continue
                if watermark is None:
                    # A summary without a watermark predates accurate coverage
                    # tracking; it may describe only the recent tail while
                    # claiming the whole session. Treat it as stale so it is
                    # re-summarized over all episodes and gets a watermark.
                    lag = total_episodes
                if lag <= 0:
                    # Already current; do not re-summarize it this run.
                    continue
                # Stale: largest lag first (negative so ascending sort puts it first).
                candidates.append(((1, -lag), sess))

            candidates.sort(key=lambda item: item[0])

            summarized = 0
            for _priority, sess in candidates:
                if summarized >= settings.summarization_max_sessions_per_run:
                    break

                try:
                    result = await Summarizer(
                        store=store,
                        llm_client=orchestrator.llm_client,
                    ).summarize_session(
                        session_id=sess["id"],
                        user_id=user.id,
                    )
                    if result:
                        logger.info(
                            "Summarized session %s (created=%s, turns=%d/%d, chars=%d)",
                            sess["id"],
                            result.created,
                            result.turn_count,
                            result.total_turns or result.turn_count,
                            len(result.summary),
                        )
                except Exception as exc:
                    logger.warning("Summarization failed for session %s: %s", sess["id"], exc)

                summarized += 1

    except Exception as exc:
        logger.warning("Summarization run failed: %s", exc)


def _signal_handler(signum, frame):
    global SHUTDOWN
    logger.info("Shutdown signal received, finishing current task...")
    SHUTDOWN = True


# Footers the orchestrator appends to an answer land *after* the ALERT line. Left
# in place they become the alert's body and are lost from the stored summary, so
# they are removed before the alert is parsed. The patterns live with their other
# reader, the transcript exporter (`pipeline/transcript.py`).
def _extract_agent_alert(
    response: str, task_name: str
) -> tuple[str | None, str | None, str]:
    """Pull an agent-raised alert footer out of a task report.

    The scheduled-task directive tells the model it may end its report with
    ``ALERT: <short title>`` followed by a one-sentence reason. This parser
    treats everything from that line onward as the alert footer: it returns
    the title, the body, and the remaining report text (footer stripped) so
    the alert does not get daisy-chained into the stored task summary.

    Orchestrator footers (sources, memory marker) are stripped first so they do
    not end up inside the alert body or the stored summary.
    """
    response = strip_response_footers(response)
    prefix = SCHEDULED_TASK_ALERT_PREFIX
    for idx, line in enumerate(response.splitlines()):
        stripped = line.strip()
        if stripped.upper().startswith(prefix):
            title = stripped[len(prefix):].strip().strip(":-— ")
            title = title or f"Important update from {task_name}"
            body_lines = [ln.strip() for ln in response.splitlines()[idx + 1:] if ln.strip()]
            message = " ".join(body_lines) or response[:500]
            cleaned = "\n".join(
                ln for ln in response.splitlines()[:idx] if ln.strip()
            ).strip()
            return title[:200], message[:1000], cleaned
    return None, None, response


async def execute_and_record_task(
    store: MemoryStore,
    orchestrator: Orchestrator,
    task_frame_id: int,
    task_name: str,
    task_prompt: str,
    owner_user_id: int,
    email_notify: bool = True,
) -> tuple[bool, str]:
    """Run a scheduled task and record all memory artifacts.

    Shared by scheduler runner and manual API endpoint.
    Calls run_scheduled_task (full cognitive loop), then:
    - Records last_run / next_run in slots.
    - Creates a daily_run_YYYY_MM_DD event frame.
    - Creates associations: task --ran_in--> daily_run, task --produced_output--> episode.
    - Generates embedding for daily run frame.
    - Creates alert for user about task result.
    """
    now_str = datetime.now(UTC).isoformat()
    date_str = datetime.now(UTC).strftime("%Y_%m_%d")
    session_id = f"scheduled-{task_name}-{date_str}"

    # Per-task model choice. A task may run on the MAX tier; the slot is the
    # authoritative store, like every other task field.
    use_max_slot = await store.get_slot(task_frame_id, "use_max")
    use_max = bool(use_max_slot and use_max_slot.value == "true")

    try:
        result = await orchestrator.run_scheduled_task(
            prompt=task_prompt,
            user_id=owner_user_id,
            task_name=task_name,
            use_max=use_max,
        )

        agent_alert_title, agent_alert_message, clean_text = _extract_agent_alert(
            result or "", task_name
        )
        full = (clean_text or result or "")[:2000] if result else ""

        await store.update_scheduled_task_run(
            frame_id=task_frame_id,
            last_run=now_str,
            last_result_summary=full,
        )

        episode = await store.get_last_assistant_episode(owner_user_id, session_id)

        daily_run_frame_id = await store.get_or_create_daily_run_frame(
            date_str, owner_user_id=owner_user_id
        )

        await store.associate_frames(
            task_frame_id, daily_run_frame_id, "ran_in", confidence=0.9
        )

        if episode:
            await store.upsert_scheduled_task_slot(
                task_frame_id, "last_output_episode_id", str(episode.id)
            )
        await store.associate_frames(
            daily_run_frame_id, task_frame_id, "includes_task", confidence=0.9
        )

        await store.update_daily_run_frame(daily_run_frame_id, [task_name], "completed")

        # Generate embedding for daily run frame so it's retrievable immediately
        try:
            await store.embed_frames(
                [daily_run_frame_id],
                orchestrator.embed_fn(),
                embedding_model=settings.embedding_model,
            )
        except Exception as e:
            logger.warning("Failed to embed daily run frame: %s", e)

        # Agent-judgment alert: the model flagged something worth the user's
        # attention during this run (parsed from an ALERT: footer).
        if agent_alert_title:
            try:
                await store.create_alert(
                    user_id=owner_user_id,
                    type="task_alert",
                    title=agent_alert_title,
                    message=agent_alert_message,
                    source_frame_id=daily_run_frame_id,
                    severity="important",
                )
                logger.info(
                    "Task '%s' raised an agent alert: %s",
                    task_name, agent_alert_title,
                )
                if email_notify:
                    await notify_agent_alert(
                        store,
                        owner_user_id,
                        agent_alert_title,
                        task_name,
                    )
            except Exception as e:
                logger.warning("Failed to create agent alert: %s", e)

        # Task *completion* is not an alert.
        #
        # The presence rule (see assistant/AGENTS.md): an alert is warranted when
        # the agent learned something and the user was not there to hear it.
        # "Task completed: job_postings_monitor" is not something the agent
        # learned — it is mechanism, and the task's output is already an episode
        # the user can ask about. Measured on the live brain: 54 of 111 alert rows were
        # this, and they buried the 8 that were real.
        #
        # The run is still recorded as memory (daily-run frame, last_run, output
        # episode), and the scheduler heartbeat shows the loop is alive.
        logger.info("Task '%s' completed successfully", task_name)
        return True, full

    except Exception as exc:
        logger.exception("Task '%s' failed: %s", task_name, exc)
        await store.update_scheduled_task_run(
            frame_id=task_frame_id,
            last_run=now_str,
            last_result_summary=f"failed: {exc}",
        )

        # A *failure* stays an alert, and this is not an exception to the presence
        # rule — it is the rule applied properly. The user asked for a recurring
        # task and it is now silently broken; that is something they were not there
        # to see, it needs their attention, and nobody else will tell them. Contrast
        # the completion case above, which told them nothing they could act on.
        #
        # `task_failure` rather than `task_result`, so the two are distinguishable
        # in the brain and a future reader can see the distinction was deliberate.
        if email_notify:
            await notify_task_failure(
                store, owner_user_id, task_name, str(exc)
            )
        try:
            await store.create_alert(
                user_id=owner_user_id,
                type="task_failure",
                title=f"Task failed: {task_name}",
                message=(
                    f"Your scheduled task '{task_name}' failed to run: {exc}\n\n"
                    "It will try again on its next scheduled run."
                ),
                source_frame_id=task_frame_id,
                severity="warning",
            )
        except Exception as e:
            logger.warning("Failed to create task failure alert: %s", e)

        return False, f"failed: {exc}"


async def _execute_task(
    store: MemoryStore,
    orchestrator: Orchestrator,
    task_frame_id: int,
    task_name: str,
    task_prompt: str,
    owner_user_id: int,
) -> tuple[bool, str]:
    """Run a single scheduled task through the orchestrator (scheduler entry point)."""
    return await execute_and_record_task(
        store, orchestrator, task_frame_id, task_name, task_prompt, owner_user_id
    )


async def _run_heartbeat(store: MemoryStore) -> None:
    """Update heartbeat slot so health checks and users know scheduler is alive."""
    try:
        await store.upsert_scheduler_heartbeat(
            timestamp=datetime.now(UTC).isoformat()
        )
        logger.debug("Heartbeat updated")
    except Exception as exc:
        logger.warning("Heartbeat update failed: %s", exc)


async def _backup_db(db_path: str, label: str, key: str | None = None) -> Path:
    """Snapshot the brain before a mutation pass; keep a bounded ring.

    The DB runs in WAL mode, so a raw file copy can be stale or torn.
    Checkpoint the WAL (TRUNCATE) first so the main DB file is complete
    and self-consistent at copy time.
    """
    import uuid

    src = Path(db_path)
    async with open_checked_db(db_path, key=key) as db:
        cursor = await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        row = await cursor.fetchone()
        # row = (busy, wal_pages, checkpointed_pages). busy != 0 means readers
        # (e.g. an in-flight chat turn) pinned the WAL — the copy below would
        # silently miss recent commits, so refuse rather than fake a snapshot.
        if row and row[0] != 0:
            raise RuntimeError(
                f"wal_checkpoint(TRUNCATE) busy ({row[0]}) — retry next cycle"
            )
    backup_dir = src.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    dst = backup_dir / f"{src.stem}-pre-{label}-{stamp}-{uuid.uuid4().hex[:6]}{src.suffix}"
    # Prune before writing so the backup we're about to create can never be
    # the one deleted (also sidesteps mtime-tie ordering on fast writes).
    ring = sorted(
        backup_dir.glob(f"{src.stem}-pre-{label}-*{src.suffix}"),
        key=lambda p: p.stat().st_mtime,
    )
    for old in ring[: max(0, len(ring) - CONSOLIDATION_BACKUPS_TO_KEEP + 1)]:
        old.unlink(missing_ok=True)

    shutil.copy2(src, dst)
    return dst


async def _run_embedding_topup(store: MemoryStore, orchestrator: Orchestrator) -> None:
    """Re-index turns and frames that are missing or stale.

    Non-destructive and idempotent, so it runs on a short interval with no
    backup: an unindexed frame is invisible to semantic recall, and quiet
    embeddings are cheap to refresh. Kept separate from the merge pass so its
    frequency does not drag a full DB snapshot along with it.
    """
    try:
        done = await store.embed_missing_episodes(
            orchestrator.embed_fn(),
            embedding_model=settings.embedding_model,
            cap=100,
        )
        if done:
            logger.info("Episode embedding top-up: %d turns indexed", done)
    except Exception as exc:
        logger.warning("Episode embedding top-up failed: %s", exc)

    try:
        done = await store.embed_stale_frames(
            orchestrator.embed_fn(),
            embedding_model=settings.embedding_model,
            cap=100,
        )
        if done:
            logger.info("Stale frame embedding top-up: %d frames re-indexed", done)
    except Exception as exc:
        logger.warning("Stale frame embedding top-up failed: %s", exc)


async def _run_file_index(store: MemoryStore, user_id: int | None) -> dict | None:
    """Reconcile new/changed sandbox files into file frames (one bounded pass).

    Runs inside the per-account scheduler activation, so the active sandbox root
    and brain are already bound. A pass that exhausts its file/byte budget leaves
    the timer unset so the next loop cycle resumes from the stored cursor.
    """
    from assistant.backend.pipeline.file_index import index_sandbox_files

    try:
        report = await index_sandbox_files(store, user_id=user_id)
    except Exception as exc:
        logger.warning("File index pass failed: %s", exc)
        return None
    if (
        report.get("indexed_count")
        or report.get("skipped_count")
        or report.get("stale_count")
        or report.get("budget_exhausted")
    ):
        logger.info(
            "File index pass: %d indexed, %d skipped, %d stale%s",
            report.get("indexed_count", 0),
            report.get("skipped_count", 0),
            report.get("stale_count", 0),
            " (pass budget reached; resuming next cycle)"
            if report.get("budget_exhausted")
            else "",
        )
    return report


async def _run_consolidation(
    store: MemoryStore,
    orchestrator: Orchestrator,
    *,
    has_fresh_backup: bool = False,
) -> None:
    """Merge near-duplicate frames as soon as they appear.

    Merging is safe and idempotent enough to run whenever there is work: losers
    are tombstoned, but their slots are unioned onto the survivor first, and the
    pass is bounded by `consolidation_max_merges_per_run`. So this is ad hoc — it
    plans, and if there are merges it applies them.

    The backup is NOT tied to merge frequency. It runs on its own 12h clock
    (`_run_backup_snapshot`); `has_fresh_backup` tells this pass whether that
    clock has fired since the last merge, so a burst of merges cannot produce a
    burst of snapshots.
    """
    from assistant.backend.memory.consolidate import run_consolidation

    try:
        max_merges = settings.consolidation_max_merges_per_run
        # Pass the cap at PLAN time. Planning everything and then skipping when
        # the plan exceeds the cap deadlocked the pass: 74 merges > cap 10, five
        # consecutive runs applied nothing, and the backlog grew (273 -> 277
        # clusters). `capped` means "bounded subset", not "failed".
        plan = await run_consolidation(
            store.db_path,
            dry_run=True,
            embed_fn=orchestrator.embed_fn(),
            max_merges=max_merges,
            db_key=store.key,
        )

        if not plan.planned_merges:
            logger.debug("Consolidation: no merges to apply")
            return

        if plan.capped:
            logger.info(
                "Consolidation: applying the first %d merges this run (cap %d)",
                len(plan.planned_merges),
                max_merges,
            )

        # Snapshot before mutating, but only once per backup interval: if a fresh
        # snapshot already exists, this merge is already protected and the guard
        # would just be re-copying the DB on every merge cycle.
        if not has_fresh_backup:
            try:
                backup = await _backup_db(
                    store.db_path, "consolidation", store.key
                )
                logger.info("Consolidation backup written: %s", backup.name)
            except Exception as exc:
                logger.warning("Consolidation aborted (backup failed): %s", exc)
                return

        report = await run_consolidation(
            store.db_path,
            dry_run=False,
            embed_fn=orchestrator.embed_fn(),
            max_merges=max_merges,
            db_key=store.key,
        )
        logger.info("Memory consolidation completed: %s", report.summary())
    except Exception as exc:
        logger.warning("Memory consolidation failed: %s", exc)


async def _run_backup_snapshot(store: MemoryStore) -> bool:
    """Take a periodic snapshot of the brain, independent of any mutation pass.

    On its own clock so backup frequency is predictable and does not scale with
    how often merges happen. Returns True if a snapshot was written, so the
    scheduler can tell the next merge pass that it is already protected.
    """
    try:
        backup = await _backup_db(store.db_path, "scheduled", store.key)
        logger.info("Scheduled backup written: %s", backup.name)
        return True
    except Exception as exc:
        logger.warning("Scheduled backup failed: %s", exc)
        return False


def _timer_due(
    state: dict[str, datetime | None], key: str, now: datetime, interval_s: float
) -> bool:
    """Whether a housekeeping timer is due for one brain (first tick always is)."""
    if not interval_s:
        return False
    last = state[key]
    return last is None or (now - last).total_seconds() >= interval_s


async def _file_index_tick(
    state: dict[str, datetime | None],
    store: MemoryStore,
    user_id: int | None,
    now: datetime,
    interval_s: float,
) -> None:
    """Run one bounded file-index pass when due; keep resuming a backlog."""
    if not _timer_due(state, "file_index", now, interval_s):
        return
    report = await _run_file_index(store, user_id)
    if report is not None and report.get("budget_exhausted"):
        state["file_index"] = None  # due again next poll to drain the backlog
    else:
        state["file_index"] = datetime.now(UTC)

@dataclass
class ScheduledBrain:
    """One account's brain, as the scheduler needs it.

    `activate` binds the brain to the current task's tools and file sandbox.
    The legacy (auth-off) provider passes a no-op, because its single store is
    already the module-level default.
    """

    label: str
    store: MemoryStore
    orchestrator: Orchestrator
    activate: Callable[[], None] = field(default=lambda: None)
    user_id: int | None = None


async def _scheduler_loop(
    provide_brains: Callable[[], Awaitable[list[ScheduledBrain]]],
) -> None:
    """Main scheduler loop: poll every account's due tasks + housekeeping timers.

    The provider is called each cycle, not once at start-up: an account created
    after the loop started gets its tasks on the next tick. Each brain is run in
    turn, and activation scopes its tools/files so one member's task cannot write
    into another's brain.
    """
    global _LOOP_RUNNING
    _LOOP_RUNNING = True
    logger.info("Scheduler loop started (daily tick at %s %s)",
                settings.daily_tasks_time, settings.daily_tasks_tz or "local")

    embedding_topup_interval_s = max(0, settings.embedding_topup_interval_hours) * 3600
    consolidation_interval_s = max(0, settings.consolidation_interval_hours) * 3600
    summarization_interval_s = settings.summarization_interval_hours * 3600
    backup_interval_s = max(0, settings.backup_interval_hours) * 3600
    file_index_interval_s = max(0, settings.file_index_interval_hours) * 3600

    # Per-brain timer state, keyed by the provider's label (the account name).
    timers: dict[str, dict[str, datetime | None]] = {}

    while not SHUTDOWN:
        try:
            now = datetime.now(UTC)
            brains = await provide_brains()

            for brain in brains:
                if SHUTDOWN:
                    break
                brain.activate()
                state = timers.setdefault(
                    brain.label,
                    {
                        "heartbeat": None,
                        "backup": None,
                        "embedding": None,
                        "consolidation": None,
                        "summarization": None,
                        "file_index": None,
                    },
                )
                store, orchestrator = brain.store, brain.orchestrator

                if _timer_due(state, "heartbeat", now, HEARTBEAT_INTERVAL_S):
                    await _run_heartbeat(store)
                    state["heartbeat"] = now
                # Snapshot the brain on its own predictable clock. Merges below do
                # not take their own backups; this is what protects them, and tying
                # it to a timer keeps snapshot count independent of merge frequency.
                fresh_backup = False
                if _timer_due(state, "backup", now, backup_interval_s):
                    fresh_backup = await _run_backup_snapshot(store)
                    state["backup"] = datetime.now(UTC)
                if _timer_due(state, "embedding", now, embedding_topup_interval_s):
                    await _run_embedding_topup(store, orchestrator)
                    state["embedding"] = datetime.now(UTC)
                if _timer_due(state, "consolidation", now, consolidation_interval_s):
                    # Ad hoc: merges apply as soon as they are found. Only a merge
                    # cycle that coincides with a fresh snapshot is "protected"; one
                    # that does not gets its own backup first (see _run_consolidation).
                    await _run_consolidation(
                        store, orchestrator, has_fresh_backup=fresh_backup
                    )
                    state["consolidation"] = datetime.now(UTC)
                if (
                    settings.summarization_enabled
                    and _timer_due(
                        state, "summarization", now, summarization_interval_s
                    )
                ):
                    await _run_summarization(store, orchestrator)
                    state["summarization"] = datetime.now(UTC)
                await _file_index_tick(
                    state, store, brain.user_id, now, file_index_interval_s
                )

                due = await store.get_due_scheduled_tasks()
                if due:
                    logger.info(
                        "Daily list firing for %s: %d task(s)", brain.label, len(due)
                    )
                    for task in due:
                        if SHUTDOWN:
                            break
                        owner_user_id = task["owner_user_id"]
                        if owner_user_id is None:
                            # The run's episodes and frames belong to someone, so a task
                            # with no owner cannot be attributed at all. Say so and skip
                            # it rather than firing it as a stand-in account — this read
                            # `or 1`, which ran one household member's task as another's.
                            logger.warning(
                                "scheduled task %r has no owner_user_id; skipping",
                                task["name"],
                            )
                            continue
                        # Catch-up guard: skip anything wildly overdue that was
                        # already handled (e.g. clock jump), fire the rest.
                        await _execute_task(
                            store=store,
                            orchestrator=orchestrator,
                            task_frame_id=task["id"],
                            task_name=task["name"],
                            task_prompt=task["prompt"],
                            owner_user_id=owner_user_id,
                        )

            await _wait_for_poll()

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Scheduler loop error: %s", exc)
            await asyncio.sleep(30)
    _LOOP_RUNNING = False


async def _wait_for_poll(seconds: float = POLL_SECONDS) -> None:
    """Wait out the poll interval, returning early when a wake was requested.

    Waits on a flag in short slices rather than an asyncio.Event: an Event binds
    to one event loop, and the scheduler module outlives any single loop (tests
    build several; a restart builds another). Slicing costs a wake of at most
    `_POLL_SLICE` seconds, which is imperceptible beside the work a task does.
    """
    global _WAKE
    waited = 0.0
    while waited < seconds:
        if _WAKE:
            _WAKE = False
            return
        await asyncio.sleep(_POLL_SLICE)
        waited += _POLL_SLICE
    _WAKE = False


OUTBOX_POLL_SECONDS = 30


async def _outbox_worker(
    provide_brains: Callable[[], Awaitable[list[ScheduledBrain]]],
) -> None:
    """Drain each account's outbox on its own clock.

    Separate from the task loop on purpose: a slow or blackholed SMTP host must
    not delay every account's due tasks. It uses a plain sleep rather than the
    shared wake flag, which belongs to the task loop.
    """
    while not SHUTDOWN:
        try:
            for brain in await provide_brains():
                if SHUTDOWN:
                    break
                brain.activate()
                await drain_outbox(brain.store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Outbox worker error: %s", exc)
        sleeps = int(OUTBOX_POLL_SECONDS / _POLL_SLICE)
        for _ in range(sleeps):
            if SHUTDOWN:
                return
            await asyncio.sleep(_POLL_SLICE)


async def start_scheduler(
    provide_brains: Callable[[], Awaitable[list[ScheduledBrain]]],
) -> None:
    """Start the scheduler loop. Called from FastAPI lifespan as a background task.

    `provide_brains` returns one entry per account (or one for the shared
    brain when auth is off). Signal handlers are set in the lifespan (main
    thread), not here.
    """
    tasks = [
        asyncio.create_task(_scheduler_loop(provide_brains)),
        asyncio.create_task(_outbox_worker(provide_brains)),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Scheduler loop stopped")
