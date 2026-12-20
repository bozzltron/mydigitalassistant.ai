from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # A rotating log file, when set (LOG_FILE). Docker's json-file logs die with
    # the container, so a rebuild erased the soak window that held the evidence
    # for the 2026-11-01 failure. Point this at a path inside a mounted volume
    # and the lines outlive the container. Empty keeps stdout as the only sink.
    log_file: str = ""
    # The only inference endpoint. Loopback by rule (AGENTS.md §Security constraints);
    # `TID` lint bans the cloud SDKs at import, so this is not merely the default.
    ollama_url: str = "http://127.0.0.1:11434"
    # The model that answers a turn. Every other model here is a role beside it.
    chat_model: str = "qwen4:35b-a3b-q4_K_M"
    # A turn answered by a model the backend could not run is better than a turn
    # with no answer. On a 48 GB host the large model can push Metal into a failed
    # event and Ollama answers 500; this is what the retry falls back to.
    chat_fallback_model: str = "qwen3.5:9b"
    # Fast model for routing and extraction. Routing is one call per turn (no heuristic
    # fast-path); this is on the hot path and stays small.
    utility_model: str = "qwen3.5:4b"
    # Produces every stored frame and episode embedding. Retrieval distance thresholds
    # are calibrated against its output, so swapping it re-calibrates retrieval.
    embedding_model: str = "qwen3-embedding:0.6b"
    # Reserved role (Phase 6 M5). Empty = use chat_model for codegen.
    coder_model: str = ""

    # Register content the user supplies as memory (Plan A). A pasted list, email,
    # or table is not a fact about an entity, so conversational extraction stores
    # nothing and the content is unreachable on the next turn -- which is how the
    # 45-URL submission list was lost. Detection is model-free; registration hangs
    # off the turn's existing extraction slot, so this adds no hot-path call.
    register_user_content: bool = True

    # Math/computation model (Phase: Math Model Integration). Empty = math
    # computation disabled (the `compute` tool is dropped from the tool loop).
    # The default is the **already-warm utility model**, so compute costs no extra
    # load and no eviction — it ties the dedicated 9B on business arithmetic and
    # beats it on hard math (experiments/business_math/). MATH_NUM_CTX MUST equal
    # UTILITY_NUM_CTX: Ollama reloads a runner when the requested context changes.
    # A *dedicated* large model here (e.g. qwen3-coder:30b) competes with chat +
    # utility + embedding for host RAM and must not be left resident on the hot
    # path — opt into one deliberately, with a small num_ctx.
    math_model: str = "qwen3.5:4b"
    # MUST equal utility_num_ctx: Ollama reloads a runner when the requested context
    # changes, so a different value would evict the warm utility model.
    math_num_ctx: int = 4096
    # Short on purpose: math is an occasional role and must not stay resident.
    math_keep_alive: str = "10m"

    # Thinking-mode plumbing (Phase 6 M4 wires the escalation policy).
    # chat_think_default is the fast-path default; escalations override per call.
    chat_think_default: bool = False
    # Thinking on every tool round was measured ~8x slower on a trivial call
    # (H7 probe). Tool-round thinking is off unless explicitly opted in here or
    # the user/plan selected Max intelligence; the no-tools chat path is unchanged.
    think_on_tools: bool = False
    # Cap applies to thinking AND answer combined (Ollama has no separate
    # think budget). 1024 truncated long answers mid-sentence once the model
    # spent its budget reasoning; 4096 leaves room for both.
    think_num_predict_cap: int = 4096
    # Native tool-calling on the chat model (Phase 6 M5). The web_search tool
    # additionally depends on SearXNG availability.
    tools_enabled: bool = True

    # File sandbox settings
    sandbox_max_glob_results: int = 1000         # max glob results

    # CSV uploads: cap per-row memory frames. Files with more rows than this
    # keep only row_count/columns metadata on the file frame; row data stays on
    # disk and is read via read_file. Prevents a large CSV from exploding into
    # thousands of frames/slots (regression: a 698-row upload created 698 row
    # frames + ~5.5k slots — ~60% of the brain — exempt from GC decay at 0.5).
    csv_max_row_frames: int = 100

    # File index reconciliation: host-dropped/injected sandbox files become
    # file frames through the one writer (metadata/profile only, no content).
    # How often the per-account scheduler timer runs a bounded pass (0 disables;
    # the explicit Index now action always works).
    file_index_interval_hours: int = 6
    # Maximum new/changed files one index pass processes before pausing at the
    # stored cursor for the next scheduler cycle.
    file_index_max_files_per_pass: int = 25
    # Maximum bytes one index pass reads before pausing at the stored cursor;
    # a single file above this limit is reported as too_large for the pass.
    file_index_max_bytes_per_pass: int = 25 * 1024 * 1024

    # File uploads: cap entity_* slots stored on the file frame. The CSV/JSON
    # extractors emit one entry per unique cell/value, so a large file would
    # otherwise dump hundreds-to-thousands of entity slots onto the parent frame
    # (e.g. 1,140 on a 692-row CSV) — heavy, redundant (content lives on disk
    # via read_file), and large enough to break embedding (text over nomic's
    # context => Ollama 500). Small files (few unique values) store all entities.
    file_max_entity_slots: int = 50

    # Context windows per call class (Phase 6 plan §4.4). Without these,
    # Ollama defaults to 32K context on large-RAM hosts and allocates a
    # proportionally huge KV cache on every request.
    # 8192 was too small for the tool loop: the system prompt + 16-17 tool
    # schemas + 6 turns of history reached ~8.2k tokens and left no room to
    # answer, so the model was cut off mid-output and the turn finalized empty
    # (live incident 2026-10-01, llama-server n_tokens=8191 truncated=1).
    # 16384 gives the tool loop real generation headroom. Raise further for
    # very long conversations; the 9B model itself supports far more.
    # 16384 still dropped 1 of 3 search results on a three-subject lookup
    # (2026-10-24: tool_results_dropped=1, 81% peak), so the default is 32768.
    # Measured cost at 32k: +0.61 GB of KV cache on the 9B.
    chat_num_ctx: int = 32768
    # Utility context. Kept small because the utility model only routes and extracts;
    # see math_num_ctx for why this pair must agree.
    utility_num_ctx: int = 4096

    # Bind address for uvicorn. Loopback is not merely the default: the shipped
    # deployment mounts no published port, and Caddy on 127.0.0.1 is the only surface.
    backend_host: str = "127.0.0.1"
    # Container port. Not published: Caddy on 127.0.0.1 is the only surface.
    backend_port: int = 8000

    # The brain. Per-account brains live beside it; this is the default path.
    database_path: str = "./assistant.db"

    # Encryption key for SQLCipher. If empty, DB is stored unencrypted.
    # The key is passed to SQLCipher via "PRAGMA key" on each connection.
    db_key: str = ""
    # P4: the identity DB (accounts, password hashes, key params) and the
    # server key that opens it before any user key exists.
    identity_db_path: str = "./identity.db"
    # Encryption key for the identity DB, which is opened before any per-account key
    # exists. Empty = unencrypted, which the deployment does not use.
    identity_key: str = ""
    # Host-held escrow for unattended runs. Generated (0600) on first use.
    scheduler_key_file: str = "/app/brain/scheduler.key"
    # P4: when false (the default) the app runs exactly as before and no route
    # requires a session. Turn it on only after an admin exists; the CLI
    # (`scripts/auth_admin.py`) is the break-glass if a login breaks.
    auth_enabled: bool = False
    # The session cookie's name. Dev and prod both serve https://localhost (on
    # different ports), and browsers ignore ports when scoping cookies, so a
    # shared name makes each environment overwrite the other's session on every
    # login. Each environment sets its own name.
    session_cookie_name: str = "session"

    # P5: outbound email. Off by default; every send is a deliberate egress.
    # SMTP credentials live here (.env) only, never in the database.
    email_enabled: bool = False
    # SMTP server hostname. With `email_enabled` true, an empty value is a config error.
    smtp_host: str = ""
    # 587 is STARTTLS; 465 is implicit TLS. Which one applies is set by `smtp_tls`.
    smtp_port: int = 587
    # Usually the full address the provider issued.
    smtp_user: str = ""
    # An app password for most providers, not the account password.
    smtp_password: str = ""
    # The envelope sender. A provider usually requires it to match `smtp_user`.
    smtp_from: str = ""
    # starttls (587) | ssl (465) | none. `none` is refused unless the host is
    # loopback, so a plaintext password cannot cross a network.
    smtp_tls: str = "starttls"
    # Default recipient for notifications and for the `send_email` tool.
    email_to: str = ""
    # Extra recipients the send_email tool may name, comma separated. EMAIL_TO is
    # always allowed. A prompt-injected task cannot mail an arbitrary address.
    email_allowed_recipients: str = ""
    # Which automatic notifications email: task_failure, agent_alert.
    email_notify_events: str = "task_failure,agent_alert"
    # Retries before a send is abandoned; each attempt re-checks the same guards.
    email_max_attempts: int = 5
    # Per-attempt SMTP timeout, seconds. Bounds a hung server without failing a slow one.
    email_timeout: float = 30.0

    # Web search settings (always enabled - core requirement)
    search_base_url: str = "http://127.0.0.1:8080"    # SearXNG default
    # Request timeout for one search. SearXNG fans out to upstream engines, so this is
    # generous where the per-model Ollama timeout is tight.
    search_timeout: float = 90.0
    # Locale filter handed to SearXNG with every query.
    search_language: str = "en"
    # Result-quality controls (search hardening). safesearch follows SearXNG's
    # 0=off..2=strict scale.
    search_safesearch: int = 1
    # Cosine similarity between the query embedding and title+snippet, below which a
    # result is dropped before it can reach the system prompt.
    search_min_relevance: float = 0.30

    # Optional cloud search backend. Brave is the only permitted non-local search
    # provider because it does not profile users or sell query data. Brave is
    # disabled by default; set BRAVE_ENABLED=true AND provide BRAVE_API_KEY to use it.
    brave_enabled: bool = False
    brave_api_key: str = ""  # required when brave_enabled is true
    # Brave's results are measurably cleaner than the SearXNG engine mix, so the
    # relevance gate is deliberately looser here than `search_min_relevance`.
    brave_search_min_relevance: float = 0.20
    # Brave's LLM Context endpoint (/res/v1/llm/context): pre-extracted,
    # relevance-ranked content chunks per URL — the channel Brave's docs
    # recommend for agents — in place of /web/search. When true,
    # ``BraveBackend.search()`` uses it and the orchestrator skips its own
    # page-fetch (the content is already in the snippets). On by default,
    # validated live on dev before the prod swap; the trade is documented in
    # docs/SEARCH.md (no `videos` section; result images are OG-class
    # ``sources[].thumbnail``, not the image index). Set BRAVE_LLM_CONTEXT=false
    # to fall back to /web/search.
    brave_llm_context: bool = True

    # Maps: a GeoJSON file (`map.geojson`) in the sandbox, rendered by the map
    # page. Off by default — enabling maps is the consent to fetch a basemap from
    # OpenFreeMap (the browser contacts tiles.openfreemap.org directly). It gates
    # the TopBar button, the route, and tile rendering together. See docs/MAPS.md.
    maps_enabled: bool = False
    # OpenFreeMap style base; the client appends `/{style_id}`. Our own `.env`,
    # never user input, so handing it to the browser is not an SSRF vector.
    map_tiles_base_url: str = "https://tiles.openfreemap.org/styles"

    # Ollama request timeout in seconds. Local 27B-class models with large
    # context prefills (tool loops) can legitimately take minutes; the default
    # is generous on purpose.
    ollama_timeout: float = 600.0

    # How long Ollama keeps a model in memory after the last request.
    # Reloading a 27B model takes tens of seconds, so short defaults make
    # every turn feel slow. "-1" keeps models loaded forever (Option A
    # residency: chat + utility stay warm so alternating roles cost ~0).
    # Pair with host Ollama env OLLAMA_MAX_LOADED_MODELS>=2.
    ollama_keep_alive: str = "-1"

    # Dedicated tools model for fast function calling (Phase: Performance)
    # qwen4:35b-a3b-q4_K_M matches the chat model so the whole turn (tool calls +
    # final answer) runs on the same brain with hot KV cache reuse.
    tools_model: str = "qwen4:35b-a3b-q4_K_M"
    # Only used when tools_model differs from chat_model. When they are the same
    # model (the default), they share one loaded runner and therefore one context
    # window — the chat_num_ctx — so the tool loop gets the larger chat window
    # rather than a smaller, overflow-prone one.
    tools_num_ctx: int = 32768
    # "-1" keeps the tools model resident. When it equals chat_model they share one
    # runner regardless; this matters when a different tools model is configured.
    tools_keep_alive: str = "-1"

    # Tool-loop length. The cap is a *runaway guard*, not a task budget: the model
    # ends the loop itself (a direct answer, or a `finalize` call), so a longer cap
    # lets a genuinely multi-step task finish rather than being cut off at three
    # rounds. The aggregate context budget (context_budget.py) keeps more rounds
    # from overflowing the window, so the cost of a higher cap is latency only —
    # and the user asked to trade that for value. Deep tasks (the reasoner's
    # `think` / `max_intelligence` escalation) get the deeper ceiling.
    #
    # 6 was measured too tight: a three-subject lookup hit it with six tool calls
    # still in progress (`tool_loop_exit: reason=exhausted turns=6 tool_calls=6`,
    # 2026-10-24) and answered from what it had. A cap the work reliably reaches is
    # a budget, not a guard.
    max_tool_rounds: int = 10
    # The deeper ceiling for `think` / `max_intelligence` escalations, which legitimately
    # run longer and were being cut off at the base cap.
    max_tool_rounds_deep: int = 16

    # Max-intelligence escalation tier (Phase 6 M6). The largest local model the
    # host can serve well (qwen3.8:27b on a 48GB Mac). Loaded on demand with a
    # short keep_alive — never resident next to the warm chat/utility/embedding
    # set. Empty = escalation falls back to thinking-mode on the chat model.
    max_model: str = ""
    # The Max tier needs the room most: a live Max task and a Max chat turn both
    # collapsed 4 tool results at 16,384 (2026-10-24, 74% and 86% peak). KV is
    # 1,024 MiB at 16k and ~2,048 MiB at 32k (66/66 layers still offloaded), so
    # this costs ~1 GB — cheaper than the results it was dropping.
    max_num_ctx: int = 32768
    # Short residency: the Max tier is loaded on demand and evicted, never resident
    # beside the warm chat/utility/embedding set.
    max_keep_alive: str = "10m"

    # Local decision model (ollama's /v1/systemone) for typed judgements. The
    # first use is `needs_action`, which gates the tool loop's one-shot nudge.
    # Empty disables it (the judgement returns "unknown" and nothing nudges).
    # Measured in assistant/experiments/decision_model_routing/: tev1:0.8b judges
    # it at 95% / 70 ms against a qwen3.5:4b chat call's 90% / 7,162 ms.
    decision_model: str = "tev1:0.8b"
    # Biased toward `action`: a wrong `answer` skips the fix entirely, a wrong
    # `action` costs one nudge round.
    decision_action_threshold: float = 0.4
    # The completion judgement — "did the tool calls leave the action undone?" —
    # is a SECOND guard, for a shape never observed in practice: it fires only on
    # a turn that already needed an action, ran a tool, and *still* left it undone
    # (experiments/nudge_bound/: the *first* nudge itself fired on 0 of 10 live
    # turns). It needs a *different* model — tev1:0.8b cannot separate the classes
    # (0.44 vs 0.42), nimble can (0.79 vs 0.16) — and nimble is ~9.5 GB. So it is
    # OFF by default: an opt-in tier alongside MAX and MATH, not part of the
    # minimum fleet. Set it to `nimble` to re-enable the second nudge.
    decision_completion_model: str = ""
    # Confidence above which the completion judgement counts as `outstanding`.
    decision_outstanding_threshold: float = 0.4
    # Per-judgement timeout. The decision model answers in ~70 ms (measured above), so
    # this only bounds a wedged call — it is never the slow path.
    decision_timeout: float = 10.0

    # Streaming responses (SSE) - enabled by default
    streaming_enabled: bool = True

    # Retrieval: max vector distance for direct candidate frames
    # (sqlite-vec cosine, 0-2). Lower = stricter similarity.
    retrieval_min_distance: float = 0.7
    # Max past-conversation turns injected per retrieval cycle (semantic
    # episode recall). Owner-scoped, current session excluded. Disabled (0)
    # is opt-out; the default of 5 matches .env.example.
    retrieval_episode_limit: int = 5
    # Turns of the current session carried verbatim as chat history. This is also
    # the window excluded from episode recall (those turns are already in the
    # prompt, so re-injecting them is redundant) -- turns *older* than it are
    # recallable, including the current session's own, so a long conversation can
    # reach its middle.
    verbatim_history_turns: int = 6

    # System prompt budget (context window protection)
    # Limits total prompt chars before LLM call; truncates least-relevant first
    max_system_prompt_chars: int = 12000
    # Search results injected per turn. Each carries a title, URL and snippet, so this
    # is a prompt-budget number rather than a retrieval one.
    max_search_results_in_prompt: int = 3
    # Peak measured in assistant/experiments/frame_budget: recall rises to 0.697
    # at 10 frames and falls to 0.636 at 20 and 40, and max_system_prompt_chars
    # starts truncating memory at ~8-10 frames (73% of generations at 40). This
    # was 5 while retrieval returned only top_k_direct=3 frames, so it never
    # bound; now that the graph walk supplies candidates it caps both halves of
    # the context independently, so 5 would discard half the walk.
    max_frames_in_prompt: int = 10
    # Past-conversation turns injected per retrieval cycle, alongside
    # `retrieval_episode_limit` (which bounds the candidate pool this draws from).
    max_episodes_in_prompt: int = 10
    # Characters kept per episode digest before it is truncated for the prompt.
    max_episode_digest_chars: int = 240

    # Canonical frame resolution (Phase 9A): max embedding distance at which a
    # near-duplicate name reuses an existing frame instead of creating one.
    # Conservative by design — consolidation (Phase 9B) loosens with evidence.
    canonical_name_distance: float = 0.10

    # Consolidation merge pass (Phase 9B): embedding gate for the offline
    # dedup job. Calibrated against the live corpus: true duplicates sit at
    # cosine distance < 0.17, unrelated same-type pairs at 0.26+ (p01).
    # 0.15 keeps precision high; shared-title evidence catches the rest.
    consolidation_name_distance: float = 0.15
    # Memory consolidation ("dreaming") in the scheduler loop: merge duplicate
    # frames + strengthen episode-backed associations. A backup is taken only
    # when a pass actually has merges to apply. 0 disables the timer entirely.
    consolidation_interval_hours: int = 6
    # Circuit breaker for unattended runs: if a pass plans more merges than
    # this, it writes nothing and logs for manual review instead.
    consolidation_max_merges_per_run: int = 10
    # Re-index turns and frames whose embeddings are missing or stale. Cheap,
    # non-destructive, and the thing that most benefits from running often, so
    # it is separate from consolidation (no backup). 0 disables the timer.
    embedding_topup_interval_hours: int = 6
    # Periodic brain snapshot, on its own clock so backup count does not scale
    # with how often merges happen. A merge cycle that finds no fresh snapshot
    # takes one first regardless (a merge must never run unprotected).
    backup_interval_hours: int = 12

    # TLS verification (defense-in-depth for local services)
    # Set to path of CA cert if Ollama/SearXNG use self-signed TLS
    ollama_tls_cert: str = ""

    # Voice transcription (optional - requires faster-whisper)
    whisper_model: str = "base"
    # `cpu` or `cuda`. The image ships no GPU runtime, so cpu is the working value.
    whisper_device: str = "cpu"
    whisper_download_root: str = "/app/.cache/whisper"  # model cache dir
    whisper_language: str = "en"  # ISO code; "" = auto-detect

    # Fallback display name until the user sets the assistant's identity name.
    assistant_name: str = "Cognitive Assistant"

    # Background summarization (episodic -> semantic compression)
    summarization_enabled: bool = True
    # 0 disables the timer, matching the other interval settings.
    summarization_interval_hours: int = 6
    # A session must hold at least this many turns before it is worth compressing.
    summarization_min_turns: int = 10
    # Circuit breaker: how many sessions one pass may compress before stopping.
    summarization_max_sessions_per_run: int = 5
    # Cap on the summary text itself, so a compression pass cannot grow the brain.
    summarization_max_chars: int = 4000
    # Per-session LLM timeout for a compression call.
    summarization_timeout_seconds: int = 60

    # Working memory (LRU cache for retrieval bias)
    working_memory_max_size: int = 50   # max entries in working memory
    working_memory_boost: float = 1.5  # relevance multiplier for working memory frames

    # Scheduled tasks (runs as background task inside the backend)
    scheduler_enabled: bool = True

    # The daily list: one wake-up time for all user tasks. Tasks repeat daily
    # until the user stops them, or run once at the next tick.
    daily_tasks_time: str = "09:00"  # HH:MM, 24h
    daily_tasks_tz: str = ""  # IANA zone; empty = TZ env or host-local

    # Ceiling for one interactive run-now (the `run_scheduled_task` tool), which
    # executes the full cognitive loop: routing, a forced search, the tool loop,
    # and generation. A single LLM call may take `ollama_timeout` (600s), so a
    # multi-call task can legitimately outlast the old 60s cap. The scheduler's
    # own firing path has no cap — this bounds only the user-facing run-now, and
    # the user chose to wait for it. Configurable for slower or faster hardware.
    scheduled_task_timeout_seconds: float = 900.0


settings = Settings()
