"""P4 · T3 — per-account brains, opened with the account's own data key.

T0 chose one encrypted DB per user. This module is the one place that knows
where a member's brain lives, how to open it, and what belongs to it: the store,
working memory, retriever, orchestrator and file sandbox. A request resolves the
signed-in account and asks for that account's brain; the scheduler asks for each
account's brain with the host escrow key (see `identity.py`).

The data key is never persisted in plaintext. The browser session unwraps it at
login (the in-memory `_session_keys` cache in `main.py`), and the host scheduler
key unwraps it for unattended runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from assistant.backend.config import settings
from assistant.backend.db.schema import init_db
from assistant.backend.memory.retrieval import Retriever
from assistant.backend.memory.store import MemoryStore
from assistant.backend.memory.working_memory import WorkingMemory
from assistant.backend.pipeline.filesystem import SANDBOX_ROOT
from assistant.backend.pipeline.llm_client import OllamaClient
from assistant.backend.pipeline.orchestrator import Orchestrator, OrchestratorDeps
from assistant.backend.pipeline.search import WebSearchTool

logger = logging.getLogger(__name__)


def brain_path(account_id: int) -> Path:
    """Where a member's brain lives.

    Next to the legacy shared DB, matching `scripts/migrate_brain.py`, so the
    migrated file (`user-<id>.db`) is found without a second mapping to keep in
    sync.
    """
    return Path(settings.database_path).parent / f"user-{account_id}.db"


def sandbox_root_for(account_id: int) -> Path:
    """The file sandbox a member sees.

    The first account keeps the legacy root: the migration moved the existing
    single-user brain (and its file frames, whose paths are relative to that
    root) to the first admin, and their uploaded documents are already there.
    Every other account gets its own directory under `users/`.
    """
    if account_id == 1:
        return SANDBOX_ROOT
    return SANDBOX_ROOT / "users" / str(account_id)


@dataclass
class UserBrain:
    account_id: int
    account_name: str
    path: Path
    key: str
    store: MemoryStore
    working_memory: WorkingMemory
    retriever: Retriever
    orchestrator: Orchestrator

    def activate(self) -> None:
        """Scope this task's tools and file access to this brain.

        Context variables are per asyncio task, so a second member's request in
        flight at the same time keeps its own store and root. The scheduler sets
        this before each account's work for the same reason.
        """
        from assistant.backend.pipeline import filesystem, tool_executor

        tool_executor.activate_brain(self.store, self.orchestrator)
        filesystem.set_active_root(sandbox_root_for(self.account_id))


class BrainRegistry:
    """Lazily opened, per-account brains for the life of the process."""

    def __init__(
        self,
        llm_client: OllamaClient,
        search_tool: WebSearchTool,
        *,
        audit: Callable[[str, str | None], Awaitable[None]] | None = None,
    ) -> None:
        self._llm = llm_client
        self._search = search_tool
        # The embedding-model audit lives in main (it logs a start-up warning).
        # Injected rather than imported, because main imports this module.
        self._audit = audit
        self._brains: dict[int, UserBrain] = {}
        self._lock = asyncio.Lock()

    async def get(
        self, account_id: int, key: str, account_name: str
    ) -> UserBrain:
        """The account's brain, opening it on first use.

        A key change (a rewrap is not one; a recovery reset keeps the data key)
        drops the cached brain and reopens, so a stale key can never be used by
        mistake.
        """
        brain = self._brains.get(account_id)
        if brain is not None and brain.key == key:
            return brain
        async with self._lock:
            brain = self._brains.get(account_id)
            if brain is not None and brain.key == key:
                return brain
            if brain is not None:
                await brain.store.close()
            brain = await self._open(account_id, key, account_name)
            self._brains[account_id] = brain
            logger.info(
                "Opened brain for %s (id %d) at %s", account_name, account_id, brain.path
            )
            return brain

    async def _open(self, account_id: int, key: str, account_name: str) -> UserBrain:
        path = brain_path(account_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        await init_db(str(path), db_key=key)
        store = MemoryStore(str(path), key=key)
        await self._seed_owner(store, account_id, account_name)
        migrated = await store.migrate_scheduled_tasks_to_slots()
        if migrated:
            logger.info("Migrated %d scheduled tasks to slots", migrated)
        if self._audit is not None:
            await self._audit(str(path), key)

        working_memory = WorkingMemory(
            db_path=str(path),
            max_size=settings.working_memory_max_size,
            boost=settings.working_memory_boost,
            key=key,
        )
        retriever = Retriever(
            store=store,
            llm_client=self._llm,
            embedding_model=settings.embedding_model,
            working_memory=working_memory,
        )
        orchestrator = Orchestrator(
            deps=OrchestratorDeps(
                store=store,
                retriever=retriever,
                llm_client=self._llm,
                search_tool=self._search,
            )
        )
        return UserBrain(
            account_id=account_id,
            account_name=account_name,
            path=path,
            key=key,
            store=store,
            working_memory=working_memory,
            retriever=retriever,
            orchestrator=orchestrator,
        )

    @staticmethod
    async def _seed_owner(
        store: MemoryStore, account_id: int, account_name: str
    ) -> None:
        """A new brain needs its owner row, with the identity id as the owner id.

        The migration makes brain-internal owner ids equal identity ids so a
        `user_id` names the same person on both sides. A fresh brain must do the
        same, or the frontend's resolved account (from `/users`) and the API's
        `user_id` would disagree.
        """
        if await store.get_user(account_id) is not None:
            return
        from datetime import UTC, datetime

        from assistant.backend.db.sqlcipher import aiosqlite_connect_checked

        db = await aiosqlite_connect_checked(store.db_path, key=store.key)
        try:
            await db.execute(
                "INSERT INTO users (id, name, created_at) VALUES (?, ?, ?)",
                (account_id, account_name, datetime.now(UTC).isoformat()),
            )
            await db.commit()
        finally:
            await db.close()

    async def close_all(self) -> None:
        for brain in self._brains.values():
            await brain.store.close()
        self._brains.clear()


def scheduler_brains(
    registry: BrainRegistry, identities
) -> Callable[[], Awaitable[list]]:
    """A provider the scheduler calls each cycle to open every account's brain.

    Accounts can be created at any time, so the list is rebuilt rather than
    frozen at start-up. An account whose escrow cannot be unwrapped is skipped
    with a warning: one member's missing key must not stop the household's
    other runs.
    """

    async def provide() -> list:
        from assistant.backend.scheduler.runner import ScheduledBrain

        brains: list = []
        for account in identities.list_accounts():
            key = identities.data_key_for_scheduler(account.name)
            if not key:
                logger.warning(
                    "No scheduler escrow for %s; skipping their unattended runs",
                    account.name,
                )
                continue
            try:
                brain = await registry.get(
                    account.id, key, account.display_name or account.name
                )
            except Exception as exc:
                # One unopenable file (corrupted, replaced, wrong key) must not
                # stop the household's other runs. The failure repeats each
                # cycle, so it stays visible without taking the loop down.
                logger.error(
                    "Could not open %s's brain for scheduled work; skipping "
                    "their runs this cycle: %s",
                    account.name,
                    exc,
                )
                continue
            brains.append(
                ScheduledBrain(
                    label=account.name,
                    store=brain.store,
                    orchestrator=brain.orchestrator,
                    activate=brain.activate,
                    user_id=account.id,
                )
            )
        return brains

    return provide
