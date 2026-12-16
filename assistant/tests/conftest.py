import asyncio
import hashlib
import json
import os
import random
import shutil
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from assistant.backend.config import settings
from assistant.backend.db.schema import init_db
from assistant.backend.memory.store import MemoryStore, close_all_connections
from assistant.backend.pipeline.llm_client import ChatResponse, EmbeddingResponse, OllamaClient
from assistant.backend.pipeline.search import WebSearchTool


@pytest.fixture(autouse=True)
def _reset_active_brain():
    """Each test starts and ends with no per-request brain binding.

    In the app `activate_brain` is scoped to one asyncio task and dies with it.
    Under pytest the same context can outlive a test, so a leaked binding would
    point a later test's tools at the previous test's store.
    """
    from assistant.backend.pipeline.tool_executor import activate_brain

    activate_brain(None, None)
    yield
    activate_brain(None, None)


@pytest.fixture(autouse=True)
def _auth_off_by_default(monkeypatch):
    """Run the suite in the open rollout, whatever the host `.env` says.

    `AUTH_ENABLED=true` in the developer's `.env` is loaded by Settings, and a
    test suite that gates every route on a session because of a host setting is
    not testing this repository. The auth tests turn it on explicitly with their
    own `monkeypatch.setattr`, which overrides this for the duration of the test.
    """
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "auth_enabled", False)


class SignedInClient:
    """A `TestClient` acting as one household account.

    Every user-scoped endpoint requires `user_id` — the API no longer defaults to
    id 1, which assumed an account with that id existed *and* that it was the one
    calling. There is no auth layer, so the id rides each request; this stands in
    for the signed-in member the way a test client would carry a session cookie in
    an app that had one, so a test about files is not also a test about identity.

    An explicit `params={"user_id": ...}` still wins, for a test that is about
    identity.
    """

    def __init__(self, client: TestClient, user_id: int) -> None:
        self._client = client
        # The unwrapped client, for the one test that is about the requirement
        # itself: a request that names no account must be refused, not defaulted.
        self.raw = client
        self.user_id = user_id

    def _prepare(self, url: str, kwargs: dict) -> tuple[str, dict]:
        """Split a query already in `url` into `params`.

        httpx's `params=` *replaces* the URL's query rather than adding to it, so
        appending the account to `/files/1/download?inline=true` silently dropped
        `inline=true` — the download came back as an attachment and the test that
        checks the inline MIME type failed for a reason that had nothing to do with
        the endpoint.
        """
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query))
        params.update(kwargs.pop("params", None) or {})
        params.setdefault("user_id", self.user_id)
        return urlunsplit(parts._replace(query="")), params

    def get(self, url, **kwargs):
        url, params = self._prepare(url, kwargs)
        return self._client.get(url, params=params, **kwargs)

    def post(self, url, **kwargs):
        url, params = self._prepare(url, kwargs)
        return self._client.post(url, params=params, **kwargs)

    def put(self, url, **kwargs):
        url, params = self._prepare(url, kwargs)
        return self._client.put(url, params=params, **kwargs)

    def patch(self, url, **kwargs):
        url, params = self._prepare(url, kwargs)
        return self._client.patch(url, params=params, **kwargs)

    def delete(self, url, **kwargs):
        url, params = self._prepare(url, kwargs)
        return self._client.delete(url, params=params, **kwargs)


@pytest.fixture(autouse=True)
def _release_db_connections():
    """End every open DB connection's worker thread after each test.

    aiosqlite runs a connection on its own non-daemon worker thread, and that
    thread calls back into the event loop that opened it. A connection left open
    when its test ends outlives the loop pytest-asyncio closes, so the worker
    later raises "Event loop is closed" from inside the thread -- the
    ``PytestUnhandledThreadExceptionWarning``, with ~100 threads still alive at
    the end of the suite. The app has no equivalent problem: it builds one store
    and keeps it for the process lifetime.

    Synchronous on purpose. A sync autouse fixture covers sync and async tests
    alike, and ``close_all_connections`` needs no loop to await on -- it ends each
    worker thread outright, the same way the store's interpreter-exit hook does.
    """
    yield
    close_all_connections()


@pytest.fixture(autouse=True)
def _silence_the_decision_model(monkeypatch):
    """Answer every decision-model question with "unknown", with no network call.

    `decision._ask` posts to `settings.ollama_url/v1/systemone` on every orchestrator
    turn, waiting up to `settings.decision_timeout` (10 s). When a test container
    cannot reach the host's Ollama, the socket connects and then never answers, so
    each turn spends 2 × 10 s in that timeout -- measured 2026-10-31 at 20.16 s per
    turn, against the suite's 20 s per-test ceiling. Five orchestrator tests failed
    and read as a code hang; with the timeout unable to bite they are
    `41 passed in 6.74s`. `scripts/agent-gates.sh --full` was red on that alone.

    "Unknown" is a supported answer by the module's own contract ("a missing
    decision model returns unknown and nothing nudges"), so this changes no
    behaviour under test. A test that wants a real judgement monkeypatches
    `decision._ask` itself, which wins over this fixture.
    """
    from assistant.backend.pipeline import decision

    async def unknown(*args, **kwargs):
        return None

    monkeypatch.setattr(decision, "_ask", unknown)


_TEMPLATE_DB: Path | None = None


def fresh_db(db_path: str | Path) -> str:
    """Lay a schema-initialised database at `db_path` by copying the session template.

    Returns the path as a string, matching what `MemoryStore` and `init_db` take.
    The parent directory is created if needed (tmp_path usually exists already).
    """
    if _TEMPLATE_DB is None:
        raise RuntimeError("fresh_db called before the session schema template was built")
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_TEMPLATE_DB, target)
    return str(target)


@pytest.fixture(scope="session", autouse=True)
def _schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One initialised database for the whole suite, copied per test.

    `init_db` opens a connection (one SQLCipher key derivation, ~50ms, in encrypted
    mode) and runs the schema DDL (~40ms) — measured 100-250ms per call, and the
    suite called it in a fixture for ~25 files. A fresh database after `init_db` is
    deterministic, so build it once and copy the file (under 1ms). Tests that
    exercise `init_db` or the migrations call it directly and are unaffected.
    """
    global _TEMPLATE_DB
    path = tmp_path_factory.mktemp("schema") / "template.db"
    asyncio.run(init_db(str(path)))
    _TEMPLATE_DB = path
    return path


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> MemoryStore:
    # Not closed here: `_release_db_connections` above ends the connections after
    # every test, whether the store came from this fixture or was built directly.
    return MemoryStore(fresh_db(tmp_path / "test.db"))


@pytest.fixture
def stub_llm() -> "StubLLMClient":
    return StubLLMClient()


@pytest.fixture
def stub_search() -> WebSearchTool:
    return WebSearchTool(enabled=False)


_EMBEDDING_CLUSTERS = {
    "guitar", "fender", "stratocaster", "strings", "household", "my guitar",
}


def add_embedding_cluster(*keywords: str) -> None:
    """Register extra keywords that cluster at [1, 0, 0, ...] for tests.

    The relevance gate compares query vs result embeddings; stubbed search
    results must share a cluster with their query to survive it.
    """
    for kw in keywords:
        _EMBEDDING_CLUSTERS.add(kw.lower())


def deterministic_embedding(text: str, dim: int = 768) -> list[float]:
    """Return a deterministic embedding for integration tests.

    Keyword-clustered text (guitar/household by default, extendable via
    add_embedding_cluster) maps to [1, 0, 0, ...] so retrieval and the
    search-relevance gate can find matches without a real embedding model.
    """
    lower = text.lower()
    if any(k in lower for k in _EMBEDDING_CLUSTERS):
        return [1.0] + [0.0] * (dim - 1)
    sha = hashlib.sha256(text.encode()).digest()
    seed = int.from_bytes(sha[:8], "big")
    rng = random.Random(seed)
    return [rng.uniform(-1.0, 1.0) for _ in range(dim)]


class StubLLMClient(OllamaClient):
    """Deterministic Ollama stub for end-to-end tests.

    Mocks at the LLM boundary: classify, extract and embed all return
    controllable, deterministic outputs. No network calls.
    """

    def __init__(self) -> None:
        super().__init__()
        self._next_extraction_result: list[dict] | None = None
        self._next_association_result: list[dict] | None = None
        self.system_prompts: list[str] = []

    def set_extraction_result(
        self,
        slots: list[dict] | None = None,
        associations: list[dict] | None = None,
    ) -> None:
        """Override the next extraction response."""
        self._next_extraction_result = slots
        self._next_association_result = associations

    async def chat(
        self,
        messages,
        model: str | None = None,
        temperature: float = 0.7,
        format: str | None = None,
        stream: bool = False,
        think: bool | None = None,
        num_predict: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
    ) -> ChatResponse:
        system = messages[0].content
        self.system_prompts.append(system)
        user = messages[1].content if len(messages) > 1 else ""
        system_lower = system.lower()
        user_lower = user.lower()

        if "improve a standing daily task prompt" in system_lower:
            # P3 · T1: a deterministic critique so the endpoint and the UI can be
            # tested without a model.
            return ChatResponse(
                content='{"critique": "No time window or source is given.", '
                '"suggestion": "Each morning at 08:00, check the BBC and Reuters '
                'front pages and summarise anything that changed since yesterday."}',
                model=self.utility_model,
                done=True,
            )

        if "classify" in system_lower:
            # Check if this is the sensitivity classification prompt
            if "privacy sensitivity" in system_lower or "sensitivity" in system_lower:
                # Query sensitivity classification - return SAFE for test queries
                return ChatResponse(
                    content='{"level": "safe", "reason": "Test query", "categories": []}',
                    model=self.utility_model,
                    done=True,
                )
            if any(
                k in user_lower
                for k in (
                    "remember", "what do you know", "tell me about what you",
                    "pick up", "tell me more about", "more about",
                )
            ):
                task = "introspective"
            elif any(k in user_lower for k in (
                "actually", "that's wrong", "you got it wrong",
                "i meant", "correction", "not right",
            )):
                task = "correction"
            elif any(
                user_lower.startswith(f"{vb} ") or f" {vb}" in user_lower
                for vb in ("search for", "search", "look up", "look it up",
                           "google", "find", "find out")
            ):
                task = "search"
            else:
                task = "functional"
            return ChatResponse(
                content=f'{{"task_type": "{task}"}}',
                model=self.utility_model,
                done=True,
            )

        if "parse a user correction" in system_lower:
            # Correction-extraction expects CorrectionResult JSON
            # ({frame_name, slot_key, new_value}), not slot batches.
            slots = self._next_extraction_result or []
            self._next_extraction_result = None
            payload: dict = {}
            if slots:
                first = slots[0]
                payload = {
                    "frame_name": first.get("frame_name"),
                    "slot_key": first.get("slot_key"),
                    "new_value": first.get("value"),
                }
                if "subject" in first:
                    payload["subject"] = first["subject"]
            return ChatResponse(
                content=json.dumps(payload), model=self.utility_model, done=True
            )

        if "extract" in system_lower:
            slots: list[dict] = []
            associations: list[dict] = []
            if (
                self._next_extraction_result is not None
                or self._next_association_result is not None
            ):
                slots = self._next_extraction_result or []
                associations = self._next_association_result or []
                self._next_extraction_result = None
                self._next_association_result = None
            else:
                content = self._extraction_response(user_lower)
                return ChatResponse(content=content, model=self.utility_model, done=True)
            return ChatResponse(
                content=json.dumps({"slots": slots, "associations": associations}),
                model=self.utility_model,
                done=True,
            )

        if (
            "search" in user_lower or "apnews" in user_lower or "headline" in user_lower
        ) and "Recent Search Results" not in system:
            return ChatResponse(
                content="I don't have that capability right now — web search is unavailable.",
                model=self.chat_model,
                done=True,
            )

        if "daily task list" in system_lower:
            # Management response: the orchestrator already processed the operation.
            # Return a simple confirmation based on op_details in the user message.
            user_msg = messages[1].content if len(messages) > 1 else ""
            if "resumed" in user_msg.lower():
                content = "Done — weather_check is back on your list."
            elif "paused" in user_msg.lower():
                content = "Paused — say 'resume weather_check' to bring it back."
            elif "deleted" in user_msg.lower():
                content = "Deleted."
            elif "created" in user_msg.lower():
                content = "Added to your daily list."
            elif "not found" in user_msg.lower():
                content = "I couldn't find that task."
            elif "no task" in user_msg.lower():
                content = "You don't have any scheduled tasks yet."
            else:
                content = "Got it."
            return ChatResponse(content=content, model=self.chat_model, done=True)

        return ChatResponse(
            content="Got it — tell me more.",
            model=self.chat_model,
            done=True,
        )

    @staticmethod
    def _extraction_response(user_lower: str) -> str:
        if any(
            k in user_lower for k in ("remember", "what do you know", "what do you remember")
        ):
            slots: list[dict] = []
        elif any(k in user_lower for k in ("guitar", "fender", "stratocaster", "strings")):
            slots = [
                {
                    "frame_name": "fender_stratocaster",
                    "frame_type": "entity",
                    "key": "brand",
                    "value": "Fender",
                },
                {
                    "frame_name": "fender_stratocaster",
                    "frame_type": "entity",
                    "key": "model",
                    "value": "Stratocaster",
                },
                {
                    "frame_name": "fender_stratocaster",
                    "frame_type": "entity",
                    "key": "strings",
                    "value": "6",
                },
            ]
        else:
            slots = []
        return json.dumps({"slots": slots, "associations": []})

    async def embed(self,
        text: str | list[str],
        model: str | None = None,
    ) -> EmbeddingResponse | list[EmbeddingResponse]:
        if isinstance(text, list):
            return [
                EmbeddingResponse(embedding=deterministic_embedding(t), model=self.embedding_model)
                for t in text
            ]
        return EmbeddingResponse(
            embedding=deterministic_embedding(text),
            model=self.embedding_model,
        )


# Encryption-dependent tests: a per-account brain is only encrypted when DB_KEY
# is set, so asserting the at-rest guarantee in plain mode fails by design.
#
# Read the app's settings, not `os.environ`: the app loads `.env` through
# pydantic, so a run without `-e DB_KEY` is encrypted while the environment looks
# unset. The plain CI service sets `DB_KEY=` explicitly, which beats the file.
requires_db_key = pytest.mark.skipif(
    not settings.db_key, reason="DB_KEY not set (plain SQLite mode)"
)


# The run's verdict, carried from sessionfinish to unconfigure. `Config` does not
# expose the exit status, and `sessionfinish` is too early to exit: the terminal
# reporter prints its summary from a sessionfinish hook too, so exiting there
# hides "N failed" exactly when it matters.
_session_exit = {"status": 0}


def pytest_sessionfinish(session, exitstatus):
    _session_exit["status"] = int(exitstatus)


def pytest_unconfigure(config):
    """Exit hard when CI asks for it, after the summary has been printed.

    An aiosqlite worker thread can outlive the session (a close on a dead loop)
    and block interpreter shutdown forever; the gate would stall on a finished
    run. The status is passed through, so a failing suite still fails. Off by
    default: a local run keeps normal shutdown.
    """
    if os.environ.get("ASSISTANT_TEST_HARD_EXIT"):
        os._exit(_session_exit["status"])
