# Configuration reference

**Generated** by `scripts/garden.py --sync-docs` from `Settings` in
`assistant/backend/config.py` and the comment above each field. Do not edit: edit
the field's comment and re-run. `test_garden_drift.py` fails when this file
disagrees with the code.

Every field is settable as the env var shown. `.env.example` is a **curated**
deployment surface — a short list of what an operator normally sets — so a field
missing from it is deliberate, not an oversight. This table is the complete one.

| Env var | Field | Default | Purpose |
|---|---|---|---|
| `LOG_FILE` | `log_file` | *empty* | A rotating log file, when set (LOG_FILE). Docker's json-file logs die with the container, so a rebuild erased the soak window that held the evidence for the 2026-11-01 failure. |
| `OLLAMA_URL` | `ollama_url` | `http://127.0.0.1:11434` | The only inference endpoint. Loopback by rule (AGENTS.md §Security constraints); `TID` lint bans the cloud SDKs at import, so this is not merely the default. |
| `CHAT_MODEL` | `chat_model` | `qwen4:35b-a3b-q4_K_M` | The model that answers a turn. Every other model here is a role beside it. |
| `CHAT_FALLBACK_MODEL` | `chat_fallback_model` | `qwen3.5:9b` | A turn answered by a model the backend could not run is better than a turn with no answer. On a 48 GB host the large model can push Metal into a failed event and Ollama answers … |
| `UTILITY_MODEL` | `utility_model` | `qwen3.5:4b` | Fast model for routing and extraction. Routing is one call per turn (no heuristic fast-path); this is on the hot path and stays small. |
| `EMBEDDING_MODEL` | `embedding_model` | `qwen3-embedding:0.6b` | Produces every stored frame and episode embedding. Retrieval distance thresholds are calibrated against its output, so swapping it re-calibrates retrieval. |
| `CODER_MODEL` | `coder_model` | *empty* | Reserved role (Phase 6 M5). Empty = use chat_model for codegen. |
| `REGISTER_USER_CONTENT` | `register_user_content` | `True` | Register content the user supplies as memory (Plan A). A pasted list, email, or table is not a fact about an entity, so conversational extraction stores nothing and the content is … |
| `MATH_MODEL` | `math_model` | `qwen3.5:4b` | Math/computation model (Phase: Math Model Integration). Empty = math computation disabled (the `compute` tool is dropped from the tool loop). |
| `MATH_NUM_CTX` | `math_num_ctx` | `4096` | MUST equal utility_num_ctx: Ollama reloads a runner when the requested context changes, so a different value would evict the warm utility model. |
| `MATH_KEEP_ALIVE` | `math_keep_alive` | `10m` | Short on purpose: math is an occasional role and must not stay resident. |
| `CHAT_THINK_DEFAULT` | `chat_think_default` | `False` | Thinking-mode plumbing (Phase 6 M4 wires the escalation policy). chat_think_default is the fast-path default; escalations override per call. |
| `THINK_ON_TOOLS` | `think_on_tools` | `False` | Thinking on every tool round was measured ~8x slower on a trivial call (H7 probe). Tool-round thinking is off unless explicitly opted in here or the user/plan selected Max … |
| `THINK_NUM_PREDICT_CAP` | `think_num_predict_cap` | `4096` | Cap applies to thinking AND answer combined (Ollama has no separate think budget). 1024 truncated long answers mid-sentence once the model spent its budget reasoning; |
| `TOOLS_ENABLED` | `tools_enabled` | `True` | Native tool-calling on the chat model (Phase 6 M5). The web_search tool additionally depends on SearXNG availability. |
| `SANDBOX_MAX_GLOB_RESULTS` | `sandbox_max_glob_results` | `1000` | File sandbox settings max glob results |
| `CSV_MAX_ROW_FRAMES` | `csv_max_row_frames` | `100` | CSV uploads: cap per-row memory frames. Files with more rows than this keep only row_count/columns metadata on the file frame; row data stays on disk and is read via read_file. |
| `FILE_INDEX_INTERVAL_HOURS` | `file_index_interval_hours` | `6` | File index reconciliation: host-dropped/injected sandbox files become file frames through the one writer (metadata/profile only, no content). |
| `FILE_INDEX_MAX_FILES_PER_PASS` | `file_index_max_files_per_pass` | `25` | Maximum new/changed files one index pass processes before pausing at the stored cursor for the next scheduler cycle. |
| `FILE_INDEX_MAX_BYTES_PER_PASS` | `file_index_max_bytes_per_pass` | `26214400` | Maximum bytes one index pass reads before pausing at the stored cursor; a single file above this limit is reported as too_large for the pass. |
| `FILE_MAX_ENTITY_SLOTS` | `file_max_entity_slots` | `50` | File uploads: cap entity_* slots stored on the file frame. The CSV/JSON extractors emit one entry per unique cell/value, so a large file would otherwise dump hundreds-to-thousands … |
| `CHAT_NUM_CTX` | `chat_num_ctx` | `32768` | Context windows per call class (Phase 6 plan §4.4). Without these, Ollama defaults to 32K context on large-RAM hosts and allocates a proportionally huge KV cache on every request. |
| `UTILITY_NUM_CTX` | `utility_num_ctx` | `4096` | Utility context. Kept small because the utility model only routes and extracts; see math_num_ctx for why this pair must agree. |
| `BACKEND_HOST` | `backend_host` | `127.0.0.1` | Bind address for uvicorn. Loopback is not merely the default: the shipped deployment mounts no published port, and Caddy on 127.0.0.1 is the only surface. |
| `BACKEND_PORT` | `backend_port` | `8000` | Container port. Not published: Caddy on 127.0.0.1 is the only surface. |
| `DATABASE_PATH` | `database_path` | `./assistant.db` | The brain. Per-account brains live beside it; this is the default path. |
| `DB_KEY` | `db_key` | *empty* | Encryption key for SQLCipher. If empty, DB is stored unencrypted. The key is passed to SQLCipher via "PRAGMA key" on each connection. |
| `IDENTITY_DB_PATH` | `identity_db_path` | `./identity.db` | P4: the identity DB (accounts, password hashes, key params) and the server key that opens it before any user key exists. |
| `IDENTITY_KEY` | `identity_key` | *empty* | Encryption key for the identity DB, which is opened before any per-account key exists. Empty = unencrypted, which the deployment does not use. |
| `SCHEDULER_KEY_FILE` | `scheduler_key_file` | `/app/brain/scheduler.key` | Host-held escrow for unattended runs. Generated (0600) on first use. |
| `AUTH_ENABLED` | `auth_enabled` | `False` | P4: when false (the default) the app runs exactly as before and no route requires a session. |
| `SESSION_COOKIE_NAME` | `session_cookie_name` | `session` | The session cookie's name. Dev and prod both serve https://localhost (on different ports), and browsers ignore ports when scoping cookies, so a shared name makes each environment … |
| `EMAIL_ENABLED` | `email_enabled` | `False` | P5: outbound email. Off by default; every send is a deliberate egress. SMTP credentials live here (.env) only, never in the database. |
| `SMTP_HOST` | `smtp_host` | *empty* | SMTP server hostname. With `email_enabled` true, an empty value is a config error. |
| `SMTP_PORT` | `smtp_port` | `587` | 587 is STARTTLS; 465 is implicit TLS. Which one applies is set by `smtp_tls`. |
| `SMTP_USER` | `smtp_user` | *empty* | Usually the full address the provider issued. |
| `SMTP_PASSWORD` | `smtp_password` | *empty* | An app password for most providers, not the account password. |
| `SMTP_FROM` | `smtp_from` | *empty* | The envelope sender. A provider usually requires it to match `smtp_user`. |
| `SMTP_TLS` | `smtp_tls` | `starttls` | starttls (587) | ssl (465) | none. `none` is refused unless the host is loopback, so a plaintext password cannot cross a network. |
| `EMAIL_TO` | `email_to` | *empty* | Default recipient for notifications and for the `send_email` tool. |
| `EMAIL_ALLOWED_RECIPIENTS` | `email_allowed_recipients` | *empty* | Extra recipients the send_email tool may name, comma separated. EMAIL_TO is always allowed. A prompt-injected task cannot mail an arbitrary address. |
| `EMAIL_NOTIFY_EVENTS` | `email_notify_events` | `task_failure,agent_alert` | Which automatic notifications email: task_failure, agent_alert. |
| `EMAIL_MAX_ATTEMPTS` | `email_max_attempts` | `5` | Retries before a send is abandoned; each attempt re-checks the same guards. |
| `EMAIL_TIMEOUT` | `email_timeout` | `30.0` | Per-attempt SMTP timeout, seconds. Bounds a hung server without failing a slow one. |
| `SEARCH_BASE_URL` | `search_base_url` | `http://127.0.0.1:8080` | Web search settings (always enabled - core requirement) SearXNG default |
| `SEARCH_TIMEOUT` | `search_timeout` | `90.0` | Request timeout for one search. SearXNG fans out to upstream engines, so this is generous where the per-model Ollama timeout is tight. |
| `SEARCH_LANGUAGE` | `search_language` | `en` | Locale filter handed to SearXNG with every query. |
| `SEARCH_SAFESEARCH` | `search_safesearch` | `1` | Result-quality controls (search hardening). safesearch follows SearXNG's 0=off..2=strict scale. |
| `SEARCH_MIN_RELEVANCE` | `search_min_relevance` | `0.3` | Cosine similarity between the query embedding and title+snippet, below which a result is dropped before it can reach the system prompt. |
| `BRAVE_ENABLED` | `brave_enabled` | `False` | Optional cloud search backend. Brave is the only permitted non-local search provider because it does not profile users or sell query data. |
| `BRAVE_API_KEY` | `brave_api_key` | *empty* | required when brave_enabled is true |
| `BRAVE_SEARCH_MIN_RELEVANCE` | `brave_search_min_relevance` | `0.2` | Brave's results are measurably cleaner than the SearXNG engine mix, so the relevance gate is deliberately looser here than `search_min_relevance`. |
| `BRAVE_LLM_CONTEXT` | `brave_llm_context` | `True` | Brave's LLM Context endpoint (/res/v1/llm/context): pre-extracted, relevance-ranked content chunks per URL — the channel Brave's docs recommend for agents — in place of … |
| `MAPS_ENABLED` | `maps_enabled` | `False` | Maps: a GeoJSON file (`map.geojson`) in the sandbox, rendered by the map page. Off by default — enabling maps is the consent to fetch a basemap from OpenFreeMap (the browser … |
| `MAP_TILES_BASE_URL` | `map_tiles_base_url` | `https://tiles.openfreemap.org/styles` | OpenFreeMap style base; the client appends `/{style_id}`. Our own `.env`, never user input, so handing it to the browser is not an SSRF vector. |
| `OLLAMA_TIMEOUT` | `ollama_timeout` | `600.0` | Ollama request timeout in seconds. Local 27B-class models with large context prefills (tool loops) can legitimately take minutes; the default is generous on purpose. |
| `OLLAMA_KEEP_ALIVE` | `ollama_keep_alive` | `-1` | How long Ollama keeps a model in memory after the last request. Reloading a 27B model takes tens of seconds, so short defaults make every turn feel slow. |
| `TOOLS_MODEL` | `tools_model` | `qwen4:35b-a3b-q4_K_M` | Dedicated tools model for fast function calling (Phase: Performance) qwen4:35b-a3b-q4_K_M matches the chat model so the whole turn (tool calls + final answer) runs on the same … |
| `TOOLS_NUM_CTX` | `tools_num_ctx` | `32768` | Only used when tools_model differs from chat_model. When they are the same model (the default), they share one loaded runner and therefore one context window — the chat_num_ctx — … |
| `TOOLS_KEEP_ALIVE` | `tools_keep_alive` | `-1` | "-1" keeps the tools model resident. When it equals chat_model they share one runner regardless; this matters when a different tools model is configured. |
| `MAX_TOOL_ROUNDS` | `max_tool_rounds` | `10` | Tool-loop length. The cap is a *runaway guard*, not a task budget: the model ends the loop itself (a direct answer, or a `finalize` call), so a longer cap lets a genuinely … |
| `MAX_TOOL_ROUNDS_DEEP` | `max_tool_rounds_deep` | `16` | The deeper ceiling for `think` / `max_intelligence` escalations, which legitimately run longer and were being cut off at the base cap. |
| `MAX_MODEL` | `max_model` | *empty* | Max-intelligence escalation tier (Phase 6 M6). The largest local model the host can serve well (qwen3.8:27b on a 48GB Mac). |
| `MAX_NUM_CTX` | `max_num_ctx` | `32768` | The Max tier needs the room most: a live Max task and a Max chat turn both collapsed 4 tool results at 16,384 (2026-10-24, 74% and 86% peak). |
| `MAX_KEEP_ALIVE` | `max_keep_alive` | `10m` | Short residency: the Max tier is loaded on demand and evicted, never resident beside the warm chat/utility/embedding set. |
| `DECISION_MODEL` | `decision_model` | `tev1:0.8b` | Local decision model (ollama's /v1/systemone) for typed judgements. The first use is `needs_action`, which gates the tool loop's one-shot nudge. |
| `DECISION_ACTION_THRESHOLD` | `decision_action_threshold` | `0.4` | Biased toward `action`: a wrong `answer` skips the fix entirely, a wrong `action` costs one nudge round. |
| `DECISION_COMPLETION_MODEL` | `decision_completion_model` | *empty* | The completion judgement — "did the tool calls leave the action undone?" — is a SECOND guard, for a shape never observed in practice: it fires only on a turn that already needed … |
| `DECISION_OUTSTANDING_THRESHOLD` | `decision_outstanding_threshold` | `0.4` | Confidence above which the completion judgement counts as `outstanding`. |
| `DECISION_TIMEOUT` | `decision_timeout` | `10.0` | Per-judgement timeout. The decision model answers in ~70 ms (measured above), so this only bounds a wedged call — it is never the slow path. |
| `STREAMING_ENABLED` | `streaming_enabled` | `True` | Streaming responses (SSE) - enabled by default |
| `RETRIEVAL_MIN_DISTANCE` | `retrieval_min_distance` | `0.7` | Retrieval: max vector distance for direct candidate frames (sqlite-vec cosine, 0-2). Lower = stricter similarity. |
| `RETRIEVAL_EPISODE_LIMIT` | `retrieval_episode_limit` | `5` | Max past-conversation turns injected per retrieval cycle (semantic episode recall). Owner-scoped, current session excluded. |
| `VERBATIM_HISTORY_TURNS` | `verbatim_history_turns` | `6` | Turns of the current session carried verbatim as chat history. This is also the window excluded from episode recall (those turns are already in the prompt, so re-injecting them is … |
| `MAX_SYSTEM_PROMPT_CHARS` | `max_system_prompt_chars` | `12000` | System prompt budget (context window protection) Limits total prompt chars before LLM call; truncates least-relevant first |
| `MAX_SEARCH_RESULTS_IN_PROMPT` | `max_search_results_in_prompt` | `3` | Search results injected per turn. Each carries a title, URL and snippet, so this is a prompt-budget number rather than a retrieval one. |
| `MAX_FRAMES_IN_PROMPT` | `max_frames_in_prompt` | `10` | Peak measured in assistant/experiments/frame_budget: recall rises to 0.697 at 10 frames and falls to 0.636 at 20 and 40, and max_system_prompt_chars starts truncating memory at … |
| `MAX_EPISODES_IN_PROMPT` | `max_episodes_in_prompt` | `10` | Past-conversation turns injected per retrieval cycle, alongside `retrieval_episode_limit` (which bounds the candidate pool this draws from). |
| `MAX_EPISODE_DIGEST_CHARS` | `max_episode_digest_chars` | `240` | Characters kept per episode digest before it is truncated for the prompt. |
| `CANONICAL_NAME_DISTANCE` | `canonical_name_distance` | `0.1` | Canonical frame resolution (Phase 9A): max embedding distance at which a near-duplicate name reuses an existing frame instead of creating one. |
| `CONSOLIDATION_NAME_DISTANCE` | `consolidation_name_distance` | `0.15` | Consolidation merge pass (Phase 9B): embedding gate for the offline dedup job. Calibrated against the live corpus: true duplicates sit at cosine distance < 0.17, unrelated … |
| `CONSOLIDATION_INTERVAL_HOURS` | `consolidation_interval_hours` | `6` | Memory consolidation ("dreaming") in the scheduler loop: merge duplicate frames + strengthen episode-backed associations. |
| `CONSOLIDATION_MAX_MERGES_PER_RUN` | `consolidation_max_merges_per_run` | `10` | Circuit breaker for unattended runs: if a pass plans more merges than this, it writes nothing and logs for manual review instead. |
| `EMBEDDING_TOPUP_INTERVAL_HOURS` | `embedding_topup_interval_hours` | `6` | Re-index turns and frames whose embeddings are missing or stale. Cheap, non-destructive, and the thing that most benefits from running often, so it is separate from consolidation … |
| `BACKUP_INTERVAL_HOURS` | `backup_interval_hours` | `12` | Periodic brain snapshot, on its own clock so backup count does not scale with how often merges happen. |
| `OLLAMA_TLS_CERT` | `ollama_tls_cert` | *empty* | TLS verification (defense-in-depth for local services) Set to path of CA cert if Ollama/SearXNG use self-signed TLS |
| `WHISPER_MODEL` | `whisper_model` | `base` | Voice transcription (optional - requires faster-whisper) |
| `WHISPER_DEVICE` | `whisper_device` | `cpu` | `cpu` or `cuda`. The image ships no GPU runtime, so cpu is the working value. |
| `WHISPER_DOWNLOAD_ROOT` | `whisper_download_root` | `/app/.cache/whisper` | model cache dir |
| `WHISPER_LANGUAGE` | `whisper_language` | `en` | ISO code; "" = auto-detect |
| `ASSISTANT_NAME` | `assistant_name` | `Cognitive Assistant` | Fallback display name until the user sets the assistant's identity name. |
| `SUMMARIZATION_ENABLED` | `summarization_enabled` | `True` | Background summarization (episodic -> semantic compression) |
| `SUMMARIZATION_INTERVAL_HOURS` | `summarization_interval_hours` | `6` | 0 disables the timer, matching the other interval settings. |
| `SUMMARIZATION_MIN_TURNS` | `summarization_min_turns` | `10` | A session must hold at least this many turns before it is worth compressing. |
| `SUMMARIZATION_MAX_SESSIONS_PER_RUN` | `summarization_max_sessions_per_run` | `5` | Circuit breaker: how many sessions one pass may compress before stopping. |
| `SUMMARIZATION_MAX_CHARS` | `summarization_max_chars` | `4000` | Cap on the summary text itself, so a compression pass cannot grow the brain. |
| `SUMMARIZATION_TIMEOUT_SECONDS` | `summarization_timeout_seconds` | `60` | Per-session LLM timeout for a compression call. |
| `WORKING_MEMORY_MAX_SIZE` | `working_memory_max_size` | `50` | Working memory (LRU cache for retrieval bias) max entries in working memory |
| `WORKING_MEMORY_BOOST` | `working_memory_boost` | `1.5` | relevance multiplier for working memory frames |
| `SCHEDULER_ENABLED` | `scheduler_enabled` | `True` | Scheduled tasks (runs as background task inside the backend) |
| `DAILY_TASKS_TIME` | `daily_tasks_time` | `09:00` | The daily list: one wake-up time for all user tasks. Tasks repeat daily until the user stops them, or run once at the next tick. HH:MM, 24h |
| `DAILY_TASKS_TZ` | `daily_tasks_tz` | *empty* | IANA zone; empty = TZ env or host-local |
| `SCHEDULED_TASK_TIMEOUT_SECONDS` | `scheduled_task_timeout_seconds` | `900.0` | Ceiling for one interactive run-now (the `run_scheduled_task` tool), which executes the full cognitive loop: routing, a forced search, the tool loop, and generation. |
