import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import Body, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi import Depends as _Depends
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, model_validator

from assistant.backend.config import settings
from assistant.backend.db.schema import init_db
from assistant.backend.db.sqlcipher import connect
from assistant.backend.logging_setup import configure_file_logging
from assistant.backend.maps.geojson import (
    GeoJSONError,
    dumps,
    empty_fc,
    validate_fc,
)
from assistant.backend.memory.metadata import (
    METADATA_KEY_EMBEDDING_MODEL,
    get_metadata,
    set_metadata,
)
from assistant.backend.memory.models import (
    Association,
    Conflict,
    Episode,
    Feedback,
    Frame,
    Slot,
    User,
)
from assistant.backend.memory.retrieval import FILE_FRAME_SOURCE_TYPES, Retriever
from assistant.backend.memory.store import (
    MemoryStore,
    merge_match_scores,
)
from assistant.backend.memory.working_memory import WorkingMemory
from assistant.backend.pipeline.extractor import (
    CorrectionResult,
    apply_correction,
    extract_correction,
    validate_correction,
)
from assistant.backend.pipeline.files import (
    IMAGE_UPLOAD_EXTS,
    SUPPORTED_UPLOAD_EXTS,
    validate_image_bytes,
)
from assistant.backend.pipeline.llm_client import ChatMessage, OllamaClient
from assistant.backend.pipeline.orchestrator import ChatRequest, ChatResponse, Orchestrator
from assistant.backend.pipeline.orchestrator import OrchestratorDeps as _OrchestratorDeps
from assistant.backend.pipeline.search import WebSearchTool
from assistant.backend.pipeline.url_safety import (
    UnsafeURLError,
    assert_public_url,
    safe_stream,
)

logger = logging.getLogger(__name__)


async def _check_embedding_model_mismatch(
    db_path: str, db_key: str | None = None
) -> None:
    """Warn when the stored vectors were not produced by the configured model.

    Two independent questions, because either one alone is misleading:

    1. Do the *labels* in frame_embeddings/episode_embeddings match the
       configured model?  A vector is only useful if it can be found, and every
       search filters by label.
    2. Do live frames actually *have* a vector under the configured label?  This
       is the one that matters and the one that was missed: the metadata key said
       the right model, so nothing warned, while 1894 of 1895 frames had no
       vector the retriever could ever find. The metadata key is a claim; this is
       the measurement.
    """
    stored_model = await get_metadata(
        db_path, METADATA_KEY_EMBEDDING_MODEL, db_key=db_key
    )
    current_model = settings.embedding_model
    if stored_model is None:
        await set_metadata(
            db_path, METADATA_KEY_EMBEDDING_MODEL, current_model, db_key=db_key
        )
        logger.info("Seeded metadata with embedding_model=%s", current_model)
    elif stored_model != current_model:
        logger.warning(
            "Embedding model mismatch: metadata has '%s' but settings have '%s'. "
            "Run 'assistant db reembed --model %s' to re-embed all frames.",
            stored_model,
            current_model,
            current_model,
        )

    from assistant.backend.db.sqlcipher import open_checked_db

    try:
        async with open_checked_db(db_path, key=db_key) as db:
            frame_labels = await db.execute_fetchall(
                "SELECT embedding_model, COUNT(*) FROM frame_embeddings "
                "GROUP BY embedding_model ORDER BY 2 DESC"
            )
            # execute_fetchall, not execute_fetchone: the SQLCipher wrapper only
            # forwards part of the aiosqlite Connection surface, and the missing
            # method raised inside the try below, turning the whole audit into a
            # debug line. Same reason this returns quietly rather than loudly --
            # a diagnostic must not be able to stop the assistant from starting.
            unembedded = await db.execute_fetchall(
                "SELECT COUNT(*) FROM frames f "
                "WHERE f.deleted_at IS NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM frame_embeddings fe"
                "  WHERE fe.frame_id = f.id AND fe.embedding_model = ?"
                ")",
                (current_model,),
            )
    except Exception as exc:
        logger.warning("Embedding model audit could not run: %s", exc)
        return

    if not frame_labels:
        return

    labels = ", ".join(f"{model}={count}" for model, count in frame_labels)
    missing = unembedded[0][0] if unembedded else 0

    if len(frame_labels) > 1 and missing:
        # Only a warning when it strands something. `reembed` deliberately keeps
        # the previous model's vectors, so a completed migration always leaves two
        # labels behind; warning about that unconditionally would fire on every
        # boot forever and teach the reader to skip this line. The condition that
        # actually hurts is a live frame reachable only under a stale label.
        logger.warning(
            "frame_embeddings holds vectors from more than one model (%s), and %d "
            "live frames have none under '%s'. Searches filter on embedding_model, "
            "so those frames cannot be found at all. Run "
            "'assistant db reembed --model %s'.",
            labels,
            missing,
            current_model,
            current_model,
        )
    elif len(frame_labels) > 1:
        # Stale labels, but every live frame is covered by the configured model:
        # the old vectors are dead weight, not a defect. Worth knowing, not worth
        # interrupting anyone about.
        logger.info(
            "frame_embeddings also holds %d vectors under other labels (%s); every "
            "live frame is covered by '%s', so retrieval is unaffected. Safe to prune.",
            sum(count for model, count in frame_labels if model != current_model),
            labels,
            current_model,
        )

    if missing:
        logger.warning(
            "%d live frames have no '%s' embedding and are therefore "
            "unretrievable by similarity. Run 'assistant db reembed --model %s'. "
            "Stored vectors: %s",
            missing,
            current_model,
            current_model,
            labels,
        )



# Global state for the app (initialized in lifespan)
_state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize DB, store, retriever, llm client on startup."""
    # App loggers (scheduler housekeeping, consolidation, episode top-up) emit
    # at INFO — without a root handler those logs vanish. Uvicorn configures
    # only its own loggers.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # A second sink, when one is configured: stdout dies with the container, so
    # the evidence for a failure is erased by the next rebuild (B-28).
    configure_file_logging(settings.log_file)
    db_path = settings.database_path
    # Ensure parent dir exists
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    # Model and search are household-wide: no memory, no owner. They are built
    # first because both rollouts need them (the legacy brain, and every
    # per-account brain the registry opens).
    llm_client = OllamaClient(
        base_url=settings.ollama_url,
        chat_model=settings.chat_model,
        utility_model=settings.utility_model,
        embedding_model=settings.embedding_model,
        coder_model=settings.coder_model,
        math_model=settings.math_model,
        math_num_ctx=settings.math_num_ctx,
        math_keep_alive=settings.math_keep_alive,
        verify_tls=settings.ollama_tls_cert if settings.ollama_tls_cert else True,
        chat_num_ctx=settings.chat_num_ctx,
        utility_num_ctx=settings.utility_num_ctx,
        timeout=settings.ollama_timeout,
        keep_alive=settings.ollama_keep_alive,
        tools_model=settings.tools_model,
        tools_num_ctx=settings.tools_num_ctx,
        tools_keep_alive=settings.tools_keep_alive,
        max_model=settings.max_model,
        max_num_ctx=settings.max_num_ctx,
        max_keep_alive=settings.max_keep_alive,
    )
    search_tool = WebSearchTool(
        base_url=settings.search_base_url,
        enabled=True,
    )
    _state["llm_client"] = llm_client
    _state["search_tool"] = search_tool

    # With auth on, each request opens its own account's brain (T3). The legacy
    # shared brain is not opened at all: an agent that still pointed tools at it
    # would write one member's turn into the old file, which is the exact leak
    # this ticket closes.
    registry = None
    legacy_store = None
    legacy_orchestrator = None
    if settings.auth_enabled:
        from assistant.backend.auth.brains import BrainRegistry

        registry = BrainRegistry(
            llm_client, search_tool, audit=_check_embedding_model_mismatch
        )
        _state["brains"] = registry
    else:
        db_path = settings.database_path
        await init_db(db_path)
        await _check_embedding_model_mismatch(db_path)
        store = MemoryStore(db_path)
        migrated = await store.migrate_scheduled_tasks_to_slots()
        if migrated:
            logger.info("Migrated %d scheduled tasks to slots", migrated)
        working_memory = WorkingMemory(
            db_path=db_path,
            max_size=settings.working_memory_max_size,
            boost=settings.working_memory_boost,
        )
        retriever = Retriever(
            store=store,
            llm_client=llm_client,
            embedding_model=settings.embedding_model,
            working_memory=working_memory,
        )
        orchestrator = Orchestrator(
            deps=_OrchestratorDeps(
                store=store,
                retriever=retriever,
                llm_client=llm_client,
                search_tool=search_tool,
            )
        )
        _state["store"] = store
        _state["working_memory"] = working_memory
        _state["retriever"] = retriever
        _state["orchestrator"] = orchestrator
        legacy_store, legacy_orchestrator = store, orchestrator

    scheduler_provider = None
    if registry is not None:
        # The scheduler needs a key for every account and no login, so it opens
        # each brain with the host escrow. A broken escrow disables unattended
        # runs with a loud log rather than taking the household's login down.
        try:
            from assistant.backend.auth.brains import scheduler_brains

            scheduler_provider = scheduler_brains(registry, get_identity_store())
        except Exception as exc:
            logger.error(
                "Per-account scheduler disabled: identity store unavailable: %s", exc
            )
    elif legacy_store is not None:
        async def _legacy_brains():
            from assistant.backend.scheduler.runner import ScheduledBrain

            users = await legacy_store.list_users()
            owner_id = users[0].id if users else None
            brain = ScheduledBrain(
                label="household",
                store=legacy_store,
                orchestrator=legacy_orchestrator,
                activate=lambda: None,
                user_id=owner_id,
            )
            return [brain]

        scheduler_provider = _legacy_brains

    # Initialize the tool executor. With auth on there is deliberately no
    # default store: every request binds its account's brain before a tool can
    # run, and a missing binding must fail loudly rather than write to the old
    # shared file.
    from assistant.backend.pipeline.tool_executor import init_store
    try:
        init_store(
            None if settings.auth_enabled else db_path,
            embed_fn=llm_client.embed_one,
            embedding_model=llm_client.embedding_model,
            search_tool=search_tool,
            orchestrator=legacy_orchestrator,
        )
        logger.info(
            "Tool executor initialized (%s)",
            "per-account brains" if settings.auth_enabled else "the shared brain",
        )
    except Exception as e:
        logger.error("Failed to initialize tool executor: %s", e, exc_info=True)

    scheduler_task = None
    if settings.scheduler_enabled and scheduler_provider is not None:
        import signal

        from assistant.backend.scheduler.runner import _signal_handler

        try:
            signal.signal(signal.SIGTERM, _signal_handler)
            signal.signal(signal.SIGINT, _signal_handler)
        except ValueError:
            pass  # Not in main thread (e.g., test environments)

        from assistant.backend.scheduler.runner import start_scheduler

        scheduler_task = asyncio.create_task(start_scheduler(scheduler_provider))
        logger.info("Scheduler background task started")

    logger.info(
        "Assistant started. DB: %s, Ollama: %s, Search: enabled, auth: %s",
        db_path,
        settings.ollama_url,
        "on (per-account brains)" if settings.auth_enabled else "off (shared brain)",
    )

    yield

    if scheduler_task:
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass
        logger.info("Scheduler background task stopped")

    await llm_client.close()
    await search_tool.close()
    # Before the loop that owns them goes away, or the pooled connections'
    # worker threads would hold up interpreter shutdown.
    if registry is not None:
        await registry.close_all()
    elif legacy_store is not None:
        await legacy_store.close()
    _state.clear()


app = FastAPI(
    title="Cognitive Digital Assistant",
    description=(
        "Privacy-first assistant with frame/slot memory, learns from every conversation."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

# Mount static files for the web UI
_static_path = Path(__file__).parent / "static"
_static_path.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_static_path)), name="static")
# The frontend bundle is build output: present in the image, absent in a fresh
# checkout (and excluded from the Docker build context so it cannot clobber the
# freshly built copy). Mount only when it exists, rather than failing to import.
_assets_path = _static_path / "assets"
if _assets_path.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_assets_path)), name="assets")

_INDEX_PATH = _static_path / "index.html"


def _spa_response() -> Response:
    """The SPA shell if it has been built, else a minimal HTML page.

    The bundle is build output: present in the image, absent in a fresh checkout
    (and excluded from the Docker build context so it cannot clobber the freshly
    built copy). These routes must return HTML either way -- in dev the app is
    served by Vite, and a 404 here would break a deep link.
    """
    if _INDEX_PATH.exists():
        return FileResponse(str(_INDEX_PATH))
    return HTMLResponse(
        '<!doctype html><html><head><meta charset="utf-8">'
        "<title>MyDigitalAssistant.ai</title>"
        "</head><body><p>The web UI has not been built. Run <code>npm run build</code> "
        "in <code>frontend/</code>, or use the dev server.</p></body></html>"
    )


async def request_brain(request: Request):
    """The signed-in account's brain, or None when auth is off (the open rollout).

    The account comes from the session cookie, never from a query parameter, and
    the brain is opened with that account's data key. Opening it also binds the
    tool executor and the file sandbox to it for this request's task, so a tool
    call in the same turn reads and writes the same brain the route did.
    """
    from assistant.backend.auth.brains import UserBrain

    account = current_account(request)
    if account is None:
        return None
    token = _session_token(request)
    key = session_data_key(token)
    if not key:
        # The session row outlives the process (remember-me is 30 days), but the
        # unwrapped key is held in memory only. A restart therefore used to end
        # every live session at its first data request. The host escrow already
        # unwraps this account's key for unattended runs, so a *valid* session
        # may use it too: the session is the proof of sign-in, the escrow is
        # only how the key is recovered. Without the escrow, ask for the
        # password again rather than pretending the brain is open.
        key = get_identity_store().data_key_for_scheduler(account.name)
        if key and token:
            _session_keys[_token_hash(token)] = key
    if not key:
        raise HTTPException(
            status_code=401, detail="Your session expired. Sign in again."
        )
    registry = _state.get("brains")
    if registry is None:
        raise HTTPException(
            status_code=503, detail="The per-account store is not ready yet."
        )
    brain: UserBrain = await registry.get(
        account.id, key, account.display_name or account.name
    )
    brain.activate()
    return brain


async def get_store(request: Request) -> MemoryStore:
    brain = await request_brain(request)
    if brain is not None:
        return brain.store
    store = _state.get("store")
    if store is None:
        raise HTTPException(status_code=503, detail="No brain is available.")
    return store


async def get_orchestrator(request: Request) -> Orchestrator:
    brain = await request_brain(request)
    if brain is not None:
        return brain.orchestrator
    orchestrator = _state.get("orchestrator")
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="No orchestrator is available.")
    return orchestrator


# Web UI
@app.get("/chat-ui")
async def chat_ui():
    """Serve the web chat interface (SolidJS SPA)."""
    return _spa_response()


@app.get("/assistant/name")
async def get_assistant_name(store: MemoryStore = _Depends(get_store)):
    """Return the assistant's own name, from the identity_name frame if set."""
    from .pipeline.extractor import IDENTITY_FRAME, IDENTITY_NAME_SLOT

    name_frame = await store.get_frame_by_name(IDENTITY_FRAME)
    if name_frame:
        slot = await store.get_slot(name_frame.id, IDENTITY_NAME_SLOT)
        if slot:
            return {"name": slot.value}
    return {"name": settings.assistant_name}


@app.get("/brain-ui")
async def brain_ui():
    """Serve the brain visualization interface (SolidJS SPA)."""
    return _spa_response()


# Health
@app.get("/health")
async def health():
    """Health check. Verifies Ollama is reachable and reports the model fleet."""
    llm = _state.get("llm_client")
    ollama_ok = await llm.health_check() if llm else False
    thinking_supported = False
    if llm and ollama_ok:
        try:
            thinking_supported = await llm.supports_thinking(settings.chat_model)
        except Exception:  # pragma: no cover - probe must never break health
            thinking_supported = False
    return {
        "status": "ok",
        "ollama_reachable": ollama_ok,
        "models": {
            "chat": settings.chat_model,
            "tools": settings.tools_model,
            "utility": settings.utility_model,
            "embedding": settings.embedding_model,
            "coder": settings.coder_model or settings.chat_model,
            "max": settings.max_model or settings.chat_model,
            "math": settings.math_model or "(disabled)",
            "decision": settings.decision_model or "(disabled)",
            "decision_completion": settings.decision_completion_model or "(disabled)",
        },
        "thinking_supported": thinking_supported,
    }


@app.get("/healthz")
async def healthz():
    """Liveness probe: is this process up and serving?

    Deliberately does **no** I/O, and that is the whole point. `/health` reports
    the model fleet and probes Ollama, which can block for the client timeout
    (up to `OLLAMA_TIMEOUT`, 600s in compose) when Ollama is down. Used as a
    container healthcheck, that would mark the app unhealthy during an Ollama
    outage and — with autoheal — restart it in a loop. Restarting this container
    cannot fix Ollama, so the liveness probe must not depend on it.

    A hung event loop still fails this probe (the request is never served), which
    is the case a restart does fix.
    """
    return {"status": "ok"}

# --- P4 auth ---------------------------------------------------------------
# The identity DB is lazy so a first run, a test, or a break-glass can point it
# somewhere else. AUTH_ENABLED defaults false: the app runs as before, and the
# gate is turned on only after an admin exists.

_identity_store = None
# Unwrapped per-user data keys, held server-side for the life of a session.
# Never sent to the client; dropped on logout/expiry.
_session_keys: dict[str, str] = {}
_login_attempts: dict[str, list[float]] = {}


def get_identity_store():
    global _identity_store
    if _identity_store is None:
        from assistant.backend.auth.identity import (
            IdentityStore,
            load_or_create_scheduler_key,
        )

        _identity_store = IdentityStore(
            settings.identity_db_path,
            settings.identity_key,
            scheduler_key=load_or_create_scheduler_key(settings.scheduler_key_file),
        )
    return _identity_store


def _token_hash(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode()).hexdigest()


def _session_token(request: Request) -> str | None:
    return request.cookies.get(settings.session_cookie_name)


def session_data_key(token: str | None) -> str | None:
    """The unwrapped brain data key for a session, if one is live."""
    return _session_keys.get(_token_hash(token)) if token else None


def _rate_limited(name: str) -> bool:
    now = time.time()
    attempts = [t for t in _login_attempts.get(name, []) if now - t < 300]
    _login_attempts[name] = attempts
    return len(attempts) >= 5


def _record_attempt(name: str) -> None:
    _login_attempts.setdefault(name, []).append(time.time())


class LoginRequest(BaseModel):
    name: str
    password: str
    remember: bool = False


class RecoverRequest(BaseModel):
    name: str
    recovery_key: str
    new_password: str


def _account_dict(account) -> dict:
    return {
        "id": account.id,
        "name": account.name,
        "display_name": account.display_name,
        "role": account.role,
    }


def current_account(request: Request):
    """The authenticated account, or None when auth is off (the open rollout)."""
    if not settings.auth_enabled:
        return None
    token = _session_token(request)
    account = get_identity_store().resolve_session(token) if token else None
    if account is None:
        raise HTTPException(status_code=401, detail="Sign in first.")
    return account


@app.post("/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response):
    """Sign a household member in and open their brain.

    Opening the brain here rather than on the first page load makes a brain that cannot
    be opened a clear sign-in error instead of a logged-in UI whose every read fails.
    """
    if _rate_limited(body.name.strip()):
        raise HTTPException(
            status_code=429, detail="Too many attempts. Wait a few minutes."
        )
    from assistant.backend.auth.identity import AccountDisabledError

    try:
        auth = get_identity_store().authenticate(body.name, body.password)
    except AccountDisabledError as exc:
        raise HTTPException(
            status_code=403,
            detail="This account is not active. Ask an admin to re-enable or restore it.",
        ) from exc
    if auth is None:
        _record_attempt(body.name.strip())
        raise HTTPException(status_code=401, detail="Wrong name or password.")
    account, data_key = auth
    token, max_age = get_identity_store().create_session(
        account.id, remember=body.remember
    )
    _session_keys[_token_hash(token)] = data_key

    # Open the brain now, not on the first page load. A DB that cannot open
    # (wrong key, a file replaced underneath it) is then a clear sign-in error
    # instead of a logged-in UI whose every read fails. Opening also seeds a
    # new account's owner row before the SPA asks `/users`.
    registry = _state.get("brains")
    if registry is not None:
        try:
            await registry.get(
                account.id, data_key, account.display_name or account.name
            )
        except Exception as exc:
            logger.exception("Could not open the brain for %s", account.name)
            _session_keys.pop(_token_hash(token), None)
            get_identity_store().revoke_session(token)
            raise HTTPException(
                status_code=500,
                detail=(
                    "Your brain could not be opened. The password was correct, so "
                    "the data file may be damaged or was encrypted with another key. "
                    "Use the recovery key, or inspect the file before retrying."
                ),
            ) from exc

    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )
    return {"user": _account_dict(account)}


@app.get("/auth/me")
async def auth_me(request: Request):
    """Who is signed in. Returns `auth_enabled: false` when the login layer is off."""
    if not settings.auth_enabled:
        return {"auth_enabled": False, "user": None}
    token = _session_token(request)
    account = get_identity_store().resolve_session(token) if token else None
    return {
        "auth_enabled": True,
        "user": _account_dict(account) if account else None,
    }


@app.post("/auth/logout")
async def auth_logout(request: Request, response: Response):
    """Revoke the current session and clear its cookie."""
    token = _session_token(request)
    if token:
        get_identity_store().revoke_session(token)
        _session_keys.pop(_token_hash(token), None)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "ok"}


@app.post("/auth/recover")
async def auth_recover(body: RecoverRequest):
    """Reset a password using the account's recovery key."""
    try:
        get_identity_store().reset_with_recovery(
            body.name, body.recovery_key, body.new_password
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.get("/settings")
async def get_settings() -> dict:
    """Frontend-facing settings: the Brave toggle and the map page."""
    from assistant.backend.maps.config import MAP_STYLES

    return {
        "brave_enabled": settings.brave_enabled,
        "brave_configured": bool(settings.brave_api_key),
        # Maps gate the TopBar button, the route and tile rendering together; the
        # styles ride here so the client never sniffs a style's layers.
        "maps_enabled": settings.maps_enabled,
        "map_tiles_base_url": settings.map_tiles_base_url,
        "map_styles": MAP_STYLES,
    }


# --- P5: email -------------------------------------------------------------
# Sending is a deliberate egress; these routes exist so the CLI and a future
# settings page can test the SMTP configuration and see the outbox without
# opening the database.

_email_test_times: dict[int, float] = {}


@app.post("/email/test")
async def email_test(
    to: str | None = None,
    store: MemoryStore = _Depends(get_store),
    _account=_Depends(current_account),
):
    """Send one test message to the household address (or an allowlisted one)."""
    from assistant.backend.email import (
        EmailDisabledError,
        EmailError,
        EmailInvalidError,
        EmailNotConfiguredError,
        EmailRecipientNotAllowedError,
        send_message,
    )
    from assistant.backend.email.outbox import record_sent

    if not settings.email_enabled:
        raise HTTPException(
            status_code=400, detail="Email is disabled (EMAIL_ENABLED=false)."
        )
    recipient = (to or settings.email_to or "").strip()
    if not recipient:
        raise HTTPException(
            status_code=400, detail="Set EMAIL_TO in .env (or pass ?to=)."
        )

    key = _account.id if _account is not None else 0
    now = time.time()
    if now - _email_test_times.get(key, 0) < 30:
        raise HTTPException(
            status_code=429, detail="One test send per 30 seconds."
        )
    _email_test_times[key] = now

    try:
        sent_to = await send_message(
            recipient,
            "MyDigitalAssistant test email",
            "This is a test message from your assistant. If you can read this, "
            "SMTP is configured correctly.",
        )
    except (
        EmailDisabledError,
        EmailNotConfiguredError,
        EmailRecipientNotAllowedError,
        EmailInvalidError,
    ) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EmailError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    owner = _account.id if _account is not None else None
    try:
        await record_sent(store, sent_to, "MyDigitalAssistant test email", owner)
    except Exception as exc:  # the mail left; the audit must not fail the request
        logger.warning("test email sent but outbox audit failed: %s", exc)
    return {"status": "sent", "to": sent_to}


@app.get("/email/outbox")
async def email_outbox(
    limit: int = 50,
    store: MemoryStore = _Depends(get_store),
):
    """The signed-in account's recent sends and failures (no message bodies)."""
    from assistant.backend.email.outbox import list_rows

    return {"rows": await list_rows(store, limit=max(1, min(limit, 200)))}


# --- Calendar: an iCalendar file in the sandbox (P7) ---
# The `.ics` file is the source of truth. The page is `/schedule`, not `/calendar`:
# a page route and an API path must not share a path (the `/map` vs `/maps` rule).

_CALENDAR_FILE = "calendar.ics"


class CalendarEventResponse(BaseModel):
    uid: str
    summary: str
    description: str | None = None
    location: str | None = None
    start: str
    end: str | None = None
    all_day: bool
    recurring: bool


class CalendarTaskResponse(BaseModel):
    id: int
    name: str
    next_run: str | None = None
    last_run: str | None = None
    enabled: bool = True


class CalendarResponse(BaseModel):
    file: str
    events: list[CalendarEventResponse]
    tasks: list[CalendarTaskResponse]
    truncated: bool = False


def _calendar_filename(file: str | None) -> str:
    """The `.ics` file a request names, or the default.

    `read_sandbox_file` already guards traversal; this refuses a name that could
    escape at the boundary, where the refusal can say which rule broke.
    """
    if not file:
        return _CALENDAR_FILE
    if (
        not file.lower().endswith(".ics")
        or file.startswith("/")
        or file.startswith(".")
        or "\\" in file
        or ".." in Path(file).parts
    ):
        raise HTTPException(
            status_code=422,
            detail=f"a calendar file must be a sandbox-relative .ics path, not {file!r}",
        )
    return file


@app.get("/calendar", response_model=CalendarResponse)
async def get_calendar(
    user_id: int,
    file: str | None = None,
    store: MemoryStore = _Depends(get_store),
):
    """The calendar as JSON: events from the `.ics`, tasks projected from memory.

    A missing file is an empty calendar, not an error; a malformed one is a 422
    naming the file. Recurring events are returned once with `recurring: true`;
    expansion is a later pass.
    """
    from assistant.backend.pipeline.calendar import CalendarParseError, parse_ics
    from assistant.backend.pipeline.filesystem import SandboxError, read_sandbox_file

    name = _calendar_filename(file)
    try:
        text = read_sandbox_file(name)
    except FileNotFoundError:
        text = ""
    except (OSError, ValueError, SandboxError) as exc:
        raise HTTPException(
            status_code=422, detail=f"{name} could not be read: {exc}"
        ) from exc

    try:
        events, truncated = parse_ics(text) if text.strip() else ([], False)
    except CalendarParseError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{name} is not a valid iCalendar file: {exc}",
        ) from exc

    tasks = await store.get_scheduled_tasks(owner_user_id=user_id)
    return CalendarResponse(
        file=name,
        events=[CalendarEventResponse(**event.__dict__) for event in events],
        tasks=[
            CalendarTaskResponse(
                id=task["id"],
                name=task["name"],
                next_run=task.get("next_run"),
                last_run=task.get("last_run"),
                enabled=bool(task.get("enabled", True)),
            )
            for task in tasks
        ],
        truncated=truncated,
    )


# --- Map: a GeoJSON file in the sandbox (docs/MAPS.md) ---

# An ordinary sandbox file at the sandbox root, so the agent reaches it with the
# existing file tools — `read_file("map.geojson")`, `glob("*.geojson")`.
_MAP_FILE = "map.geojson"
_MAP_SUFFIXES = (".geojson", ".json")


def _map_filename(file: str | None) -> str:
    """The map file a request names, or the default.

    A sandbox-relative path to a `.geojson` or `.json` file. This reaches the filesystem
    through `read_sandbox_file` / `write_sandbox_bytes`, which already guard traversal —
    but a name that *could* escape is refused at the boundary, where the refusal can say
    which rule broke.
    """
    if not file:
        return _MAP_FILE
    if (
        not file.endswith(_MAP_SUFFIXES)
        or file.startswith("/")
        or file.startswith(".")
        or "\\" in file
        or ".." in Path(file).parts
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "a map file must be a sandbox-relative .geojson or .json path, "
                f"not {file!r}"
            ),
        )
    return file


def _is_map_geojson(path: Path) -> bool:
    """Whether a file is GeoJSON the map page can render — **by content**.

    Not by extension, and not by where it sits: the extension is a habit, and this
    sandbox already holds a ship's track at `geojson/ever_given.json`, a map by every
    measure that matters. Anything that will not parse, or parses to something else, is
    not offered.

    `Feature` counts, not just `FeatureCollection`. A file holding one Feature is a
    one-point map, and refusing it meant a file the agent had just written on request did
    not appear in the picker — the user asked for a map and could not open it. `get_map`
    wraps it, so the page still sees the one shape it renders.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, UnicodeDecodeError):
        return False
    return isinstance(data, dict) and data.get("type") in ("FeatureCollection", "Feature")


@app.get("/map/files")
async def list_map_files(_brain=_Depends(request_brain)) -> dict:
    """The sandbox's GeoJSON files — what the page's picker offers.

    Recursive, and decided by content: a map is a FeatureCollection wherever it sits and
    whatever it is called. Files that cannot parse are skipped rather than reported,
    because the picker is a list of things to open and an unopenable entry is not one.

    `map.geojson` is always included, even before it exists — the page creates it on
    first save, and a picker that could not name it could never start one.
    """
    from assistant.backend.pipeline.filesystem import get_sandbox_root

    root = get_sandbox_root()
    names: list[str] = []
    try:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in _MAP_SUFFIXES:
                continue
            if _is_map_geojson(path):
                names.append(str(path.relative_to(root)))
    except OSError:
        names = []
    names.sort()
    if _MAP_FILE not in names:
        names.insert(0, _MAP_FILE)
    return {"files": names}


@app.get("/map")
async def get_map(file: str | None = None, _brain=_Depends(request_brain)) -> dict:
    """The named map as a FeatureCollection, or an empty one when the file is absent.

    The page is the only writer; the agent only reads. A file that will not parse is
    reported honestly rather than repaired, and the message names the file — with more
    than one map in the sandbox, "not a FeatureCollection" alone does not say which.
    """
    from assistant.backend.pipeline.filesystem import read_sandbox_file

    name = _map_filename(file)
    try:
        text = read_sandbox_file(name)
    except FileNotFoundError:
        return empty_fc()
    try:
        data = json.loads(text)
    except ValueError as e:
        raise HTTPException(
            status_code=422, detail=f"{name} is not valid JSON: {e}"
        ) from e
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail=f"{name} is not a GeoJSON object")
    if data.get("type") == "Feature":
        # One Feature is a one-point map. The page renders FeatureCollections, so wrap it
        # rather than refusing a file the picker just offered.
        return {"type": "FeatureCollection", "features": [data]}
    if data.get("type") != "FeatureCollection":
        raise HTTPException(
            status_code=422, detail=f"{name} is not a FeatureCollection or Feature"
        )
    return data


@app.put("/map")
async def put_map(
    user_id: int,
    payload: dict = Body(...),
    file: str | None = None,
    store: MemoryStore = _Depends(get_store),
) -> dict:
    """Replace the named map with the posted FeatureCollection.

    The page holds the whole map, so it PUTs the whole file on every change (add,
    edit, remove) — no per-point endpoints, no read-modify-write race, because the
    page is the only writer. Validated and canonicalised, then written atomically.
    """
    from assistant.backend.pipeline.files import apply_file_to_memory
    from assistant.backend.pipeline.filesystem import write_sandbox_bytes

    name = _map_filename(file)
    try:
        canonical = validate_fc(payload)
    except GeoJSONError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    content = dumps(canonical).encode("utf-8")
    write_sandbox_bytes(name, content, overwrite=True)
    # The bytes alone are not enough: `GET /files/list` is a view over *file
    # frames*, and every other writer of a sandbox file — the upload endpoint,
    # `write_file`, `edit_file` — funnels through `apply_file_to_memory`. Skipping
    # it left map.geojson on disk and readable by the agent but absent from the
    # Files view: the user's own content, invisible to the user. Idempotent by
    # frame name, so a save that only edits a description just refreshes it — and
    # one frame per map file, so each map is a file the user can find.
    #
    # Wrapped like `edit_file`'s refresh: the file is written and is the source of
    # truth, so a memory problem must not turn a save that happened into a 500 the
    # UI reports as "could not save".
    try:
        from assistant.backend.pipeline.file_names import file_frame_name

        await apply_file_to_memory(
            store,
            frame_name=file_frame_name(name),
            safe_filename=name,
            ext="geojson",
            content_bytes=content,
            user_id=user_id,
            source_type="file_create",
            source_reliability=0.8,
        )
    except Exception as e:
        logger.warning("map memory refresh failed for %s: %s", name, e)
    return canonical


# Search
@app.get("/search")
async def search_frames(
    q: str,
    limit: int = Query(default=10, ge=1, le=100),
    min_similarity: float | None = None,
    min_relevance: float | None = None,
    store: MemoryStore = _Depends(get_store),
    orch: Orchestrator = _Depends(get_orchestrator),
):
    """Search frames by similarity.

    Returns frames whose embeddings are similar to the query.
    Results include frame details, slots, and similarity score.

    The threshold is accepted under both spellings: ``min_relevance`` (what the
    frontend and the retriever call it) and ``min_similarity`` (this endpoint's
    historical name). Accepting only one meant a client sending the other got the
    0.3 default silently.
    """
    threshold = min_relevance if min_relevance is not None else min_similarity
    if threshold is None:
        threshold = 0.3

    if not q.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    # Embed the query
    query_response = await orch.llm_client.embed(q)

    # Search using sqlite-vec
    results = await store.search_similar_frames(
        embedding=query_response.embedding,
        # `None` means "skip ownership filtering", which is what this endpoint
        # wants. It passed `0` — and `0` is not `None`: the store then filtered to
        # `owner_user_id = 0 OR owner_user_id IS NULL`, so the search returned only
        # unowned frames and silently missed every frame the user actually owned.
        user_id=None,
        embedding_model=settings.embedding_model,
        limit=limit,
        min_distance=1.0 - threshold,
     )
    
    return {
        "query": q,
        "results": [
            {
                "frame_id": frame.id,
                "name": frame.name,
                "type": frame.type,
                "confidence": frame.confidence,
                "slots": [
                    {"key": s.key, "value": s.value, "confidence": s.confidence}
                    for s in slots
                ],
                "similarity": round(similarity, 3),
            }
            for frame, slots, similarity in results
        ],
        "total_found": len(results),
    }


# Chat

# Live stage progress for in-flight turns (transparency in the chat UI).
# Keyed by client-supplied turn_id; small, pruned, best-effort only.
_turn_progress: dict[str, dict] = {}
_TURN_PROGRESS_MAX = 200
# Strong references to in-flight turns, so a detached turn is not garbage
# collected while its client is gone (a page refresh).
_background_turns: set[asyncio.Task] = set()
# turn_id -> the task running it, so `POST /chat/cancel/{turn_id}` can cancel
# the work itself (the blocking LLM call and tool loop), not just the UI.
_turn_tasks: dict[str, asyncio.Task] = {}
# turn_id -> the account that started it. A signed-in member may poll or stop
# only their own turn; turn ids are client-supplied, so possession is not proof.
_turn_owners: dict[str, int] = {}


def _prune_turn_progress() -> None:
    if len(_turn_progress) <= _TURN_PROGRESS_MAX:
        return
    now = time.time()
    for tid in [
        t
        for t, v in _turn_progress.items()
        if v.get("done") or now - v.get("started_at", 0) > 600
    ]:
        _turn_progress.pop(tid, None)
        _turn_owners.pop(tid, None)


async def _process_attached_files(
    attached_files: list[dict],
    store: "MemoryStore",
    user_id: int,
) -> tuple[list[dict], list[dict]]:
    """Resolve chat attachments to uploaded file frames.

    Two shapes are accepted:

    1. **A frame reference** (`frame_id` / `frame_name`) — the client uploaded
       the file through `POST /files/upload` first and is pointing at it. This is
       the input bar's path and the only one that carries binary formats
       correctly, because the bytes travelled as multipart rather than as UTF-8
       text. The file is already stored, so it is referenced, never re-uploaded.
    2. **Inline text** (`text`) — a legacy text-only attachment. Its bytes are
       the text's UTF-8 encoding, which is correct *only* for the text formats an
       older client could offer. Kept so an old client does not break.

    Returns `(uploaded_files, file_contents)`, index-aligned. A file that cannot
    be resolved is skipped with a warning rather than failing the whole turn.
    """
    uploaded_files: list[dict] = []
    file_contents: list[dict] = []

    for fc in attached_files:
        filename = fc.get("name", "unknown")
        ext = (fc.get("ext") or "txt").lower()
        frame_id = fc.get("frame_id")
        frame_name = fc.get("frame_name")

        if frame_id is not None or frame_name:
            frame = None
            if frame_id is not None:
                frame = await store.get_frame(int(frame_id))
            if frame is None and frame_name:
                frame = await store.get_frame_by_name(frame_name)
            if frame is None:
                logger.warning(
                    "Attached file reference not found: %s", frame_id or frame_name
                )
                continue
            # Ownership: a frame reference must not become a way to read another
            # user's file. `None` means "not scoped", matching the file API.
            if frame.owner_user_id not in (None, user_id):
                logger.warning(
                    "Refusing attached file %s: owned by another user", frame.id
                )
                continue

            slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
            resolved_name = slots.get("file_name") or filename
            resolved_ext = (slots.get("file_ext") or ext).lower()
            is_image = resolved_ext in IMAGE_UPLOAD_EXTS
            safe_name = slots.get("file_safe_name") or ""
            uploaded_files.append({
                "frame_id": frame.id,
                "frame_name": frame.name,
                "file_name": resolved_name,
                "file_ext": resolved_ext,
                "path": safe_name,
                "is_image": is_image,
            })
            file_contents.append({
                "name": resolved_name,
                "ext": resolved_ext,
                "preview": "" if is_image else (fc.get("preview") or "")[:500],
                "key_entities": fc.get("key_entities", []),
                "open_questions": fc.get("open_questions", []),
                "is_image": is_image,
            })
            continue

        # Legacy inline-text attachment.
        if ext not in SUPPORTED_UPLOAD_EXTS:
            logger.warning("Skipping unsupported file type: .%s", ext)
            continue
        text_content = fc.get("text", "")
        try:
            upload_result = await upload_file_to_memory(
                filename=filename,
                content=text_content.encode("utf-8"),
                ext=ext,
                store=store,
                user_id=user_id,
            )
        except Exception as e:
            logger.error("Failed to upload attached file %s: %s", filename, e)
            continue

        uploaded_files.append({
            "frame_id": upload_result["frame_id"],
            "frame_name": upload_result["frame_name"],
            "file_name": upload_result["file_name"],
            "file_ext": upload_result["file_ext"],
            "path": upload_result.get("path", ""),
            "is_image": False,
        })
        file_contents.append({
            "name": filename,
            "ext": ext,
            "preview": (fc.get("preview") or "")[:500],
            "key_entities": fc.get("key_entities", []),
            "open_questions": fc.get("open_questions", []),
            "is_image": False,
        })

    return uploaded_files, file_contents


# One user turn sends at most this many local images to the vision model. Files
# stay usable from the browser regardless; this bounds a single model request.
_MAX_CHAT_IMAGES = 4


def _load_attached_images(uploaded_files: list[dict]) -> list[str]:
    """Read attached image frames from disk as base64 for Ollama's ``images``.

    The bytes are transient model input, never stored in memory or episodes.
    Missing/corrupt image files are skipped rather than failing the whole turn;
    extra images beyond ``_MAX_CHAT_IMAGES`` are dropped with a warning.
    """
    import base64

    from assistant.backend.pipeline.filesystem import resolve_sandbox_path

    images: list[str] = []
    for item in uploaded_files:
        if not item.get("is_image"):
            continue
        if len(images) >= _MAX_CHAT_IMAGES:
            logger.warning("Skipping extra attached image (max %d per turn)", _MAX_CHAT_IMAGES)
            break
        path = item.get("path") or ""
        ext = (item.get("file_ext") or "").lower()
        try:
            resolved = resolve_sandbox_path(path)
            data = resolved.read_bytes()
            validate_image_bytes(ext, data)
        except Exception as exc:
            logger.warning("Could not load attached image %s: %s", path, exc)
            continue
        images.append(base64.b64encode(data).decode("ascii"))
    return images


def _build_enhanced_message(
    message: str,
    file_contents: list[dict],
    uploaded_files: list[dict],
) -> str:
    """Append a per-file summary to the user's message.

    The summary names the file's **frame_name**, which is what `read_file`
    resolves against. It deliberately does not include the numeric frame id: an
    id in the prompt is what the model echoed back to the user (see Phase 1), and
    `read_file` accepts the name, so the id earned nothing.
    """
    if not file_contents:
        return message

    summaries: list[str] = []
    for i, fc in enumerate(file_contents):
        frame_info = ""
        if fc.get("is_image"):
            summaries.append(f"Image attached: {fc['name']} ({fc['ext']})")
            continue
        if i < len(uploaded_files):
            frame_info = f' [read with: read_file(frame_name="{uploaded_files[i]["frame_name"]}")]'
        line = f"File: {fc['name']} ({fc['ext']}) - {fc['preview']}{frame_info}"
        entities = fc.get("key_entities") or []
        if entities:
            line += f" [entities: {', '.join(entities[:3])}]"
        questions = fc.get("open_questions") or []
        if questions:
            line += f" [questions: {' '.join(questions[:2])}]"
        summaries.append(line)

    joined = "\n".join(summaries)
    return f"{message}\n\n{joined}" if message else f"\n\n{joined}"


@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    orch: Orchestrator = _Depends(get_orchestrator),
    store: MemoryStore = _Depends(get_store),
    _account=_Depends(current_account),
):
    """Send a message to the assistant. Returns the response with trace info.

    Supports JSON body {user_id, message, session_id, turn_id, attached_files}.
    """
    turn_id = request.turn_id
    if turn_id:
        _prune_turn_progress()
        _turn_progress[turn_id] = {
            "stage": "queued",
            "detail": "getting started",
            "started_at": time.time(),
            "done": False,
        }
        if _account is not None:
            _turn_owners[turn_id] = _account.id

    async def progress(stage: str, detail: str) -> None:
        entry = _turn_progress.get(turn_id)
        if entry is not None:
            entry["stage"] = stage
            entry["detail"] = detail

    # Process attached files: uploaded files are referenced by frame; inline
    # text (legacy clients) is stored here. One path for both chat endpoints.
    uploaded_files, file_contents = await _process_attached_files(
        request.attached_files or [], store, request.user_id
    )
    attached_images = _load_attached_images(uploaded_files)

    # Build the enhanced message with file context
    enhanced_message = _build_enhanced_message(
        request.message, file_contents, uploaded_files
    )

    try:
        # Combine file_contents with uploaded frame info for the orchestrator
        orch_attached_files = []
        for i, fc in enumerate(file_contents):
            file_info = dict(fc)
            if i < len(uploaded_files):
                file_info["frame_id"] = uploaded_files[i]["frame_id"]
                file_info["frame_name"] = uploaded_files[i]["frame_name"]
            orch_attached_files.append(file_info)
        
        return await orch.chat(
            ChatRequest(
                user_id=request.user_id,
                message=enhanced_message,
                session_id=request.session_id,
                turn_id=request.turn_id,
                attached_files=orch_attached_files,
                images=attached_images,
                search_consent=request.search_consent,
                max_intelligence=request.max_intelligence,
            ),
            progress=progress,
        )
    finally:
        entry = _turn_progress.get(turn_id)
        if entry is not None:
            entry["done"] = True
        if turn_id:
            _turn_owners.pop(turn_id, None)


@app.post("/chat/stream")
async def chat_stream(
    request: ChatRequest,
    orch: Orchestrator = _Depends(get_orchestrator),
    store: MemoryStore = _Depends(get_store),
    _account=_Depends(current_account),
):
    """Send a message to the assistant with streaming response (SSE).

    Returns Server-Sent Events for real-time UI updates.
    """
    from fastapi.responses import StreamingResponse

    turn_id = request.turn_id
    if turn_id:
        _prune_turn_progress()
        _turn_progress[turn_id] = {
            "stage": "queued",
            "detail": "getting started",
            "started_at": time.time(),
            "done": False,
        }
        if _account is not None:
            _turn_owners[turn_id] = _account.id

    # Stage updates ride the same SSE stream (via merge_sse) so the UI gets
    # live pipeline progress without a separate status request. The queue is
    # drained by merge_sse; the /chat/status endpoint remains as a fallback.
    from assistant.backend.pipeline.streaming import StageEvent, merge_sse, serialize_event

    stage_queue: asyncio.Queue = asyncio.Queue()

    async def progress(stage: str, detail: str) -> None:
        entry = _turn_progress.get(turn_id)
        if entry is not None:
            entry["stage"] = stage
            entry["detail"] = detail
        stage_queue.put_nowait(serialize_event(StageEvent(stage, detail)))

    # Process attached files (shared path with /chat).
    uploaded_files, file_contents = await _process_attached_files(
        request.attached_files or [], store, request.user_id
    )
    attached_images = _load_attached_images(uploaded_files)

    # Build enhanced message
    enhanced_message = _build_enhanced_message(
        request.message, file_contents, uploaded_files
    )

    orch_attached_files = []
    for i, fc in enumerate(file_contents):
        file_info = dict(fc)
        if i < len(uploaded_files):
            file_info["frame_id"] = uploaded_files[i]["frame_id"]
            file_info["frame_name"] = uploaded_files[i]["frame_name"]
        orch_attached_files.append(file_info)

    # Run the turn in a background task that is NOT cancelled when the client
    # disconnects: a page refresh drops the SSE connection, but the turn keeps
    # running to completion and persists its answer, so a refresh can restore
    # status via /chat/status/{turn_id} and reload the finished tail (T3).
    # Only the streaming *to this connection* stops on disconnect.
    primary_queue: asyncio.Queue = asyncio.Queue()

    async def run_turn() -> None:
        try:
            async for event in orch.chat_stream(
                ChatRequest(
                    user_id=request.user_id,
                    message=enhanced_message,
                    session_id=request.session_id,
                    turn_id=request.turn_id,
                    attached_files=orch_attached_files,
                    images=attached_images,
                    search_consent=request.search_consent,
                    max_intelligence=request.max_intelligence,
                ),
                progress=progress,
            ):
                primary_queue.put_nowait(event)
        except asyncio.CancelledError:
            # The user pressed stop. Tell the connected client why the stream is
            # ending, then let the cancellation finish; nothing below the
            # cancellation point (finalize, extraction) runs.
            primary_queue.put_nowait(
                serialize_event(
                    StageEvent(stage="stopped", detail="stopped before an answer was produced")
                )
            )
            raise
        except Exception as exc:  # surface stream failures to a (possibly gone) client
            primary_queue.put_nowait(exc)
        finally:
            primary_queue.put_nowait(None)  # sentinel: turn finished
            entry = _turn_progress.get(turn_id)
            if entry is not None:
                entry["done"] = True

    turn_task = asyncio.create_task(run_turn())
    _background_turns.add(turn_task)
    if turn_id:
        _turn_tasks[turn_id] = turn_task
    turn_task.add_done_callback(_background_turns.discard)
    def _forget_turn(_t) -> None:
        if turn_id:
            _turn_tasks.pop(turn_id, None)
            _turn_owners.pop(turn_id, None)

    turn_task.add_done_callback(_forget_turn)

    async def primary_events():
        while True:
            item = await primary_queue.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def event_generator():
        # `merge_sse` interleaves stage events with the primary stream and, on
        # disconnect, cancels only its own drain task — not `run_turn`, which
        # keeps the turn alive and persists the answer.
        async for event in merge_sse(primary_events(), stage_queue):
            yield event

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )



@app.get("/chat/status/{turn_id}")
async def chat_status(turn_id: str, _account=_Depends(current_account)):
    """Live pipeline stage for an in-flight turn (polled by the chat UI)."""
    if _account is not None and _turn_owners.get(turn_id, _account.id) != _account.id:
        # Someone else's turn: indistinguishable from an unknown id.
        raise HTTPException(status_code=404, detail="Unknown turn_id")
    entry = _turn_progress.get(turn_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown turn_id")
    return {
        "stage": entry["stage"],
        "detail": entry["detail"],
        "elapsed_s": round(time.time() - entry["started_at"], 1),
        "done": entry["done"],
        "stopped": entry.get("stopped", False),
    }


@app.post("/chat/cancel/{turn_id}")
async def cancel_turn(turn_id: str, _account=_Depends(current_account)):
    """Stop an in-flight turn: cancel its task, so the blocking LLM call and the
    tool loop really end and no answer is finalized or extracted."""
    if _account is not None and _turn_owners.get(turn_id, _account.id) != _account.id:
        raise HTTPException(status_code=404, detail="Unknown turn_id")
    task = _turn_tasks.get(turn_id)
    if task is None or task.done():
        raise HTTPException(status_code=404, detail="Unknown turn_id")
    logger.info("turn cancelled: %s", turn_id)
    task.cancel()
    entry = _turn_progress.get(turn_id)
    if entry is not None:
        # Recorded before the task's own finally so a status poll that races the
        # cancellation still reports the honest outcome.
        entry["stopped"] = True
        entry["done"] = True
    return {"status": "stopped", "turn_id": turn_id}


@app.get("/db/size")
async def db_size(store: MemoryStore = _Depends(get_store)):
    """On-disk size of the main database file.

    Only the main file, not the WAL/SHM sidecars and not the backup directory:
    the user asked "how much disk is the brain using", and a sum over files would
    answer a different question. Read-only, additive.
    """
    path = Path(store.db_path)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Database file not found") from None
    return {"path": str(path), "bytes": size}


# Voice transcription
@app.post("/transcribe")
async def transcribe(file: UploadFile = None):
    """Transcribe an audio blob using local Whisper.

    Accepts multipart form upload with 'file' field.
    Returns {"text": "transcribed content"}.
    """
    if file is None:
        raise HTTPException(status_code=400, detail="No audio data provided")

    import tempfile
    from pathlib import Path

    from assistant.backend.pipeline.whisper import transcribe_audio

    suffix = Path(file.filename).suffix if file.filename else ".webm"
    logger.info(
        "Transcription request received: filename=%s content_type=%s",
        file.filename,
        file.content_type,
    )
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = Path(tmp.name)
    logger.info("Saved audio to %s (%d bytes)", tmp_path, len(content))

    try:
        text = await transcribe_audio(tmp_path)
        # DEBUG, not INFO, and the length rather than the words: a transcript is
        # the user's voice, and INFO logs land in the container log by default.
        logger.debug("Transcription result: %d chars", len(text))
        return {"text": text.strip()}
    except Exception as e:
        logger.error("Transcription failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Transcription failed: {e}") from e
    finally:
        tmp_path.unlink(missing_ok=True)


# Link preview
@app.get("/og-preview")
async def get_og_preview(url: str):
    """Fetch Open Graph metadata for a URL.

    Returns a PreviewCard with og:title, og:description, og:image, og:site_name.
    Results are cached in-memory for 1 hour.
    SSRF-protected: blocks private/internal hosts.
    """
    from assistant.backend.pipeline.og_preview import fetch_og_preview

    if not url:
        raise HTTPException(status_code=400, detail="url query param required")

    card = await fetch_og_preview(url)
    if card is None:
        return {"url": url, "found": False}
    return {
        "url": card.url,
        "found": True,
        "title": card.title,
        "description": card.description,
        "image": card.image,
        "site_name": card.site_name,
    }


# Search thumbnails are small; anything larger is not worth streaming through
# the backend.
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_PROXY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AssistantBot/1.0)",
    "Accept": "image/*,*/*;q=0.8",
}


def _image_proxy_headers(url: str) -> dict[str, str]:
    """Proxy headers with a same-origin Referer; some hosts hotlink-block without one."""
    headers = dict(_IMAGE_PROXY_HEADERS)
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        headers["Referer"] = f"{parts.scheme}://{parts.netloc}/"
    return headers


@app.get("/image-proxy")
async def image_proxy(url: str):
    """Fetch a remote image server-side and return it.

    Privacy: rendering search thumbnails directly would make the browser contact
    third-party hosts, leaking the user's IP. Routing through the backend keeps
    the browser talking only to localhost. SSRF-guarded by `safe_stream` (public
    hosts only, redirects revalidated) and restricted to image content-types.

    SearXNG's own image proxy lives on an internal host, so the configured
    SearXNG base URL is trusted through the guard.
    """
    trusted = [settings.search_base_url] if settings.search_base_url else None

    try:
        await assert_public_url(url, trusted_prefixes=trusted)
    except UnsafeURLError as e:
        raise HTTPException(status_code=400, detail=f"blocked url: {e}") from e

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, connect=5.0),
        follow_redirects=False,
    )
    buffer = bytearray()
    try:
        async with safe_stream(
            client, url, headers=_image_proxy_headers(url), trusted_prefixes=trusted
        ) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if not content_type.lower().startswith("image/"):
                raise HTTPException(status_code=415, detail="not an image")
            # Buffer up to cap+1 so an oversized image is a clean 413, never a
            # truncated body the browser cannot decode.
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                if len(buffer) > _MAX_IMAGE_BYTES:
                    raise HTTPException(status_code=413, detail="image too large")
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("image proxy failed for %s: %s", url, e)
        raise HTTPException(status_code=502, detail="image fetch failed") from e
    finally:
        await client.aclose()

    return Response(
        content=bytes(buffer),
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=3600"},
    )


# Users
@app.post("/users", response_model=User)
async def create_user(name: str, store: MemoryStore = _Depends(get_store)):
    """Create a new household user."""
    existing = await store.get_user_by_name(name)
    if existing:
        raise HTTPException(status_code=409, detail=f"User '{name}' already exists")
    return await store.create_user(name)


@app.get("/users", response_model=list[User])
async def list_users(store: MemoryStore = _Depends(get_store)):
    """Every household member (the brain's owner is the only one in a per-account brain)."""
    return await store.list_users()


@app.get("/users/{user_id}", response_model=User)
async def get_user(user_id: int, store: MemoryStore = _Depends(get_store)):
    """One household member. 404 when the id does not exist."""
    user = await store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


# Memory introspection
@app.get("/memory/frames", response_model=list[Frame])
async def list_frames(
    type: str | None = None,
    user_id: int | None = None,
    store: MemoryStore = _Depends(get_store),
):
    """List all frames in memory. Optionally filter by type and owner.

    ``user_id`` narrows to frames owned by that user; the frontend sends it, and
    the param was previously ignored (the filter silently did nothing).
    """
    return await store.list_frames(type=type, owner_user_id=user_id)


@app.get("/memory/frames/{frame_id}", response_model=Frame)
async def get_frame(frame_id: int, store: MemoryStore = _Depends(get_store)):
    """One frame by id. 404 when it does not exist."""
    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="Frame not found")
    return frame


@app.get("/memory/frames/{frame_id}/slots", response_model=list[Slot])
async def get_frame_slots(frame_id: int, store: MemoryStore = _Depends(get_store)):
    """Every slot on one frame, at its stored confidence."""
    return await store.get_slots_for_frame(frame_id)


@app.get("/memory/frames/by-name/{name}", response_model=Frame)
async def get_frame_by_name(name: str, store: MemoryStore = _Depends(get_store)):
    """One frame by name. 404 when no frame holds that name."""
    frame = await store.get_frame_by_name(name)
    if not frame:
        raise HTTPException(status_code=404, detail=f"No frame named '{name}'")
    return frame


@app.get("/memory/associations", response_model=list[Association])
async def list_associations(store: MemoryStore = _Depends(get_store)):
    """List all associations (edges) for the brain graph."""
    return await store.get_all_associations()


@app.get("/memory/frames/{frame_id}/associations", response_model=list[Association])
async def get_frame_associations(frame_id: int, store: MemoryStore = _Depends(get_store)):
    """Get all associations (incoming + outgoing) for a specific frame."""
    return await store.get_all_associations_for_frame(frame_id)


@app.get("/memory/conflicts", response_model=list[Conflict])
async def list_conflicts(status: str | None = None, store: MemoryStore = _Depends(get_store)):
    """Belief conflicts, optionally filtered by `status` (`pending`/`auto_resolved`)."""
    return await store.get_conflicts(status=status)


@app.post("/memory/conflicts/{conflict_id}/resolve")
async def resolve_conflict(
    conflict_id: int, value: str, store: MemoryStore = _Depends(get_store)
):
    """Manually resolve a conflict by setting the slot to a specific value."""
    slot = await store.manual_override_conflict(conflict_id, value)
    return {"status": "resolved", "slot": slot}


@app.post("/memory/frames/{frame_id}/forget")
async def forget_frame(
    frame_id: int, store: MemoryStore = _Depends(get_store)
):
    """Soft-delete a frame by setting priority to 0.

    Essential frames cannot be forgotten. Use 'list frames' to see which frames are forgotten.
    """
    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="Frame not found")
    if frame.essential:
        raise HTTPException(
            status_code=409,
            detail="Essential frames cannot be forgotten. Remove essential flag first.",
        )
    forgotten = await store.forget_frame(frame_id)
    return {"status": "forgotten", "frame": forgotten}


@app.post("/memory/slots/{slot_id}/forget")
async def forget_slot(
    slot_id: int, store: MemoryStore = _Depends(get_store)
):
    """Soft-delete a slot by setting priority to 0.

    Essential slots cannot be forgotten.
    """
    slot = await store.get_slot_by_id(slot_id)
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")
    if slot.essential:
        raise HTTPException(
            status_code=409,
            detail="Essential slots cannot be forgotten.",
        )
    forgotten = await store.forget_slot(slot_id)
    return {"status": "forgotten", "slot": forgotten}


# Topic transparency search (Brain Observatory)


class TopicMatch(BaseModel):
    frame: Frame
    slots: list[Slot]
    # Semantic similarity 0..1; None when the match came from keyword fallback
    similarity: float | None = None
    associations: list[Association] = []
    episodes: list[Episode] = []
    conflicts: list[Conflict] = []


class TopicSearchResponse(BaseModel):
    query: str
    # False when embedding failed (Ollama down) and only keyword matching ran
    semantic_search: bool
    # Handler revision, for verifying deploys of ranking changes
    backend_rev: int = 2
    matches: list[TopicMatch]
    # LLM-generated summary of the matched memories (only when ?summary=true)
    summary: str = ""


def _build_memories_text(matches: list[TopicMatch], query: str) -> str:
    """Build a readable text representation of matched memories for summarization."""
    lines = [f"Query: {query}", f"Total matches: {len(matches)}", ""]
    for i, m in enumerate(matches, 1):
        sim_str = f" (similarity: {m.similarity:.2f})" if m.similarity else ""
        lines.append(f"--- Memory {i}{sim_str} ---")
        lines.append(f"Name: {m.frame.name}")
        lines.append(f"Type: {m.frame.type}")
        if m.slots:
            lines.append("Slots:")
            for s in m.slots:
                lines.append(f"  {s.key}: {s.value}")
        if m.associations:
            assoc_descriptions = []
            for a in m.associations:
                assoc_descriptions.append(
                    f"{a.relation_type} (confidence: {a.confidence:.2f})"
                )
            lines.append(f"Relations: {', '.join(assoc_descriptions)}")
        if m.episodes:
            lines.append("Episodes (recent conversation excerpts):")
            for ep in m.episodes[:3]:
                snippet = ep.content[:200].replace("\n", " ")
                lines.append(f"  [{ep.role}]: {snippet}...")
        if m.conflicts:
            lines.append(f"Conflicts: {len(m.conflicts)} pending")
        lines.append("")
    return "\n".join(lines)


async def _summarize_memories(
    memories_text: str,
    query: str,
    llm_client: OllamaClient | None,
) -> str:
    """Use the utility LLM to summarize what the brain knows about the query."""
    if not llm_client:
        return "Summary unavailable (LLM not configured)."

    system_prompt = (
        "You are a concise memory analyst. Based on the memories below, "
        "write a 2-3 sentence summary of what the brain knows about the topic. "
        "Focus on key facts, relationships, and notable details. "
        "Use plain language, not lists. Be specific."
    )

    user_prompt = f"Memories about '{query}':\n\n{memories_text}\n\nSummary:"

    messages = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=user_prompt),
    ]

    model_to_use = llm_client.chat_model
    response = await llm_client.chat(
        messages,
        model=model_to_use,
        temperature=0.3,
        num_predict=256,
        # qwen4 defaults to high thinking when think is omitted; under a
        # 256-token cap that can truncate or empty the summary (H7 audit).
        think=False,
    )

    text = response.content.strip() if response.content.strip() else response.thinking.strip()
    return text


@app.get("/memory/search", response_model=TopicSearchResponse)
async def memory_search(
    q: str,
    limit: int = Query(default=8, ge=1, le=100),
    summary: bool = False,
    store: MemoryStore = _Depends(get_store),
):
    """Search memory for everything known about a topic.

    Semantic (embedding) search over frames, unioned with a keyword pass over
    frame names and slot keys/values. Each match carries its full slot list,
    associations, episodes that touched it, and pending conflicts — the point
    is transparency: see what the agent stored about a topic, with what
    confidence, and what it never captured.
    """
    q = q.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Empty query")

    matches: dict[int, TopicMatch] = {}
    semantic_ok = True
    try:
        llm_client: OllamaClient | None = _state.get("llm_client")
        embed_response = await llm_client.embed(q)
        results = await store.search_similar_frames(
            embedding=embed_response.embedding,
            user_id=None,  # observatory view: all users' + shared frames
            embedding_model=settings.embedding_model,
            limit=limit * 2,
            min_distance=settings.retrieval_min_distance,
        )
        # search_similar_frames returns SIMILARITY (1 - cosine distance,
        # higher = better) — clamp, don't invert.
        for frame, slots, similarity in results:
            matches[frame.id] = TopicMatch(
                frame=frame,
                slots=slots,
                similarity=max(0.0, min(1.0, similarity)),
            )
    except Exception as e:
        logger.warning("Topic semantic search unavailable (%s); keyword-only", e)
        semantic_ok = False

    # Keyword pass always runs: exact names/acronyms embeddings blur, and the
    # only signal when the embedding model is unreachable. Lexical matches are
    # blended INTO the semantic ranking (0.55 + 0.4·coverage) so an exact
    # multi-word topic hit outranks the flat ~0.5 fuzzy band instead of being
    # buried beneath it.
    scores = merge_match_scores(
        {mid: m.similarity or 0.0 for mid, m in matches.items()},
        [
            (kf.id, strength)
            for kf, strength in await store.search_frames_lexical(q, limit=limit)
        ],
    )
    for frame_id, score in scores.items():
        existing = matches.get(frame_id)
        if existing is not None and (existing.similarity or 0.0) >= score:
            continue
        frame = existing.frame if existing else await store.get_frame(frame_id)
        if frame is None:
            continue
        matches[frame_id] = TopicMatch(
            frame=frame,
            slots=await store.get_slots_for_frame(frame_id),
            similarity=score,
        )

    logger.debug(
        "Topic search (query_len=%d): %d matches after lexical blend",
        len(q), len(matches),
    )
    ranked = sorted(
        matches.values(),
        key=lambda m: (m.similarity is not None, m.similarity or 0.0),
        reverse=True,
    )[:limit]


    pending_conflicts = [
        c for c in await store.get_conflicts(status="pending") if c.frame_id
    ]
    conflicts_by_frame: dict[int, list[Conflict]] = {}
    for c in pending_conflicts:
        conflicts_by_frame.setdefault(c.frame_id, []).append(c)

    for m in ranked:
        m.associations = await store.get_all_associations_for_frame(m.frame.id)
        m.episodes = await store.get_episodes_for_frames([m.frame.id], limit=6)
        m.conflicts = conflicts_by_frame.get(m.frame.id, [])

    summary_text = ""
    if summary and ranked:
        try:
            memories_text = _build_memories_text(ranked, q)
            summary_text = await _summarize_memories(memories_text, q, _state.get("llm_client"))
        except Exception as e:
            logger.warning("Failed to generate memory summary: %s", e)

    return TopicSearchResponse(
        query=q, semantic_search=semantic_ok, backend_rev=2, matches=ranked,
        summary=summary_text
    )


# Episodes (for debugging / inspection)
@app.get("/users/{user_id}/episodes", response_model=list[Episode])
async def get_user_episodes(
    user_id: int,
    limit: int = Query(default=50, ge=1, le=500),
    store: MemoryStore = _Depends(get_store),
):
    """A user's episodes, newest first, capped by `limit` (1–500)."""
    return await store.get_episodes_for_user(user_id, limit=limit)


class SessionMessage(BaseModel):
    role: str
    content: str
    timestamp: str | None = None
    # The persisted search/media payload for a search turn, so images and video
    # thumbnails survive a reload. None for non-search turns and old rows.
    search_info: dict | None = None


@app.get("/chat/session/{session_id}/messages", response_model=list[SessionMessage])
async def get_session_messages(
    session_id: str,
    user_id: int,
    limit: int = Query(default=50, ge=1, le=500),
    store: MemoryStore = _Depends(get_store),
):
    """Conversation turns for a session, oldest first — chat UI restore.

    user_id is required and scopes the read in SQL so one household member
    cannot replay another member's session by guessing the session id. `limit`
    selects the most recent N turns and is applied in SQL, so a long-running
    session no longer transfers its entire history to render the last screenful.
    """
    episodes = await store.get_episodes_for_session(
        session_id, user_id=user_id, limit=limit
    )
    return [
        SessionMessage(
            role=e.role,
            content=e.content,
            timestamp=e.timestamp,
            search_info=json.loads(e.search_info) if e.search_info else None,
        )
        for e in episodes
    ]


def _safe_download_name(name: str) -> str:
    """A filename-safe version of a conversation title.

    Readable, but with path separators, quotes and control characters replaced --
    the value goes inside a Content-Disposition header and onto the user's disk.
    Bounded so a long first message does not make an absurd filename.
    """
    import re

    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", (name or "").strip())
    safe = re.sub(r"\s+", " ", safe).strip(" ._")
    return safe[:60] or "conversation"


@app.get("/chat/session/{session_id}/download")
async def download_conversation(
    session_id: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Export a whole conversation as a plain-text transcript (attachment).

    Owner-scoped: a session id is not a capability, so the read is scoped by
    user_id in SQL, as `get_session_messages` is. The *whole* conversation, not
    the UI's tail -- an export is for re-use elsewhere.
    """
    from assistant.backend.pipeline.transcript import format_transcript
    from assistant.backend.timeutil import current_datetime_str

    episodes = await store.get_episodes_for_session(session_id, user_id=user_id)
    if not episodes:
        raise HTTPException(status_code=404, detail="Conversation not found")

    title = await store.get_session_title(session_id, user_id)
    if not title:
        first_user = next(
            (e.content for e in episodes if e.role == "user" and e.content), None
        )
        title = (first_user or "Conversation")[:60]

    text = format_transcript(episodes, title=title, exported_at=current_datetime_str())
    filename = _safe_download_name(title) + ".txt"
    return Response(
        text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# DB backup / restore (CLI container cannot access the DB file directly)
@app.post("/db/backup")
async def db_backup(store: MemoryStore = _Depends(get_store)):
    """Create a backup of the SQLite DB in the data volume.

    Returns the backup filename. The file lives in /app/data/ inside the
    backend container (the assistant-data volume). To retrieve it, the user
    can `docker cp` it out, or mount the data dir to the host.
    """
    db_path = Path(store.db_path)
    if not db_path.exists():
        raise HTTPException(status_code=500, detail=f"DB not found at {db_path}")

    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    backup_name = f"backup-{timestamp}.db"
    backup_path = db_path.parent / backup_name

    def _copy() -> None:
        src = connect(str(db_path), key=store.key)
        dst = connect(str(backup_path), key=store.key)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()

    # SQLite's backup API is blocking. A large brain would otherwise freeze the
    # event loop -- and every in-flight request with it -- for the whole copy.
    await asyncio.to_thread(_copy)

    return {
        "status": "ok",
        "backup_filename": backup_name,
        "backup_path": str(backup_path),
        "db_size_bytes": db_path.stat().st_size,
        "backup_size_bytes": backup_path.stat().st_size,
    }


@app.post("/db/restore")
async def db_restore(backup_filename: str, store: MemoryStore = _Depends(get_store)):
    """Restore the SQLite DB from a backup file in the data volume.

    WARNING: This overwrites the current DB. The backend should be stopped
    first (or accept that in-flight requests may fail).
    """
    db_path = Path(store.db_path)
    data_dir = db_path.parent.resolve()
    backup_path = (data_dir / backup_filename).resolve()

    # Safety check: refuse to restore a file that's not in the data dir
    try:
        backup_path.relative_to(data_dir)
    except ValueError as _err:
        raise HTTPException(
            status_code=400, detail="Backup path is outside the data directory"
        ) from _err

    if not backup_path.exists():
        raise HTTPException(status_code=404, detail=f"Backup not found: {backup_filename}")

    # Copy through SQLite's backup API rather than overwriting the file. Replacing
    # the file leaves the write-ahead log of the replaced database behind, and
    # SQLite replays that log over the file that took its place — so the restore
    # silently undoes itself and the restored database will not even open. Going
    # through SQLite also gets the locking and the encryption context right, and
    # leaves open connections seeing the restored contents immediately.
    def _restore() -> None:
        src = connect(str(backup_path), key=store.key)
        dst = connect(str(db_path), key=store.key)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()

    try:
        await asyncio.to_thread(_restore)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Restore failed: {exc}") from exc

    return {
        "status": "ok",
        "restored_from": backup_filename,
        "db_path": str(db_path),
    }


@app.get("/db/backups")
async def list_backups(store: MemoryStore = _Depends(get_store)):
    """List available backup files in the data volume."""
    db_path = Path(store.db_path)
    data_dir = db_path.parent
    backups = []
    for f in sorted(data_dir.glob("backup-*.db")):
        backups.append({
            "filename": f.name,
            "size_bytes": f.stat().st_size,
            "created_at": datetime.fromtimestamp(f.stat().st_mtime, tz=UTC).isoformat(),
        })
    return {"backups": backups}


# Feedback


class FeedbackKind(str, Enum):
    positive = "positive"
    negative = "negative"
    correction = "correction"


class FeedbackRequest(BaseModel):
    episode_id: str | None = None
    message_id: str
    kind: FeedbackKind
    comment: str | None = None


class FeedbackResponse(BaseModel):
    status: str
    feedback: Feedback
    slots_updated: int = 0


@app.post("/feedback", response_model=FeedbackResponse)
async def submit_feedback(
    request: FeedbackRequest, store: MemoryStore = _Depends(get_store)
):
    """Submit feedback (reaction or correction) for an assistant message.

    - positive: boosts confidence of touched frames/slots
    - negative: lowers confidence of touched frames/slots
    - correction: records the correction text; apply it via POST /correction,
      which routes through the LLM correction pipeline
    """
    valid_kinds = {k.value for k in FeedbackKind}
    if request.kind.value not in valid_kinds:  # pragma: no cover - enum enforces it
        raise HTTPException(status_code=400, detail=f"kind must be one of {valid_kinds}")

    feedback = await store.create_feedback(
        episode_id=request.episode_id,
        message_id=request.message_id,
        kind=request.kind.value,
        comment=request.comment,
    )

    slots_updated = 0
    if request.kind is FeedbackKind.positive:
        slots_updated = await store.apply_positive_feedback(request.episode_id)
    elif request.kind is FeedbackKind.negative:
        slots_updated = await store.apply_negative_feedback(request.episode_id)

    # Be honest about what happened. This handler previously reported
    # {"status":"ok"} unconditionally, so a reaction that updated zero
    # confidences -- which is what every reaction did, because the UI sent a
    # null episode id -- was indistinguishable from a successful one. The
    # feedback row is still recorded either way (it is the audit trail), but the
    # caller can now tell that reinforcement did not happen.
    if request.kind is FeedbackKind.positive or request.kind is FeedbackKind.negative:
        if slots_updated == 0:
            logger.warning(
                "Feedback recorded but no confidences changed: kind=%s message_id=%s "
                "episode_id=%r. The session id may be missing, or no turn in it "
                "touched memory.",
                request.kind.value, request.message_id, request.episode_id,
            )
            return FeedbackResponse(
                status="recorded_no_memory_touched",
                feedback=feedback,
                slots_updated=0,
            )

    return FeedbackResponse(
        status="ok",
        feedback=feedback,
        slots_updated=slots_updated,
    )


class CorrectionRequest(BaseModel):
    message_id: str
    episode_id: str | None = None
    correction_text: str


class CorrectionResponse(BaseModel):
    status: str
    slots_corrected: int = 0
    frame_name: str | None = None
    slot_key: str | None = None
    new_value: str | None = None
    conflict: bool = False
    validation_summary: str | None = None


@app.post("/correction", response_model=CorrectionResponse)
async def submit_correction(
    request: CorrectionRequest,
    store: MemoryStore = _Depends(get_store),
):
    """Submit a natural-language correction.

    Routes through the LLM-based correction pipeline:
    1. extract_correction — parse {frame_name, slot_key, new_value} from free text
    2. validate_correction — optionally corroborate with web search
    3. apply_correction — upsert the slot with high reliability

    The user's raw correction text is stored as a feedback record for audit.
    """
    correction_text = request.correction_text.strip()
    if not correction_text:
        raise HTTPException(status_code=400, detail="correction_text is required")

    llm_client: OllamaClient = _state["llm_client"]
    search_tool: WebSearchTool = _state["search_tool"]

    source_episode_id = None
    if request.episode_id:
        # `limit=1`: only the latest turn is ever used. This endpoint has no
        # user_id in its request shape, so it stays unscoped; the read is at
        # least bounded. Owner-scoping it needs an API change (tracked in the
        # plan) rather than a silent behaviour change here.
        episodes = await store.get_episodes_for_session(request.episode_id, limit=1)
        if episodes:
            source_episode_id = episodes[-1].id

    await store.create_feedback(
        episode_id=request.episode_id,
        message_id=request.message_id,
        kind="correction",
        comment=correction_text,
    )

    correction: CorrectionResult | None = await extract_correction(
        correction_text, llm_client
    )

    if not correction or not correction.frame_name:
        return CorrectionResponse(
            status="Could not understand correction. Try rephrasing.",
            slots_corrected=0,
        )

    validation_summary = None
    conflict = False

    if correction and correction.slot_key and correction.new_value:
        # Route before reading the current value or validating: the subject decides
        # the frame, so the lookup must use the routed frame, not the model's.
        from assistant.backend.pipeline.extractor import route_correction

        correction = route_correction(correction)

        frame = await store.get_frame_by_name(correction.frame_name)
        current_value = None
        if frame:
            slot = await store.get_slot(frame.id, correction.slot_key)
            if slot:
                current_value = slot.value

        if search_tool and search_tool.enabled:
            validation = await validate_correction(
                correction, current_value, store, search_tool, llm_client
            )
            validation_summary = validation.summary
            if validation.contradicted:
                return CorrectionResponse(
                    status="Correction contradicted by web search. Not applied.",
                    slots_corrected=0,
                    validation_summary=validation_summary,
                )

        result = await apply_correction(
            correction,
            store,
            source_episode_id,
            embed_fn=llm_client.embed_one,
            embedding_model=llm_client.embedding_model,
        )
        slots_corrected = result.get("slots_corrected", 0)
        conflict = result.get("conflict", False)

        # Generate model-based response instead of hardcoded string
        if slots_corrected > 0:
            prompt = (
                f"User submitted a correction: '{correction_text}'. "
                f"The value for {correction.frame_name}.{correction.slot_key} "
                f"has been updated to '{correction.new_value}'. "
                "Generate a natural, concise acknowledgment response. "
                "Do not use templates like 'Got it — I've updated...'."
            )
        else:
            prompt = (
                "User submitted a correction that was applied but resulted in no changes. "
                "Generate a helpful, natural acknowledgment response."
            )
        
        # Use model to generate response
        try:
            resp = await llm_client.chat(
                [ChatMessage(role="user", content=prompt)],
                model=llm_client.chat_model,
                temperature=0.7,
                think=False,
            )
            frame_slot = f"{correction.frame_name}.{correction.slot_key}"
            base_msg = f"Updated {frame_slot} to '{correction.new_value}'."
            fallback_msg = "Correction applied but no slots were updated."
            conversational_status = resp.content or (
                base_msg if slots_corrected > 0 else fallback_msg
            )
        except Exception:
            # Fallback to simple natural-language prompt-based response
            try:
                fallback_prompt = (
                    "Generate a concise, helpful acknowledgment for a correction that was applied. "
                    "Do not use phrases like 'Got it — I've updated...' or any template patterns."
                )
                fallback_resp = await llm_client.chat(
                    [ChatMessage(role="user", content=fallback_prompt)],
                    model=llm_client.chat_model,
                    temperature=0.7,
                    think=False,
                )
                frame_slot = f"{correction.frame_name}.{correction.slot_key}"
                base_msg = f"Updated {frame_slot} to '{correction.new_value}'."
                fallback_msg = "Correction applied but no slots were updated."
                conversational_status = fallback_resp.content or (
                    base_msg if slots_corrected > 0 else fallback_msg
                )
            except Exception:
                # Final absolute fallback (this should be extremely rare)
                conversational_status = (
                    f"Got it — updated {correction.frame_name}.{correction.slot_key} "
                    f"'{correction.new_value}'."
                    if slots_corrected > 0
                    else "Correction applied but no slots were updated."
                )
        if conflict:
            conversational_status += " (Auto-resolved a conflict.)"

        return CorrectionResponse(
            status=conversational_status,
            slots_corrected=slots_corrected,
            frame_name=correction.frame_name,
            slot_key=correction.slot_key,
            new_value=correction.new_value,
            conflict=conflict,
            validation_summary=validation_summary,
        )

    return CorrectionResponse(
        status="Correction parsed but missing required fields.",
        slots_corrected=0,
    )


# Alerts (Learning Monitor)

class AlertResponse(BaseModel):
    id: int
    user_id: int | None = None
    type: str
    title: str
    message: str
    source_episode_id: int | None = None
    severity: str
    created_at: str | None = None


class AlertsListResponse(BaseModel):
    alerts: list[AlertResponse]
    unread_count: int


@app.get("/alerts", response_model=AlertsListResponse)
async def get_alerts(
    user_id: int,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=500),
    store: MemoryStore = _Depends(get_store),
):
    """Get alerts for a user (learning monitor)."""
    alerts = await store.get_alerts(user_id=user_id, unread_only=unread_only, limit=limit)
    unread_count = await store.get_unread_alert_count(user_id)
    return AlertsListResponse(
        alerts=[AlertResponse(**alert.model_dump()) for alert in alerts],
        unread_count=unread_count,
    )


@app.post("/alerts/{alert_id}/read")
async def mark_alert_read(
    alert_id: int,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Resolve an alert.

    Kept under its old name and route because the UI uses them, but this now
    performs the real transition: `status = resolved`. There is no "seen but open"
    state — an alert the user looked at and did not answer is still a thing the
    agent is waiting on. See assistant/AGENTS.md, "The presence rule".
    """
    success = await store.mark_alert_read(alert_id, user_id)
    if not success:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"status": "ok", "alert_id": alert_id}


@app.post("/alerts/{alert_id}/acknowledge")
async def acknowledge_alert(
    alert_id: int,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Close an alert the user has received and has nothing to add to.

    The one-click exit. It records `resolved_by = acknowledged` and writes no
    episode — an acknowledgement contains no user content, so manufacturing a turn
    from it would be inventing memory. It also starts no conversation, so the
    "no thread per alert" rule holds.

    Named apart from `/read` so the *reason* a thing closed is a property of the
    route called, not a guess made later.
    """
    success = await store.acknowledge_alert(alert_id, user_id)
    if not success:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"status": "ok", "alert_id": alert_id}


@app.post("/alerts/{alert_id}/reopen")
async def reopen_alert(
    alert_id: int,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Put an acknowledged alert back in the open set.

    The undo for a single click. One-click close with no way back is how a
    triage surface loses trust in one mistap, so this is not optional decoration.
    """
    success = await store.reopen_alert(alert_id, user_id)
    if not success:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"status": "ok", "alert_id": alert_id}


@app.post("/alerts/{alert_id}/open")
async def open_alert_conversation(
    alert_id: int,
    user_id: int,
    session_id: str | None = None,
    store: MemoryStore = _Depends(get_store),
):
    """Attach an alert to a conversation so it can be resolved there.

    `session_id` is the selector's answer: resolve this in a conversation the user
    already has. Omit it and the alert falls back to its own thread, which exists
    only so the operation is idempotent — the default path is an existing
    conversation, because a thread per alert fills the list with one-off threads.

    On an empty session the alert is written as the opening assistant message; on one
    with history, no message is written and the alert is simply linked, so it closes
    when the user replies.
    """
    if session_id:
        try:
            opened_session, episode_id = await store.attach_alert_to_conversation(
                alert_id, user_id, session_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    else:
        try:
            opened_session, episode_id = await store.open_alert_conversation(
                alert_id, user_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "status": "ok",
        "alert_id": alert_id,
        "session_id": opened_session,
        "episode_id": episode_id,
        "seeded": episode_id is not None,
    }


@app.get("/alerts/{alert_id}/conversations")
async def alert_conversation_options(
    alert_id: int,
    user_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    store: MemoryStore = _Depends(get_store),
):
    """Conversations an alert could be resolved in, for the selector.

    Most-recent-first, because the conversation the user is most likely to mean is
    the one they were last in. Excludes sessions that are themselves alert threads —
    offering "resolve this alert in another alert's thread" is not a choice, it is a
    way to entangle two questions.
    """
    frame = await store.get_frame(alert_id)
    if frame is None or frame.type != "alert":
        raise HTTPException(status_code=404, detail="Alert not found")

    sessions = await store.get_sessions_for_user(user_id)
    options = [
        s for s in sessions
        if not str(s.get("id", "")).startswith("conv_alert_")
    ]
    options = options[:limit]
    return {
        "alert_id": alert_id,
        "conversations": [
            {
                "session_id": s.get("id"),
                "name": s.get("last_message") or "Untitled",
                "last_activity": s.get("last_activity"),
                "message_count": s.get("episode_count") or 0,
            }
            for s in options
        ],
    }


@app.post("/alerts/read-all")
async def mark_all_alerts_read(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Mark all alerts as read for a user."""
    count = await store.mark_all_alerts_read(user_id)
    return {"status": "ok", "marked_read": count}


class ScheduledTaskResponse(BaseModel):
    id: int
    name: str
    description: str
    schedule_cron: str
    prompt: str
    enabled: bool
    # Run this task on the MAX tier. A task is where a bigger model costs nothing:
    # nobody is waiting on the daily tick, so a 27B run at 09:00 is free.
    use_max: bool = False
    last_run: str | None
    next_run: str | None
    last_result_summary: str | None
    source_type: str | None
    created_at: str | None


def _task_response(t: dict) -> ScheduledTaskResponse:
    """One task as the API reports it. `prompt` is the script the run executes."""
    return ScheduledTaskResponse(
        id=t["id"],
        name=t["name"],
        description=t.get("description", ""),
        schedule_cron=t.get("schedule_cron", ""),
        prompt=t.get("prompt", ""),
        enabled=bool(t["enabled"]),
        use_max=bool(t.get("use_max", 0)),
        last_run=t.get("last_run"),
        next_run=t.get("next_run"),
        last_result_summary=t.get("last_result_summary"),
        source_type=t.get("source_type"),
        created_at=t.get("created_at"),
    )


async def _owned_task(store: MemoryStore, task_id: int, user_id: int) -> dict:
    """The caller's task, or 404.

    Someone else's task is *not found* rather than forbidden: the id is not a secret,
    and a 403 would confirm it exists. Every task endpoint resolves through here,
    because two of them used to take no `user_id` at all and would read or delete
    another account's task without noticing.
    """
    tasks = await store.get_scheduled_tasks(owner_user_id=user_id)
    task = next((t for t in tasks if t["id"] == task_id), None)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


class ScheduledTaskCreate(BaseModel):
    """What a task can be created with.

    `frequency` is deliberately absent: a task made here is a standing daily task, and
    `once` stays a chat thing. `extra="forbid"` so a client that sends one is told.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    prompt: str


class ImprovePromptRequest(BaseModel):
    """A standing task prompt to critique and rewrite (P3 · T1)."""

    model_config = ConfigDict(extra="forbid")

    prompt: str


class ScheduledTaskPatch(BaseModel):
    """What the page may change: the prompt (an edit), `enabled` (a state action)
    and `use_max` (which model the run uses).

    Nothing else is writable from the UI — `name` is the task's identity and
    `frequency` is a scheduling decision, and both stay conversational. `extra` is
    forbidden so the contract cannot widen by accident.
    """

    model_config = ConfigDict(extra="forbid")

    prompt: str | None = None
    enabled: bool | None = None
    use_max: bool | None = None

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "ScheduledTaskPatch":
        if self.prompt is None and self.enabled is None and self.use_max is None:
            raise ValueError("provide prompt, enabled or use_max")
        return self


@app.get("/tasks/list", response_model=list[ScheduledTaskResponse])
async def list_tasks(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """List the caller's scheduled tasks.

    **Not `GET /tasks`.** `/tasks` is the SPA's page route, and the backend serves the
    SPA for any path it has no *exact* route for (`spa_catch_all`). An API handler at
    the bare page path therefore wins and the page returns JSON — which is exactly what
    happened. Every task route lives under `/tasks/`, so `/tasks` itself falls through
    to the SPA. See `docs/DEPLOYMENT_MODES.md`, "Page routes and API paths".

    `user_id` is required. It used to default to `None`, which meant "return every task
    in the install, system ones included" — an admin view reachable by leaving a query
    parameter off.
    """
    tasks = await store.get_scheduled_tasks(owner_user_id=user_id)
    return [_task_response(t) for t in tasks]


@app.post("/tasks/create", response_model=ScheduledTaskResponse)
async def create_task(
    body: ScheduledTaskCreate,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Create a task, or update the one already carrying this name.

    `/tasks/create` rather than `POST /tasks` for the same reason the list route moved:
    one rule for every route under this prefix, so nobody has to remember which bare
    paths are safe. (A `POST` cannot be mistaken for a page navigation, but the dev
    Caddy matcher matches by path alone, so a bare `POST /tasks` would be routed to the
    SPA.)

    The same store method chat uses, so a task made here is visible to "list my
    scheduled tasks" and vice versa. `upsert_scheduled_task` is owner-scoped, so this
    cannot touch another account's task of the same name, and a name freed by a delete
    can be used again.
    """
    name = body.name.strip()
    prompt = body.prompt.strip()
    if not name or not prompt:
        raise HTTPException(status_code=422, detail="name and prompt must not be empty")

    await store.upsert_scheduled_task(
        name=name,
        description="",
        schedule_cron="daily",
        prompt=prompt,
        enabled=True,
        owner_user_id=user_id,
    )
    tasks = await store.get_scheduled_tasks(owner_user_id=user_id)
    created = next((t for t in tasks if t["name"] == name), None)
    if created is None:  # pragma: no cover — the upsert just wrote it
        raise HTTPException(status_code=500, detail="task missing after write")
    return _task_response(created)


@app.post("/tasks/improve-prompt")
async def improve_prompt(
    body: "ImprovePromptRequest",
    orch: Orchestrator = _Depends(get_orchestrator),
):
    """Critique and rewrite a standing task prompt (P3 · T1).

    The utility model, off the chat hot path. A malformed model answer is a 502
    the UI can show, never an empty suggestion that looks like a real one.
    """
    if not body.prompt.strip():
        raise HTTPException(status_code=422, detail="A prompt is required.")
    from assistant.backend.pipeline.prompt_critic import improve_task_prompt

    try:
        result = await improve_task_prompt(orch.llm_client, body.prompt)
    except Exception as exc:
        logger.warning("Could not improve task prompt: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Could not suggest an improvement. Try again.",
        ) from exc
    return result


@app.patch("/tasks/{task_id}", response_model=ScheduledTaskResponse)
async def update_task(
    task_id: int,
    body: ScheduledTaskPatch,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Change a task's prompt, pause/resume it, or pick its model tier.

    `upsert_scheduled_task` writes a task whole, so this reads the row and re-writes it
    with the change applied — the same read-then-write chat does, and safe because the
    page is the only writer.
    """
    task = await _owned_task(store, task_id, user_id)

    prompt = task.get("prompt", "") if body.prompt is None else body.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=422, detail="prompt must not be empty")
    enabled = bool(task["enabled"]) if body.enabled is None else body.enabled
    use_max = bool(task.get("use_max", 0)) if body.use_max is None else body.use_max

    await store.upsert_scheduled_task(
        name=task["name"],
        description=task.get("description", ""),
        schedule_cron=task.get("schedule_cron", "daily"),
        prompt=prompt,
        enabled=enabled,
        owner_user_id=user_id,
    )
    # `use_max` has no frame column: the task's authoritative store is its slots, the
    # same place `prompt` and `enabled` live.
    await store.upsert_scheduled_task_slot(
        task_id, "use_max", "true" if use_max else "false"
    )
    return _task_response(await _owned_task(store, task_id, user_id))


@app.delete("/tasks/{task_id}")
async def delete_task(
    task_id: int,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Soft-delete one of the caller's tasks.

    The ownership check is the fix: this endpoint took no `user_id` at all, so any
    caller could soft-delete any task frame — another household member's, or a system
    one.
    """
    await _owned_task(store, task_id, user_id)
    await store.delete_scheduled_task(task_id)
    return {"status": "ok"}


@app.post("/tasks/run-due")
async def run_due_tasks(
    store: MemoryStore = _Depends(get_store),
):
    """Trigger execution of all due scheduled tasks.

    Returns immediately. The scheduler loop does the work, so a full daily list
    -- eleven tasks through the LLM -- no longer runs inside the request and no
    longer outlives Caddy's 300s response_header_timeout. Before this the endpoint
    executed every task serially and returned 504 at 300s while the tasks
    completed anyway, which made the response misleading in both directions.

    This is the same execution path as the automatic tick: `_execute_task`
    records last_run/next_run, the daily-run frame, the output episode and any
    agent alert. There is no second implementation to drift.
    """
    from assistant.backend.scheduler.runner import wake_scheduler

    due = await store.get_due_scheduled_tasks()
    if not due:
        return {
            "status": "nothing_due",
            "tasks_queued": [],
            "message": "No due tasks found",
        }

    names = [t["name"] for t in due]
    if not wake_scheduler():
        # The loop is off (SCHEDULER_ENABLED=false) or not yet started. Say so
        # rather than reporting a hand-off that will not happen.
        return {
            "status": "scheduler_not_running",
            "tasks_queued": [],
            "tasks_due": names,
            "message": (
                f"{len(names)} task(s) are due but the scheduler loop is not "
                "running, so nothing was queued. Set SCHEDULER_ENABLED=true or "
                "use POST /tasks/run-now/{task_name} to run one directly."
            ),
        }

    logger.info("Manual run requested: %d due task(s) queued", len(names))
    return {
        "status": "queued",
        "tasks_queued": names,
        "message": (
            f"{len(names)} task(s) queued; the scheduler loop will run them "
            "shortly. Results land as episodes and alerts."
        ),
    }


@app.post("/tasks/run-now/{task_name}")
async def run_task_now(
    task_name: str,
    user_id: int,
    orchestrator: Orchestrator = _Depends(get_orchestrator),
    store: MemoryStore = _Depends(get_store),
):
    """Run a specific scheduled task by name immediately (run_now).
    
    Creates alerts for task completion/failure.
    """
    tasks = await store.get_scheduled_tasks(owner_user_id=user_id)
    task = next((t for t in tasks if t["name"] == task_name), None)
    
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_name}' not found")
    
    task_prompt = task.get("prompt", "")
    frame_id = task["id"]
    owner_user_id = task.get("owner_user_id") or user_id
    
    if not task_prompt:
        return {
            "name": task_name,
            "success": False,
            "result_summary": "Task has no prompt",
        }
    
    from assistant.backend.scheduler import execute_and_record_task
    success, result = await execute_and_record_task(
        store=store,
        orchestrator=orchestrator,
        task_frame_id=frame_id,
        task_name=task_name,
        task_prompt=task_prompt,
        owner_user_id=owner_user_id,
        email_notify=False,
    )
    
    summary = result[:2000] if result else ""
    return {
        "name": task_name,
        "success": success,
        "result_summary": summary,
    }


@app.get("/users/{user_id}/sessions", response_model=list[dict])
async def list_user_sessions(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """List all conversation sessions for a user.

    Each session has a name (first user message or a given title),
    a creation timestamp, and episode count.
    """
    sessions = await store.get_sessions_for_user(user_id)
    return Response(
        content=json.dumps(sessions),
        media_type="application/json",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
    )


@app.post("/conversations/new", response_model=dict)
async def new_conversation(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Create a new conversation session for a user.

    Returns the new session_id. The user can then send messages with
    this session_id, and episodes will be stored under this session.
    """
    import uuid
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    # Verify user exists
    user = await store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # Create session record
    await store.create_session(session_id, user_id)
    return {"session_id": session_id, "message": "New conversation created"}


# Serve root-level assets (trash.svg, favicon.ico, favicon.svg) for direct access

@app.get("/trash.svg")
async def trash_svg():
    """The delete icon. Static assets are served here rather than through the SPA."""
    return FileResponse(str(Path(__file__).parent / "static" / "trash.svg"))

@app.get("/favicon.ico")
async def favicon_ico():
    """The favicon. Browsers ask for `.ico`, so that request is answered with the SVG."""
    return FileResponse(str(Path(__file__).parent / "static" / "favicon.svg"))

@app.get("/favicon.svg")
async def favicon_svg():
    """The favicon."""
    return FileResponse(str(Path(__file__).parent / "static" / "favicon.svg"))
@app.get("/conversations/{session_id}/details", response_model=dict)
async def conversation_details(
    session_id: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Get details for a conversation session.

    Includes episode count, first message, and whether the session
    has any stored facts/frames.
    """
    episodes = await store.get_episodes_for_session(session_id, user_id=user_id)
    user_episodes = episodes
    
    # Get first user message
    first_msg = None
    for ep in user_episodes:
        if ep.role == "user" and ep.content:
            first_msg = ep.content[:80]
            break
    
    # Check if session has contributed any frames/slots
    # by looking at frames that were touched by this session
    # (we check if any frame has this session's episodes in frame_ids)
    frame_count = 0  # Placeholder - would need more complex query
    
    return {
        "session_id": session_id,
        "episode_count": len(user_episodes),
        "first_message": first_msg,
        "frame_contributions": frame_count,
    }


class SummarizeRequest(BaseModel):
    session_id: str


class SummarizeResponse(BaseModel):
    status: str
    session_id: str
    summary: str | None = None
    key_entities: list[str] | None = None
    open_questions: list[str] | None = None
    turn_count: int | None = None
    total_turns: int | None = None
    summarized_through_episode_id: int | None = None
    created: bool | None = None
    detail: str | None = None


class ConversationTitleUpdate(BaseModel):
    user_id: int
    title: str


@app.post("/summarize", response_model=SummarizeResponse)
async def summarize_session(
    request: SummarizeRequest,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """User-initiated summarization of a conversation session.

    Triggers the summarizer to compress the conversation episodes
    into a structured summary frame. Useful for manually triggering
    summarization or after significant conversation changes.

    Returns the summary result including entities and open questions.
    """
    from assistant.backend.scheduler.summarizer import Summarizer

    llm_client: OllamaClient = _state["llm_client"]

    # The summarizer filters episodes by owner, so the caller must say who it is
    # asking for. This read `user_id=1` as "the first/primary user" — an account
    # that need not exist, and not necessarily the one the session belongs to.
    summarizer = Summarizer(store=store, llm_client=llm_client)

    result = await summarizer.summarize_session(
        session_id=request.session_id,
        user_id=user_id,
    )

    if result is None:
        return SummarizeResponse(
            status="skipped",
            session_id=request.session_id,
            detail="Session has insufficient turns or doesn't exist",
        )

    return SummarizeResponse(
        status="ok",
        session_id=request.session_id,
        summary=result.summary,
        key_entities=result.key_entities,
        open_questions=result.open_questions,
        turn_count=result.turn_count,
        total_turns=result.total_turns,
        summarized_through_episode_id=result.summarized_through_episode_id,
        created=result.created,
    )


@app.get("/chat/session/{session_id}/summary")
async def get_session_summary(
    session_id: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """The stored summary of a conversation, if one exists.

    Read-only: it never re-summarizes, so it costs no model call. Owner-scoped:
    `user_id` is required and the summary frame is checked against it, so one
    household member cannot read another's summary by guessing a session id --
    the same rule `/chat/session/{id}/messages` follows. Transparency, so the
    user can see what the agent compressed about a thread.
    """
    slots = await store.get_conversation_summary_slots(session_id, user_id)
    if not slots:
        return {"session_id": session_id, "summary": None}
    try:
        watermark = int(slots.get("summarized_through_episode_id", ""))
    except (TypeError, ValueError):
        watermark = None
    total_episodes, unsummarized = await store.get_session_episode_counts(
        session_id,
        user_id=user_id,
        after_episode_id=watermark if watermark is not None else 0,
    )
    return {
        "session_id": session_id,
        "summary": slots.get("summary"),
        "key_entities": slots.get("key_entities"),
        "open_questions": slots.get("open_questions"),
        "turn_count": slots.get("turn_count"),
        "total_turns": total_episodes,
        "summarized_through_episode_id": watermark,
        "unsummarized_turns": unsummarized,
        "stale": unsummarized > 0,
        "date_start": slots.get("date_start"),
        "date_end": slots.get("date_end"),
    }


@app.patch("/conversations/{session_id}/title")
async def update_conversation_title(
    session_id: str,
    body: ConversationTitleUpdate,
    store: MemoryStore = _Depends(get_store),
):
    """Update conversation title."""
    await store.update_session_title(session_id, body.user_id, body.title)
    return {"session_id": session_id, "title": body.title}


@app.delete("/conversations/{session_id}")
async def delete_conversation(
    session_id: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Delete a conversation session and its episodes (soft delete)."""
    deleted = await store.delete_session(session_id, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"status": "ok", "session_id": session_id}


@app.get("/conversations/trash", response_model=list[dict])
async def list_deleted_conversations(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """List all soft-deleted conversations for a user (trash can view)."""
    sessions = await store.get_deleted_sessions_for_user(user_id)
    return sessions


@app.post("/conversations/{session_id}/restore")
async def restore_conversation(
    session_id: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Restore a soft-deleted conversation."""
    restored = await store.restore_session(session_id, user_id)
    if not restored:
        raise HTTPException(status_code=404, detail="Conversation not found or not deleted")
    return {"status": "ok", "session_id": session_id}


async def upload_file_to_memory(
    filename: str,
    content: bytes,
    ext: str,
    store: MemoryStore,
    user_id: int,
    *,
    folder: str = "",
) -> dict:
    """Upload a file to memory and disk. Returns file metadata and frame info.

    Writes the bytes, then delegates to ``apply_file_to_memory`` — the same memory
    step the agent's ``write_file`` tool uses, so an upload and an agent-authored
    file of identical content produce identical memory (regression:
    assistant/experiments/file_write_parity/).
    """
    import re

    from assistant.backend.pipeline.file_names import file_frame_name
    from assistant.backend.pipeline.files import apply_file_to_memory
    from assistant.backend.pipeline.filesystem import (
        normalize_sandbox_relative,
        resolve_sandbox_path,
        validate_path_safety,
        write_sandbox_bytes,
    )

    if ext in IMAGE_UPLOAD_EXTS:
        validate_image_bytes(ext, content)

    # Preserve the uploaded file's own name on disk — no timestamp rewrite.
    # Sanitize only filesystem-unsafe characters; same-name re-uploads overwrite
    # the same single copy and merge at the frame level. Write through the one
    # sandbox writer so the active account's root (not hardcoded /app/data) and
    # its traversal/symlink checks apply.
    folder = normalize_sandbox_relative(folder, allow_root=True)
    if folder:
        target = resolve_sandbox_path(folder)
        validate_path_safety(target)
        if not target.is_dir():
            raise FileNotFoundError(f"Folder not found: {folder}")
    display_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    original_base = display_name.rsplit(".", 1)[0] if "." in display_name else display_name
    sanitized_base = re.sub(r'[^a-zA-Z0-9_.-]', '_', original_base)[:100]
    filename_on_disk = f"{sanitized_base}.{ext}"
    safe_filename = f"{folder}/{filename_on_disk}" if folder else filename_on_disk
    write_sandbox_bytes(safe_filename, content, overwrite=True)

    result = await apply_file_to_memory(
        store,
        frame_name=file_frame_name(safe_filename),
        safe_filename=safe_filename,
        ext=ext,
        content_bytes=content,
        user_id=user_id,
        source_type="file_upload",
        source_reliability=0.7,
        display_name=display_name,
    )
    return {**result, "path": safe_filename}



@app.post("/files/upload", response_model=dict)
async def upload_file(
    user_id: int,
    file: UploadFile = File(...),
    path: str = "",
    store: MemoryStore = _Depends(get_store),
):
    """Upload and process a file into a sandbox folder.

    ``path`` is the destination folder (empty = sandbox root); it must already
    exist. Supported formats come from SUPPORTED_UPLOAD_EXTS plus local vision
    images (IMAGE_UPLOAD_EXTS: png/jpg/jpeg/webp), mirrored by the frontend.
    Legacy .doc/.ppt are rejected — re-save as .docx/.pdf. Returns file metadata,
    extracted content and relative path.
    """
    # Validate file type
    filename = file.filename or "unknown"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    allowed_types = SUPPORTED_UPLOAD_EXTS | IMAGE_UPLOAD_EXTS

    if ext not in allowed_types:
        # Derive the message from the list so it cannot drift from the rule.
        allowed = ", ".join(f".{e}" for e in sorted(allowed_types))
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported file type: .{ext}. Allowed: {allowed}. "
                "For legacy .doc/.ppt, re-save as .docx/.pdf."
            ),
        )
    
    content = await file.read()
    from assistant.backend.pipeline.filesystem import (
        PathTraversalError,
        SymlinkEscapeError,
    )

    try:
        return await upload_file_to_memory(
            filename, content, ext, store, user_id, folder=path
        )
    except (PathTraversalError, SymlinkEscapeError, NotADirectoryError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- File API Endpoints ---


def _slot_int(value: str | None) -> int | None:
    """A numeric slot as an int, or None when it is absent or not a number."""
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class FileFrameResponse(BaseModel):
    id: int
    name: str
    path: str | None = None
    file_name: str | None = None
    file_ext: str | None = None
    file_size: int | None = None
    type: str
    confidence: float
    essential: int
    priority: float
    source_type: str | None
    source_url: str | None
    source_reliability: float | None
    created_at: datetime
    updated_at: datetime


class FileSearchResponse(BaseModel):
    frames: list[FileFrameResponse]
    query: str


class FileContentResponse(BaseModel):
    frame_id: int
    frame_name: str
    path: str | None = None
    content: str
    # `html` for a rendered .docx preview (P3 · T3b); text for everything else.
    content_format: str = "text"
    file_name: str | None
    file_ext: str | None
    file_size: int | None


# List all file frames for the user
@app.get("/files/list", response_model=list[FileFrameResponse])
async def list_files(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """List all file frames for a user."""
    frames = await store.list_frames(owner_user_id=user_id)
    # Both kinds of file frame, not just uploads: an agent-written file
    # (source_type="file_create") is the same user-facing object as an upload and
    # must appear here. Filtering to "file_upload" alone hid every file the agent
    # wrote — the file was on disk and in memory but invisible in the UI.
    # FILE_FRAME_SOURCE_TYPES is the shared set the read path already uses.
    file_frames = [
        f for f in frames
        if f.source_type in FILE_FRAME_SOURCE_TYPES and f.priority > 0
    ]

    # Load the display metadata the frame itself does not carry: `file_name` is
    # what the user named the file (the frame name is the internal handle),
    # `file_ext` picks the icon, and `file_size` is shown in the grid. Without
    # this the grid rendered the frame type as the extension and `NaN` as the size.
    frame_slots: dict[int, dict[str, str]] = {}
    if file_frames:
        ids = [f.id for f in file_frames]
        placeholders = ",".join("?" * len(ids))
        async with store._connect() as db:
            rows = await db.execute_fetchall(
                f"SELECT frame_id, key, value FROM slots "
                f"WHERE frame_id IN ({placeholders}) "
                f"AND key IN ('file_name', 'file_ext', 'file_size', 'file_safe_name')",
                ids,
            )
        for row_frame_id, key, value in rows:
            frame_slots.setdefault(row_frame_id, {})[key] = value

    def slot(frame_id: int, key: str) -> str | None:
        return frame_slots.get(frame_id, {}).get(key)

    return [
        FileFrameResponse(
            id=frame.id,
            name=frame.name,
            path=slot(frame.id, "file_safe_name"),
            file_name=slot(frame.id, "file_name"),
            file_ext=slot(frame.id, "file_ext"),
            file_size=_slot_int(slot(frame.id, "file_size")),
            type=frame.type,
            confidence=frame.confidence,
            essential=frame.essential,
            priority=frame.priority,
            source_type=frame.source_type,
            source_url=frame.source_url,
            source_reliability=frame.source_reliability,
            created_at=frame.created_at,
            updated_at=frame.updated_at,
        )
        for frame in file_frames
    ]


# Search file content by query and optional type
@app.get("/files/search", response_model=FileSearchResponse)
async def search_files(
    query: str,
    user_id: int,
    file_type: str | None = None,
    store: MemoryStore = _Depends(get_store),
    orch: Orchestrator = _Depends(get_orchestrator),
):
    """Search uploaded files by query, optionally filtered to one file type."""
    query = query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    # The app-wide client, not a fresh one per request: it carries the embedding
    # cache and a warm HTTP pool. (This endpoint used to build its own client
    # with keyword arguments OllamaClient does not take, and call a method that
    # does not exist — every request was a 500.)
    embedding = await orch.llm_client.embed_one(query)

    results = await store.search_similar_frames(
        embedding=embedding,
        user_id=user_id if user_id else None,
        embedding_model=settings.embedding_model,
        limit=20,
        min_distance=0.3,
    )

    # Accept "txt" and ".txt" alike; uploads store the extension undotted.
    wanted_ext = file_type.lstrip(".").lower() if file_type else None

    frames = []
    for frame, slots, _similarity in results:
        # search_similar_frames searches every frame. A "search my files" result
        # that can return a person frame is wrong, and a frame with no file_ext
        # used to slip through the type filter — so membership is decided by the
        # slot, not assumed.
        by_key = {s.key: s.value for s in slots}
        ext = by_key.get("file_ext")
        if not ext:
            continue
        if wanted_ext and ext.lower() != wanted_ext:
            continue

        frames.append(
            FileFrameResponse(
                id=frame.id,
                name=frame.name,
                path=by_key.get("file_safe_name"),
                file_name=by_key.get("file_name"),
                type=frame.type,
                confidence=frame.confidence,
                essential=frame.essential,
                priority=frame.priority,
                source_type=frame.source_type,
                source_url=frame.source_url,
                source_reliability=frame.source_reliability,
                created_at=frame.created_at,
                updated_at=frame.updated_at,
            )
        )

    return FileSearchResponse(frames=frames, query=query)


async def _file_slots_for_frame(store: MemoryStore, frame_id: int) -> dict[str, str]:
    """All slot key/value pairs for a file frame, as a plain dict."""
    async with store._connect() as db:
        rows = await db.execute_fetchall(
            "SELECT key, value FROM slots WHERE frame_id = ?", (frame_id,)
        )
    return {row[0]: row[1] for row in rows}


def _contained_file_path(file_safe_name: str):
    """Resolve a `file_safe_name` slot to a path inside the data dir.

    `file_safe_name` is a DB string on a frame. The `file_*` namespace is now
    reserved at both model write paths (`RESERVED_SLOT_PREFIXES`, pinned by
    `test_file_slot_reserved_keys.py`), so the model cannot forge it; this
    containment check remains as defence in depth for any value that reaches
    the table another way. Joining it by hand would let
    `Path("/app/data") / "/app/.env"` escape without any `..`, because an
    absolute right-hand operand discards the left.

    This delegates to the same `resolve_sandbox_path` the file tools already use
    (tool_executor reads this very slot through it), so the API surface and the
    tool surface now agree on what a legal path is.

    Raises PathTraversalError if the value escapes the data directory.
    """
    from assistant.backend.pipeline.filesystem import resolve_sandbox_path

    return resolve_sandbox_path(file_safe_name)


class FileFolderRequest(BaseModel):
    path: str
    parents: bool = False


class FileMoveRequest(BaseModel):
    from_path: str
    to_path: str


class FileBrowserFolder(BaseModel):
    name: str
    path: str
    modified: float | None = None
    file_count: int | None = None


class FileBrowserFile(BaseModel):
    name: str
    path: str
    file_ext: str | None = None
    file_size: int | None = None
    modified: float | None = None
    frame_id: int | None = None
    file_name: str | None = None
    source_type: str | None = None


class FileBrowseResponse(BaseModel):
    path: str
    parent: str | None = None
    folders: list[FileBrowserFolder]
    files: list[FileBrowserFile]


class FileRawResponse(BaseModel):
    path: str
    name: str
    file_ext: str
    file_size: int
    content: str
    content_format: str = "text"
    frame_id: int | None = None
    file_name: str | None = None


def _sandbox_http_error(exc: Exception) -> HTTPException | None:
    """Map a filesystem-layer refusal to the HTTP status the API promises."""
    from assistant.backend.pipeline.filesystem import (
        DirectoryNotEmptyError,
        PathTraversalError,
        SymlinkEscapeError,
    )

    if isinstance(exc, (PathTraversalError, SymlinkEscapeError, ValueError, NotADirectoryError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (FileExistsError, DirectoryNotEmptyError)):
        return HTTPException(status_code=409, detail=str(exc))
    return None


@app.get("/files/browse", response_model=FileBrowseResponse)
async def browse_files(
    user_id: int,
    path: str = "",
    include_hidden: bool = False,
    include_counts: bool = False,
    store: MemoryStore = _Depends(get_store),
):
    """List one sandbox folder: subfolders and files, enriched with frame metadata.

    The disk is the source of truth. Files without a memory frame are listed
    with ``frame_id: null``; a frame whose file is gone is not shown. No file
    content is read or stored by browsing. ``include_counts`` adds each
    subfolder's recursive file count (for delete confirmation) on demand.
    """
    from assistant.backend.pipeline.files import file_frames_for_paths
    from assistant.backend.pipeline.filesystem import list_directory

    try:
        listing = list_directory(
            path,
            include_hidden=include_hidden,
            include_counts=include_counts,
        )
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    frames = await file_frames_for_paths(
        store,
        [entry["path"] for entry in listing["files"]],
        owner_user_id=user_id,
    )
    files_out: list[FileBrowserFile] = []
    for entry in listing["files"]:
        frame = frames.get(entry["path"])
        file_name = entry["name"]
        file_ext = entry.get("file_ext")
        frame_id = None
        source_type = None
        if frame is not None:
            frame_id = frame.id
            source_type = frame.source_type
            slots = {
                slot.key: slot.value
                for slot in await store.get_slots_for_frame(frame.id)
            }
            file_name = slots.get("file_name") or file_name
            file_ext = slots.get("file_ext") or file_ext
        files_out.append(
            FileBrowserFile(
                name=entry["name"],
                path=entry["path"],
                file_ext=file_ext,
                file_size=entry["size"],
                modified=entry.get("modified"),
                frame_id=frame_id,
                file_name=file_name,
                source_type=source_type,
            )
        )
    return FileBrowseResponse(
        path=listing["path"],
        parent=listing["parent"],
        folders=[FileBrowserFolder(**entry) for entry in listing["folders"]],
        files=files_out,
    )


@app.post("/files/index")
async def index_files(
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Run one bounded indexing pass for files already on the sandbox disk.

    Reconciles new/changed files into file frames with ``source_type=file_index``
    through the shared writer (metadata and profile only, never content slots).
    Skips hidden files, symlinks, reserved ``users/`` and unsupported binaries;
    reports indexed/skipped/stale paths. Bounded per pass and resumable via a
    cursor, so calling again continues remaining work.
    """
    from assistant.backend.pipeline.file_index import index_sandbox_files

    try:
        return await index_sandbox_files(store, user_id=user_id)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/files/folders")
async def create_folder(body: FileFolderRequest, user_id: int):
    """Create one folder inside the sandbox (parents=false requires its parent)."""
    from assistant.backend.pipeline.filesystem import make_directory

    try:
        created = make_directory(body.path, parents=body.parents)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    return {"status": "ok", "path": created}


@app.post("/files/move")
async def move_path(
    body: FileMoveRequest,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Move or rename a sandbox file/folder; tracked file frames follow the path."""
    from assistant.backend.pipeline.files import FileRenameError, move_file_frames
    from assistant.backend.pipeline.filesystem import get_sandbox_root, move_sandbox_path

    try:
        old_path, new_path = move_sandbox_path(body.from_path, body.to_path)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    root = get_sandbox_root()
    old_rel = old_path.relative_to(root).as_posix()
    new_rel = new_path.relative_to(root).as_posix()
    moved_files = (
        1
        if new_path.is_file()
        else sum(1 for child in new_path.rglob("*") if child.is_file())
    )
    try:
        moved_frames = await move_file_frames(
            store, old_rel, new_rel, owner_user_id=user_id
        )
    except FileRenameError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "status": "ok",
        "from_path": old_rel,
        "to_path": new_rel,
        "moved_files": moved_files,
        "moved_frames": moved_frames,
    }


@app.delete("/files/path")
async def delete_path(
    path: str,
    user_id: int,
    recursive: bool = False,
    store: MemoryStore = _Depends(get_store),
):
    """Delete a sandbox file or folder; a non-empty folder needs recursive=true."""
    from assistant.backend.pipeline.files import prune_file_frames_under_path
    from assistant.backend.pipeline.filesystem import (
        delete_sandbox_path,
        normalize_sandbox_relative,
    )

    try:
        normalized = normalize_sandbox_relative(path, allow_root=False)
        result = delete_sandbox_path(normalized, recursive=recursive)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    pruned_frames = await prune_file_frames_under_path(
        store, normalized, owner_user_id=user_id
    )
    return {
        "status": "ok",
        "path": normalized,
        **result,
        "pruned_frames": pruned_frames,
    }


@app.get("/files/raw/download")
async def download_raw_file(path: str, user_id: int, inline: bool = False):
    """Serve a sandbox file's original bytes by relative path (tracked or not)."""
    from assistant.backend.pipeline.filesystem import (
        normalize_sandbox_relative,
        resolve_sandbox_path,
        validate_path_safety,
    )

    try:
        normalized = normalize_sandbox_relative(path, allow_root=False)
        file_path = resolve_sandbox_path(normalized)
        validate_path_safety(file_path)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if inline:
        import mimetypes

        media_type = (
            mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        )
        return FileResponse(file_path, media_type=media_type)
    return FileResponse(
        file_path, filename=file_path.name, media_type="application/octet-stream"
    )


@app.get("/files/raw", response_model=FileRawResponse)
async def read_raw_file(
    path: str,
    user_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Read a sandbox file by relative path (tracked or not) for the viewer.

    Reads the current bytes from disk on every call; no content is stored in
    memory. Untracked files return ``frame_id: null``.
    """
    from assistant.backend.pipeline.files import file_frame_for_path
    from assistant.backend.pipeline.filesystem import (
        normalize_sandbox_relative,
        resolve_sandbox_path,
        validate_path_safety,
    )

    try:
        normalized = normalize_sandbox_relative(path, allow_root=False)
        file_path = resolve_sandbox_path(normalized)
        validate_path_safety(file_path)
    except Exception as exc:
        mapped = _sandbox_http_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    ext = file_path.suffix.lstrip(".").lower()
    content_format = "text"
    if ext == "docx":
        try:
            from assistant.backend.pipeline.files import docx_to_html

            content = docx_to_html(file_path.read_bytes())
            content_format = "html"
        except OSError:
            content = ""
    else:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    frame = await file_frame_for_path(
        store, normalized, owner_user_id=user_id
    )
    file_name = file_path.name
    if frame is not None:
        slots = {
            slot.key: slot.value for slot in await store.get_slots_for_frame(frame.id)
        }
        file_name = slots.get("file_name") or file_name
    return FileRawResponse(
        path=normalized,
        name=file_path.name,
        file_ext=ext,
        file_size=file_path.stat().st_size,
        content=content,
        content_format=content_format,
        frame_id=frame.id if frame is not None else None,
        file_name=file_name,
    )


# Get file content by frame ID (download as text)
@app.get("/files/{frame_id}/content", response_model=FileContentResponse)
async def get_file_content(
    frame_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Get file content by frame ID for download."""
    return await _file_response(store, frame_id)


# Get file details and content by frame ID
@app.get("/files/{frame_id}", response_model=FileContentResponse)
async def get_file(
    frame_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Get file details and content by frame ID."""
    return await _file_response(store, frame_id)


async def _file_response(store: MemoryStore, frame_id: int) -> "FileContentResponse":
    """Shared body for both GET /files/{frame_id} routes.

    These two handlers were byte-identical duplicates. Because Starlette matches
    routes in registration order, `/files/{id}/content` was permanently shadowed
    by `/files/{id}`, so the first copy could never serve a request -- which meant
    a containment fix applied to only one of them would have been no fix at all.
    """
    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="File not found")

    slots_dict = await _file_slots_for_frame(store, frame_id)
    file_name = slots_dict.get("file_name")
    file_ext = slots_dict.get("file_ext")
    file_size = slots_dict.get("file_size")
    file_safe_name = slots_dict.get("file_safe_name")

    content = ""
    content_format = "text"
    if file_safe_name:
        from assistant.backend.pipeline.filesystem import PathTraversalError

        try:
            file_path = _contained_file_path(file_safe_name)
        except (PathTraversalError, ValueError):
            # A slot pointing outside the data dir is not a readable file.
            # Return metadata with empty content rather than leaking the path.
            file_path = None
        if file_path is not None and file_path.exists():
            if (file_ext or "").lower() == "docx":
                # A docx is a zip of XML; read as text it is garbage. Render it
                # to escaped HTML so the viewer can preview and print it.
                try:
                    from assistant.backend.pipeline.files import docx_to_html

                    content = docx_to_html(file_path.read_bytes())
                    content_format = "html"
                except OSError as exc:
                    logger.warning("Could not read the docx for preview: %s", exc)
                    content = ""
            else:
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    content = ""

    return FileContentResponse(
        frame_id=frame.id,
        frame_name=frame.name,
        path=file_safe_name,
        content=content,
        content_format=content_format,
        file_name=file_name,
        file_ext=file_ext,
        file_size=_slot_int(file_size),
    )


# Download the stored file's original bytes
@app.get("/files/{frame_id}/download")
async def download_file(
    frame_id: int,
    inline: bool = False,
    store: MemoryStore = _Depends(get_store),
):
    """Serve the stored file's original bytes.

    Default: as an attachment (a download). The `/content` route reads the file
    as UTF-8 text, which is lossy for any binary document (a PDF read as text is
    garbage), so downloading goes through the bytes on disk instead.

    With ``inline=true`` the bytes are served with the file's real MIME type and
    no attachment disposition, so the browser renders what it can — a PDF opens
    in a tab rather than being saved.
    """
    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="File not found")

    slots_dict = await _file_slots_for_frame(store, frame_id)
    file_safe_name = slots_dict.get("file_safe_name")
    if not file_safe_name:
        raise HTTPException(status_code=404, detail="File not found")

    from assistant.backend.pipeline.filesystem import PathTraversalError

    try:
        file_path = _contained_file_path(file_safe_name)
    except (PathTraversalError, ValueError):
        file_path = None
    if file_path is None or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    if inline:
        import mimetypes

        media_type = (
            mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        )
        return FileResponse(file_path, media_type=media_type)

    return FileResponse(
        file_path,
        filename=slots_dict.get("file_name") or frame.name,
        media_type="application/octet-stream",
    )


# Delete a file frame and its associated file
@app.delete("/files/{frame_id}")
async def delete_file(
    frame_id: int,
    store: MemoryStore = _Depends(get_store),
):
    """Delete a file frame and its associated file."""
    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="File not found")

    # Get file safe name from slots before deleting
    file_slots = await _file_slots_for_frame(store, frame_id)
    file_safe_name = file_slots.get("file_safe_name")

    # Hard-delete the frame and its CSV row frames — soft-delete (forget_frame)
    # leaves them visible in list_frames()/the brain graph, dangling after the
    # file is gone. Deleting a file must clean up its memory.
    await store.prune_file_frame(frame_id)

    # Remove the physical file, but only if it is inside the data dir. The
    # `file_safe_name` is a reserved `file_*` slot (not model-writable), and the
    # contained-path check is defence in depth: an unvalidated join would let a
    # malformed slot unlink arbitrary files on the host.
    if file_safe_name:
        from assistant.backend.pipeline.filesystem import PathTraversalError

        try:
            file_path = _contained_file_path(file_safe_name)
        except (PathTraversalError, ValueError):
            file_path = None
        if file_path is not None and file_path.exists():
            try:
                file_path.unlink()
            except OSError:
                pass

    return {"status": "ok", "message": "File deleted successfully"}


class FileRenameRequest(BaseModel):
    new_name: str


@app.patch("/files/{frame_id}")
async def rename_file_endpoint(
    frame_id: int,
    body: FileRenameRequest,
    store: MemoryStore = _Depends(get_store),
):
    """Rename a file and its memory frame (the Files-page rename action).

    Renames the disk file and its path-qualified file frame together via
    ``files.rename_file`` — the same implementation the agent's ``rename_file``
    tool uses — so memory names the file correctly afterwards. The extension is
    kept fixed.
    """
    from assistant.backend.pipeline.files import FileRenameError, rename_file

    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="File not found")

    slots_dict = await _file_slots_for_frame(store, frame_id)
    file_safe_name = slots_dict.get("file_safe_name")
    if not file_safe_name:
        raise HTTPException(status_code=404, detail="File not found")

    try:
        result = await rename_file(
            store, path=file_safe_name, new_name=body.new_name
        )
    except FileRenameError as e:
        message = str(e)
        # A name clash is a conflict; an extension change or a missing file is a
        # bad request. The message is the tool's, so the reason is identical on
        # both surfaces.
        status = 409 if "already exists" in message else 400
        raise HTTPException(status_code=status, detail=message) from e

    return {"status": "ok", **result}


class FileContentUpdate(BaseModel):
    content: str


@app.put("/files/{frame_id}/content")
async def update_file_content(
    frame_id: int,
    body: FileContentUpdate,
    store: MemoryStore = _Depends(get_store),
):
    """Save edited text back to a file (the Files-page editor).

    Text only: a binary document is refused, because a textarea cannot round-trip
    its bytes and the editor would corrupt it. The write goes through
    ``apply_file_to_memory`` — the one memory write path — so the file profile and
    CSV rows stay true to the bytes.
    """
    from assistant.backend.pipeline.files import apply_file_to_memory
    from assistant.backend.pipeline.filesystem import (
        PathTraversalError,
        write_sandbox_bytes,
    )
    from assistant.backend.pipeline.tool_executor import BINARY_DOCUMENT_EXTS

    frame = await store.get_frame(frame_id)
    if not frame:
        raise HTTPException(status_code=404, detail="File not found")

    slots_dict = await _file_slots_for_frame(store, frame_id)
    file_safe_name = slots_dict.get("file_safe_name")
    if not file_safe_name:
        raise HTTPException(status_code=404, detail="File not found")

    ext = (slots_dict.get("file_ext") or "").lower()
    if ext in BINARY_DOCUMENT_EXTS:
        raise HTTPException(
            status_code=415, detail="This file type cannot be edited as text"
        )

    try:
        file_path = _contained_file_path(file_safe_name)
    except (PathTraversalError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid file path") from None
    if file_path is None or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    data = body.content.encode("utf-8")
    # Atomic write through the one sandbox writer (temp file + rename, plus the
    # traversal/symlink check) rather than a bare write_bytes: a crash mid-save
    # must not leave a truncated file.
    write_sandbox_bytes(file_safe_name, data, overwrite=True)

    display_name = slots_dict.get("file_name") or frame.name
    try:
        from assistant.backend.pipeline.file_names import file_frame_name

        await apply_file_to_memory(
            store,
            frame_name=file_frame_name(file_safe_name),
            safe_filename=file_safe_name,
            ext=ext,
            content_bytes=data,
            # The frame's own owner, never a stand-in: an unowned frame stays
            # unowned rather than being attributed to whichever account happens
            # to have id 1.
            user_id=frame.owner_user_id,
            source_type="file_create",
            source_reliability=0.8,
            display_name=display_name,
        )
    except Exception as e:
        # The bytes are already saved; a memory refresh failure must not report
        # the edit as failed, or a retry would re-apply it. Mirrors edit_file.
        logger.warning("file content memory refresh failed for %s: %s", frame_id, e)

    return {"status": "ok", "size": len(data)}



# --- SolidJS SPA catch-all (must be last) ---
# Serves the SPA index.html for any path that doesn't match an API route or static file.
# This enables client-side routing: /chat, /brain, /files, /settings
# all render the same SPA, and SolidJS handles navigation in the browser.
@app.get("/{path:path}")
async def spa_catch_all(path: str):
    """Serve the SolidJS SPA for any unmatched path."""
    # Don't serve SPA for asset file types, /assets/, or API routes
    asset_extensions = [".js", ".css", ".svg", ".png", ".jpg", ".ico", ".wasm", ".json"]
    api_prefixes = [
        "/api/",
        "/memory/",
        "/brain/",
        "/chat/",
        "/files/",
        "/settings/",
        "/tasks/",
        "/db/",
        "/feedback/",
        "/correction/",
        "/conversations/",
        "/users/",
        "/assistant/name",
        "/search/",
        "/health",
        "/og-preview",
        "/transcribe/",
        "/uploads/",
        "/embeddings/",
        "/show/",
        "/tags/",
        "/assets/",  # Vite build output
    ]
    if any(path.endswith(ext) for ext in asset_extensions):
        raise HTTPException(status_code=404, detail="Asset not found - use /static/path")
    if any(path.startswith(prefix.lstrip("/")) for prefix in api_prefixes):
        raise HTTPException(status_code=404, detail="API route not found")
    return _spa_response()

# Log that app is loaded
logger = logging.getLogger(__name__)
logger.info("Assistant backend initialized")
