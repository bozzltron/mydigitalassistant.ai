import logging
import re
from collections.abc import AsyncGenerator
from typing import Literal

import httpx
from pydantic import BaseModel

from assistant.backend.retry import retry_transient
from assistant.backend.timeutil import current_datetime_str

logger = logging.getLogger(__name__)


async def _post_json(client: httpx.AsyncClient, path: str, payload: dict) -> dict:
    """POST JSON and return the parsed body, raising on a non-2xx status.

    Kept as a named function so ``retry_transient`` can call it again from
    scratch on a transient failure.
    """
    response = await client.post(path, json=payload)
    response.raise_for_status()
    return response.json()

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)
_THINK_OPEN_RE = re.compile(r"<think>(.*)$", re.DOTALL)


def split_thinking(content: str) -> tuple[str, str]:
    """Separate inline ``<think>`` blocks from the visible answer.

    Returns ``(clean_content, thinking)``. Handles multiple blocks, an unclosed
    trailing block (model cut off mid-think), and content without any tags.
    """
    if "<think>" not in content:
        return content, ""

    thinking_parts: list[str] = []

    def _collect(m: re.Match[str]) -> str:
        thinking_parts.append(m.group(1).strip())
        return ""

    clean = _THINK_BLOCK_RE.sub(_collect, content)

    # Unclosed block: everything after a leftover <think> is reasoning.
    if "<think>" in clean:
        m = _THINK_OPEN_RE.search(clean)
        if m:
            thinking_parts.append(m.group(1).strip())
        clean = clean[: clean.index("<think>")]

    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, "\n\n".join(p for p in thinking_parts if p)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    name: str | None = None  # tool name on role="tool" messages
    # Echoed assistant turn when the model requested tool calls; passed
    # through verbatim in payloads, never parsed back.
    tool_calls: list[dict] | None = None
    # Transient base64 images on the current user turn for vision models
    # (Ollama's message `images` field). Never persisted in episodes/memory.
    images: list[str] | None = None

    def __getitem__(self, key: str):
        """Allow dict-style access for test compatibility."""
        return getattr(self, key)

    def get(self, key: str, default=None):
        """Allow dict-style .get() for test compatibility."""
        return getattr(self, key, default)


# Emitted when a tool-loop generation produces neither text nor a tool call,
# even after a compacted retry. The old wording ("I'm not sure how to respond.")
# described the symptom as a comprehension failure; the real cause is a context
# window that filled with prompt and left no room for the answer.
EMPTY_GENERATION_FALLBACK = (
    "I wasn't able to finish that answer — my working context filled up before "
    "I could respond. Try asking again, or break the request into smaller parts."
)


def compact_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Drop history and prior tool chatter, keeping the system prompt and the
    most recent user turn.

    Used only when a generation came back empty, which on this stack means the
    prompt filled the model's context window (llama-server reports truncated=1,
    Ollama reports done_reason="length"). The system prompt and tool schemas are
    the fixed cost; history is the only part we can give back.
    """
    system = [m for m in messages if m.role == "system"][:1]
    user = [m for m in messages if m.role == "user"][-1:]
    compact = system + user
    return compact or messages[-1:]


class ToolCall(BaseModel):
    """A tool invocation requested by the model (Ollama native tools API)."""
    name: str
    arguments: dict = {}


class ChatResponse(BaseModel):
    content: str
    model: str
    done: bool
    thinking: str = ""
    tool_calls: list[ToolCall] = []
    # Ollama's stop reason: "stop" (natural end), "length" (hit the generation
    # or context ceiling), "load". Empty on servers that omit it. "length" with
    # empty content is the signature of a prompt that filled the context window
    # and left no room to answer.
    done_reason: str = ""
    # Ollama's token counts for this call. `prompt_eval_count` is the measured
    # prompt size -- the number the tool loop's window budget needs, and the one
    # `context_stats` (which logs only the system prompt) cannot see.
    prompt_eval_count: int = 0
    eval_count: int = 0


class ChatChunk(BaseModel):
    """A single chunk from a streaming chat response."""
    content: str = ""
    model: str = ""
    done: bool = False
    thinking: str = ""
    tool_calls: list[ToolCall] = []


class EmbeddingResponse(BaseModel):
    embedding: list[float]
    model: str


COMPUTE_SYSTEM_PROMPT = """You are a computation engine.
Execute the user's mathematical request by writing and running Python code.
Available: math, statistics, decimal, fractions, numpy.
NOT installed: scipy, sympy, pandas -- never import them. Compute the result directly
with the standard library or numpy instead (a definite integral can be summed
numerically; an IRR can be found by bisection; a binomial probability is
math.comb * p**k * (1-p)**(n-k)).
numpy is 2.x, so names removed in numpy 2 (np.irr, np.float_, np.NaN, ...) do not exist
either.
Return ONLY the tool call to execute_python with the code.
The system will return the result; you then formulate the final answer."""


def _message_payload(message: ChatMessage) -> dict:
    """Serialize a chat message, omitting absent images so text turns stay unchanged."""
    data = message.model_dump()
    if not data.get("images"):
        data.pop("images", None)
    return data


class OllamaClient:
    """Async client for local Ollama server. No external calls.

    Model roles (Phase 6 fleet):
    - chat_model: user-facing responses; thinking-capable models accept think=True
    - utility_model: extraction + task-routing fallback
    - embedding_model: frame/query embeddings
    - coder_model: reserved for tool codegen (M5); empty = fall back to chat_model
    - math_model: dedicated computation model with Python tool execution
    - tools_model: fast function-calling model (Performance phase)
    - max_model: max-intelligence escalation tier (M6) — 27B-class brain loaded
      on demand with a short keep_alive, never resident next to the warm set.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        chat_model: str = "qwen4:35b-a3b-q4_K_M",
        utility_model: str = "qwen3.5:4b",
        embedding_model: str = "qwen3-embedding:0.6b",
        coder_model: str = "",
        math_model: str = "",
        math_num_ctx: int = 16384,
        math_keep_alive: str = "10m",
        timeout: float = 120.0,
        verify_tls: bool | str = True,
        chat_num_ctx: int = 16384,
        utility_num_ctx: int = 4096,
        keep_alive: str = "30m",
        tools_model: str = "qwen4:35b-a3b-q4_K_M",
        tools_num_ctx: int = 16384,
        tools_keep_alive: str = "-1",
        max_model: str = "",
        max_num_ctx: int = 16384,
        max_keep_alive: str = "10m",
    ):
        self.base_url = base_url.rstrip("/")
        self.chat_model = chat_model
        self.utility_model = utility_model
        self.embedding_model = embedding_model
        self.coder_model = coder_model
        self.math_model = math_model
        self.math_num_ctx = math_num_ctx
        self.math_keep_alive = math_keep_alive
        self.timeout = timeout
        self.verify_tls: bool | str = verify_tls
        self.chat_num_ctx = chat_num_ctx
        self.utility_num_ctx = utility_num_ctx
        # How long Ollama keeps a model loaded after a request. Reloading the
        # 27B chat model costs tens of seconds, so household-style intermittent
        # use pays a huge tax without this (default 5m evicts between turns).
        self.keep_alive = keep_alive
        # Tools model (dedicated fast function-calling model)
        self.tools_model = tools_model
        self.tools_num_ctx = tools_num_ctx
        self.tools_keep_alive = tools_keep_alive
        # Max-intelligence escalation tier (loaded on demand, short keep_alive)
        self.max_model = max_model
        self.max_num_ctx = max_num_ctx
        self.max_keep_alive = max_keep_alive
        self._client: httpx.AsyncClient | None = None
        self._capabilities_cache: dict[str, list[str]] = {}
        # Cache query->embedding to avoid recomputing the same embedding
        self._embed_cache: dict[str, list[float]] = {}
        self._cache_max_size = 128

    def _keep_alive_for(self, model: str | None) -> str | int:
        """Resolve the keep_alive that applies to a specific model.

        Per-model keep_alive lets on-demand tiers (math, max-intelligence)
        evict themselves instead of squatting on RAM next to the warm set.
        """
        if model == self.max_model and self.max_model:
            return self._normalize_keep_alive(self.max_keep_alive)
        if model == self.math_model and self.math_model:
            return self._normalize_keep_alive(self.math_keep_alive)
        if model == self.tools_model and self.tools_model:
            return self._normalize_keep_alive(self.tools_keep_alive)
        return self._normalize_keep_alive(self.keep_alive)

    def _num_ctx_for(self, model: str) -> int:
        """Resolve the context window that applies to a specific model.

        A model is one loaded runner, so roles that share a model must share a
        context window. ``tools_model`` defaults to ``chat_model``, and the tool
        loop carries the system prompt + every tool schema + history — the
        largest prompt in the system — so when the two are the same model the
        tool loop uses the chat window, not ``tools_num_ctx``. ``tools_num_ctx``
        applies only to a *distinct* tools model; otherwise the same model would
        be loaded twice at two different context sizes.
        """
        if model == self.utility_model:
            return self.utility_num_ctx
        if self.math_model and model == self.math_model:
            return self.math_num_ctx
        if self.max_model and model == self.max_model:
            return self.max_num_ctx
        if model == self.tools_model and self.tools_model != self.chat_model:
            return self.tools_num_ctx
        return self.chat_num_ctx

    def context_window(self, model: str | None = None) -> int:
        """The context window (resolved `num_ctx`) that applies to `model`.

        Public so the tool loop can report its peak prompt against the window it
        was measured in -- the two numbers the context meter shows together.
        """
        return self._num_ctx_for(model or self.chat_model)

    @staticmethod
    def _normalize_keep_alive(value: str | int) -> str | int:
        """Normalize a keep_alive config value into an Ollama API value."""
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.lstrip("-").isdigit() and stripped not in ("", "-"):
                n = int(stripped)
                if n < 0:
                    return n
                return f"{n}s"
        return value

    def _keep_alive_param(self) -> str | int:
        """Normalize the keep_alive config into an Ollama API value.

        Ollama accepts duration strings ("30m", "-1s") or plain integers
        (nanoseconds; negative = never unload). A bare string like "-1" or
        "0" fails server-side with 'missing unit in duration', and a positive
        bare integer would mean nanoseconds (≈ unload immediately) — neither
        matches intent, so bare integers are rewritten here:
          negative -> JSON number (never unload), positive -> "<n>s".
        """
        return self._normalize_keep_alive(self.keep_alive)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                verify=self.verify_tls,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "OllamaClient":
        await self._get_client()
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    async def health_check(self) -> bool:
        """Returns True if Ollama is reachable."""
        try:
            client = await self._get_client()
            r = await client.get("/api/tags")
            return r.status_code == 200
        except Exception:
            return False

    async def model_capabilities(self, model: str | None = None) -> list[str]:
        """Return capability labels (e.g. ["thinking", "tools"]) for a model.

        Results are cached per model. **Only a successful probe is cached.** A
        failed probe (Ollama restarting, transient network error) returns an
        empty list for this call but is retried next time — otherwise one
        transient failure would silently drop `think=True` and report
        `supports_tools() == False` for the rest of the process's life.
        """
        model = model or self.chat_model
        if model in self._capabilities_cache:
            return self._capabilities_cache[model]
        try:
            client = await self._get_client()
            r = await client.post("/api/show", json={"model": model})
            r.raise_for_status()
            caps = list(r.json().get("capabilities", []))
        except Exception as e:
            logger.debug("capability probe failed for %s (%s); not caching", model, e)
            return []
        self._capabilities_cache[model] = caps
        return caps

    async def supports_thinking(self, model: str | None = None) -> bool:
        """True if the model advertises the 'thinking' capability."""
        try:
            return "thinking" in await self.model_capabilities(model)
        except Exception:
            return False

    async def supports_tools(self, model: str | None = None) -> bool:
        """True if the model advertises the 'tools' capability."""
        return "tools" in await self.model_capabilities(model)

    async def _execute_python_subprocess(self, code: str, timeout: int) -> str:
        """Run model-authored Python in a subprocess. NOT a security sandbox.

        This executes arbitrary code with the backend's own privileges. There is
        no namespace isolation, no filesystem restriction, no seccomp, no memory
        cap, and no network block -- a `socket` import works. It is called with
        model-generated code, and in the orchestrator's reasoning path with the
        raw user message as the model's input, so treat its output as untrusted
        and its *execution* as a trust decision, not a containment boundary.

        The previous name (`_execute_python_sandboxed`) and docstring claimed
        "no network, limited imports". The `allowed_imports` block below is a
        *prefix* prepended to the file: it makes numpy/sympy/sp/stats convenient
        and removes nothing (verified -- `import socket` still succeeds). The
        name was the actual defect: a function whose name asserts a security
        property it does not have invites callers to trust it.

        What this does enforce:
        - A wall-clock timeout, with the whole process *group* killed, so a
          grandchild spawned by the code cannot outlive the call.
        - A minimal environment (PATH only). It previously passed
          `{**os.environ}`, which in the deployed container includes `DB_KEY`
          (the SQLCipher key for the user's brain) and `BRAVE_API_KEY`; model
          code could read and exfiltrate them.
        - No `PYTHONPATH`, so user site-packages are not importable.

        Runs off the event loop: a `subprocess.run` here blocked the whole
        server for up to `timeout` seconds, stalling every other request.

        Args:
            code: Python source. Untrusted.
            timeout: wall-clock seconds before the process group is killed.

        Returns:
            Combined stdout/stderr, each shaped as before; a timeout is returned
            as an "Error: ..." string rather than raised, matching the previous
            contract so callers need no change.
        """
        import asyncio
        import os
        import tempfile

        # Convenience prefix, not a restriction. Presented to the model so it can
        # use these without importing them itself.
        allowed_imports = """
import math, statistics, random, decimal, fractions
import itertools, functools, collections, datetime, typing
try: import numpy as np
except: pass
try: import scipy.stats as stats
except: pass
try: import sympy as sp
except: pass
try: import pandas as pd
except: pass
"""
        full_code = allowed_imports + "\n" + code

        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(full_code)
            tmp_path = f.name

        # Do not inherit the backend's environment: it carries the DB encryption
        # key and the optional Brave API key. PATH is enough to find python3.
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}

        try:
            proc = await asyncio.create_subprocess_exec(
                "python3",
                tmp_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                # Own process group, so a timeout can kill the whole tree rather
                # than just the interpreter that spawned it.
                start_new_session=True,
                cwd=tempfile.gettempdir(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except TimeoutError:
                self._kill_process_group(proc)
                # Reap the child. Without this the transport is garbage
                # collected after the loop closes and asyncio complains; more
                # importantly, an unreaped child is a zombie.
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except (TimeoutError, ProcessLookupError):
                    pass
                return f"Error: Execution timed out after {timeout}s"

            output = stdout.decode("utf-8", errors="replace")
            err = stderr.decode("utf-8", errors="replace")
            if err:
                output += f"\nSTDERR: {err}"
            if proc.returncode != 0:
                output += f"\nExit code: {proc.returncode}"
            return output
        except Exception as e:
            return f"Error: {e}"
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    @staticmethod
    def _kill_process_group(proc) -> None:
        """Kill a subprocess and everything it spawned, then reap it.

        `proc.kill()` signals only the direct child. Code that forks (or a
        library that shells out) would survive the timeout and keep running. The
        child was started with `start_new_session=True`, so its pid is also its
        process-group id.
        """
        import os
        import signal

        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            # Already gone, or no permission to signal the group; fall back.
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass

    async def execute_python(self, code: str, timeout: int = 30) -> str:
        """
        Execute Python code via math model with tool calling.
        Returns stdout/stderr as string.
        """
        if not self.math_model:
            raise ValueError("MATH_MODEL not configured")

        # Check capability
        if not await self.supports_tools(self.math_model):
            raise ValueError(f"Model {self.math_model} does not support tool calling")

        # Build tool definition for Python execution
        python_tool = {
            "type": "function",
            "function": {
                "name": "execute_python",
                "description": (
                    "Execute Python code and return stdout/stderr. "
                    "Use for math, statistics, financial calculations, symbolic manipulation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "description": "Python code to execute"},
                        "timeout": {
                            "type": "integer",
                            "default": 30,
                            "description": "Execution timeout in seconds"
                        }
                    },
                    "required": ["code"]
                }
            }
        }

        # System prompt for math model. The availability claims are asserted against
        # reality by test_compute_prompt.py: this prompt once promised scipy, sympy and
        # pandas, none of which is installed, so every hard-math call died on
        # ModuleNotFoundError and the model was punished for following instructions.
        system = ChatMessage(role="system", content=COMPUTE_SYSTEM_PROMPT)

        user = ChatMessage(role="user", content=code)

        response = await self.chat(
            [system, user],
            model=self.math_model,
            tools=[python_tool],
            tool_choice="required",
            think=False,
            num_ctx=self.math_num_ctx,
            temperature=0.0,
        )

        if response.tool_calls:
            call = response.tool_calls[0]
            # Executed locally with the backend's privileges; see the method
            # docstring -- this is NOT a containment boundary.
            return await self._execute_python_subprocess(
                call.arguments.get("code", ""), timeout
            )

        raise RuntimeError("Math model did not invoke execute_python tool")

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        format: str | None = None,  # "json" for structured output
        stream: bool = False,
        think: bool | None = None,
        num_predict: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        num_ctx: int | None = None,
    ) -> ChatResponse:
        """Send chat completion request. Uses chat_model by default.

        think: for thinking-capable models, request/suppress a reasoning chain
        via Ollama's per-request flag. None leaves the server default in charge.
        tools: Ollama native tools API — list of {"type": "function",
        "function": {name, description, parameters}} defs. Requested calls come
        back on ChatResponse.tool_calls.
        num_ctx: context window override. None auto-selects by role via
        _num_ctx_for (plan §4.4: never let Ollama's 32K default inflate KV
        allocation). Roles that share a model share its window.
        """
        model = model or self.chat_model
        client = await self._get_client()
        payload: dict = {
            "model": model,
            "messages": [_message_payload(m) for m in messages],
            "stream": stream,
            "keep_alive": self._keep_alive_for(model),
            "options": {"temperature": temperature},
        }
        if format:
            payload["format"] = format
        if think is not None:
            # Capability-gated thinking: don't send think=True to models that
            # can't reason. But think=False must ALWAYS reach the server —
            # dropping it lets a thinking-capable model run its default
            # reasoning pass, which under format="json" can return done=True
            # with empty content (extraction bug: 3 attempts, ~60s each, all
            # empty on qwen3.5:4b).
            if think and not await self.supports_thinking(model):
                logger.warning(
                    "Model %s does not support 'thinking' capability; ignoring think=True",
                    model,
                )
                think = False
            payload["think"] = think
        if num_predict is not None:
            payload["options"]["num_predict"] = num_predict
        if num_ctx is None:
            num_ctx = self._num_ctx_for(model)
        if num_ctx:
            payload["options"]["num_ctx"] = num_ctx
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        r = await retry_transient(
            lambda: _post_json(client, "/api/chat", payload),
            label=f"ollama chat ({model})",
        )
        content = r["message"]["content"]
        # Structured field when available; otherwise parse inline <think> tags.
        thinking = r["message"].get("thinking") or ""
        if not thinking:
            content, thinking = split_thinking(content)
        tool_calls = [
            ToolCall(
                name=tc.get("function", {}).get("name", ""),
                arguments=tc.get("function", {}).get("arguments") or {},
            )
            for tc in r["message"].get("tool_calls") or []
        ]
        return ChatResponse(
            content=content,
            model=r["model"],
            done=r.get("done", True),
            thinking=thinking,
            tool_calls=tool_calls,
            done_reason=r.get("done_reason") or "",
            prompt_eval_count=int(r.get("prompt_eval_count") or 0),
            eval_count=int(r.get("eval_count") or 0),
        )

    async def chat_stream(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        num_ctx: int | None = None,
    ) -> AsyncGenerator[ChatChunk, None]:
        """Send streaming chat completion request. Yields ChatChunk for each token.

        Same parameters as chat(), but returns an async generator of ChatChunk.
        The final chunk has done=True.
        """
        model = model or self.chat_model
        client = await self._get_client()
        payload: dict = {
            "model": model,
            "messages": [_message_payload(m) for m in messages],
            "stream": True,
            "keep_alive": self._keep_alive_for(model),
            "options": {"temperature": temperature},
        }
        if format:
            payload["format"] = format
        if think is not None:
            if think and not await self.supports_thinking(model):
                logger.warning(
                    "Model %s does not support 'thinking' capability; ignoring think=True",
                    model,
                )
                think = False
            payload["think"] = think
        if num_predict is not None:
            payload["options"]["num_predict"] = num_predict
        if num_ctx is None:
            num_ctx = self._num_ctx_for(model)
        if num_ctx:
            payload["options"]["num_ctx"] = num_ctx
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice

        async with client.stream("POST", "/api/chat", json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                import json
                data = json.loads(line)
                message = data.get("message", {})
                content = message.get("content", "")
                thinking = message.get("thinking") or ""
                if not thinking and "thinking" not in message:
                    content, thinking = split_thinking(content)
                tool_calls = [
                    ToolCall(
                        name=tc.get("function", {}).get("name", ""),
                        arguments=tc.get("function", {}).get("arguments") or {},
                    )
                    for tc in message.get("tool_calls") or []
                ]
                chunk = ChatChunk(
                    content=content,
                    model=data.get("model", model),
                    done=data.get("done", False),
                    thinking=thinking,
                    tool_calls=tool_calls,
                )
                yield chunk
                if chunk.done:
                    break

    async def embed_one(self, text: str) -> list[float]:
        """Embed a single string, returning the bare vector.

        `embed` returns an `EmbeddingResponse` and a union type, so every caller
        that wants one vector ends up writing the same three-line closure. The
        store's `embed_frames` wants exactly this shape.
        """
        resp = await self.embed(text)
        assert not isinstance(resp, list)  # text is a str, never a list
        return resp.embedding

    async def embed(
        self,
        text: str | list[str],
        model: str | None = None,
    ) -> EmbeddingResponse | list[EmbeddingResponse]:
        """Generate embedding(s) for text. Accepts single string or list."""
        model = model or self.embedding_model

        # Handle list input
        if isinstance(text, list):
            return await self._embed_batch(text, model)

        # Single string (existing logic with cache)
        cache_key = f"{model}:{text}"
        if cache_key in self._embed_cache:
            cached = self._embed_cache[cache_key]
            # Trim cache if it grows too large
            if len(self._embed_cache) > self._cache_max_size:
                # Remove oldest entries (simple FIFO-like trim)
                keys = list(self._embed_cache.keys())[:-self._cache_max_size // 2]
                for k in keys:
                    self._embed_cache.pop(k, None)
            return EmbeddingResponse(embedding=cached, model=model)

        client = await self._get_client()
        payload = {"model": model, "prompt": text, "keep_alive": self._keep_alive_param()}
        data = await retry_transient(
            lambda: _post_json(client, "/api/embeddings", payload),
            label=f"ollama embed ({model})",
        )
        embedding = data["embedding"]
        # Cache the result (evict if needed)
        self._embed_cache[cache_key] = embedding
        if len(self._embed_cache) > self._cache_max_size:
            keys = list(self._embed_cache.keys())[:-self._cache_max_size // 2]
            for k in keys:
                self._embed_cache.pop(k, None)
        return EmbeddingResponse(embedding=embedding, model=model)

    async def _embed_batch(
        self, texts: list[str], model: str
    ) -> list[EmbeddingResponse]:
        """Batch embedding via sequential Ollama calls (no batch support in single request)."""
        cache_keys = [f"{model}:{t}" for t in texts]

        # Check cache for all
        cached = {}
        uncached_texts = []
        uncached_indices = []
        for i, (t, k) in enumerate(zip(texts, cache_keys, strict=True)):
            if k in self._embed_cache:
                cached[i] = self._embed_cache[k]
            else:
                uncached_texts.append(t)
                uncached_indices.append(i)

        if not uncached_texts:
            # All cached - return without calling API
            return [
                EmbeddingResponse(embedding=cached[i], model=model) for i in range(len(texts))
            ]

        # Need API calls - get client now
        client = await self._get_client()

        # Sequential requests (Ollama /api/embeddings doesn't support batch prompt)
        results: list[EmbeddingResponse | None] = [None] * len(texts)
        
        for idx, text in zip(uncached_indices, uncached_texts, strict=True):
            payload = {"model": model, "prompt": text, "keep_alive": self._keep_alive_param()}
            data = await retry_transient(
                lambda p=payload: _post_json(client, "/api/embeddings", p),
                label=f"ollama embed ({model})",
            )
            embedding = data["embedding"]
            self._embed_cache[cache_keys[idx]] = embedding
            results[idx] = EmbeddingResponse(embedding=embedding, model=model)

        for idx, emb in cached.items():
            results[idx] = EmbeddingResponse(embedding=emb, model=model)

        # Trim cache
        if len(self._embed_cache) > self._cache_max_size:
            keys = list(self._embed_cache.keys())[:-self._cache_max_size // 2]
            for k in keys:
                self._embed_cache.pop(k, None)

        return results  # type: ignore


def system_prompt_overhead(
    task_type: str,
    plan_instructions: str = "",
    self_context: str = "",
) -> int:
    """Chars build_system_prompt spends on everything except memory context.

    Callers use this to hand format_memory_context a real allowance rather than
    guessing a reserve for the persona and task-guidance prefix, which grows
    with the plan and with self_context. Measuring beats a magic number: a
    guessed reserve either truncates memory that would have fit, or lets memory
    overrun and get cut by the caller's flat character limit.
    """
    return len(build_system_prompt("", task_type, plan_instructions, self_context))


# The tool loop's contract, stated once. A message with no tool call ends the turn
# as the final answer, so a model that narrates an action ("let me write that
# now") performs nothing — a live session created no file across three attempts
# for exactly that reason. The loop cannot tell a promise from an answer, and
# scripting that detection would be a guess about phrasing; telling the model the
# contract is the model-first fix.
_TOOL_CONTRACT = """\
You act by calling tools. A message with no tool call ends your turn and is taken
as your final answer — nothing runs after it. When the user asks for a file to be
created, read, changed, renamed, or deleted — a direct request ("write the file")
or a stated goal ("we want to create X") — call the tool in that same message,
using a sensible default. Do not announce it ("I'll now…"), do not ask whether to
proceed, and do not ask what it should contain first: make the file, then offer to
adjust it. Ask a question only if you genuinely cannot proceed without an answer."""


_MATH_NOTATION_RULE = """
**Math notation.** When showing mathematics, use TeX delimiters: $...$ for
inline math and $$...$$ for display math (fractions, powers, roots, Greek
letters, sums, matrices). Use plain text/Unicode when TeX is not needed. Keep
currency amounts as plain text (for example $5) and never wrap currency in math
delimiters."""


_MEMORY_AUTHORITY_RULE = """
**Memory is the current state; the transcript is history.** A fact in the memory
state is the value now: the memory layer has already decided between competing
statements in this conversation and recorded which one won. An earlier message
that says something different is the statement memory superseded — not a
competing claim, and not something to offer the user as equally current.
Answer with the memory value.

Do not re-derive which statement is the latest by reading the conversation in
order. You will mis-order it, and re-deciding is not your job: it has been done,
and the record of it is the value you were given. Say that a value was updated
rather than narrating a "back-and-forth" you have reconstructed.

The one exception is memory that genuinely holds two values for the same fact:
then say which one is current and offer to reconcile them."""


_TIME_VALIDITY_RULE = """
**Time and memory.** Memory facts are stamped with the date they were observed
("as of YYYY-MM-DD"). A claim about something that changes on a period — today's
image, a price, a score, the weather, a schedule, "the latest" anything — is only
valid for the date it was observed. When the period the user is asking about does
not cover that date, say what you have *with* its date and get the current value
instead of presenting the old one as current. Stable facts (a birth date, a
definition, a preference) do not expire; do not hedge them with dates."""


def build_system_prompt(
    memory_context: str,
    task_type: str,    # "functional" | "introspective"
    planinstructions: str = "",
    self_context: str = "",
    current_datetime: str | None = None,
    include_time_rule: bool = True,
    include_memory_authority_rule: bool = True,
) -> str:
    """Build a system prompt that injects structured memory context.

    Sections are ordered stable-first, volatile-last: persona and task
    guidance rarely change between turns, while the clock and memory state change
    every turn. Keeping the volatile material at the end lets Ollama's prompt
    cache reuse the prefill of the stable prefix on consecutive turns, which saves
    tens of seconds per turn on large local models.

    planinstructions: additional instructions from the reasoner's Plan,
    e.g. citation requirements, memory-sufficiency caveats, search directives.
    self_context: the agent's own identity facts (name, working agreements),
    always included when available so responses stay consistent with them.
    current_datetime: the current date/time line. ``None`` computes it (the
    production default); a string pins it for tests; ``""`` omits the line.
    include_time_rule: the "time and memory" paragraph. On in production;
    ``False`` exists for `experiments/temporal_validity*`, which measured the
    rule's effect against a prompt without it.
    include_memory_authority_rule: the "memory over transcript" paragraph. On in
    production; ``False`` exists so its effect can be measured the same way.
    """
    if self_context:
        persona = f"""You are a personal cognitive assistant with a structured memory system.

Who you are (from your own memory — treat as always true):
{self_context}

Match reply length and structure to the question: answer short factual
questions briefly in plain prose; reserve lists, headers, and tables for
answers that genuinely need them."""
    else:
        persona = """You are a cognitive digital assistant with a structured memory system.

Match reply length and structure to the question: answer short factual
questions briefly in plain prose; reserve lists, headers, and tables for
answers that genuinely need them."""

    parts: list[str] = [persona, _TOOL_CONTRACT, _MATH_NOTATION_RULE]
    if include_time_rule:
        parts.append(_TIME_VALIDITY_RULE)
    if include_memory_authority_rule:
        parts.append(_MEMORY_AUTHORITY_RULE)
    if task_type == "introspective":
        parts.append("""
For this query, the user is asking about YOUR memory or knowledge. You must:
1. Ground your answer ONLY in the retrieved memory state below.
2. Cite specific frames/slots/episodes when relevant (frame IDs if available).
3. If the memory doesn't contain the answer, say so clearly — do not hallucinate.
4. Be honest about uncertainty (low-confidence slots).
5. Cite the frame/slot that holds the CURRENT value. Episode content explains
   provenance — when and how you learned it — and must never be presented over a
   slot that holds a newer value: an episode is what was said, a slot is what was
   concluded, and the slot is what the user asked for.

Tool chaining examples:
- User: "what files do I have?" → list_files()
- User: "read my budget.csv" → 
    1. glob("**/budget.csv") to find exact path
    2. read_file(path="path/to/budget.csv")
- User: "create a todo list" → write_file(path="notes/todo.txt", content="...")
- User: "add item to todo.txt" →
    1. read_file(path="notes/todo.txt")
    2. edit_file(path="notes/todo.txt", old_text="...", new_text="...")
- User: "delete old notes" → glob("notes/*.txt") → delete_file() for each
- User: "rename that file to X" → rename_file(path="old.txt", new_name="X.txt")
- User: "what do you know about project X?" → recall(query="project X")

Uploaded files: when memory mentions an uploaded file, read its actual contents
with read_file — pass the exact file name as `path`, or the `file_<name>` frame
as `frame_name`. A preview shown in memory is a hint, never the full contents.

Respond conversationally as a helpful assistant.""")
    else:
        parts.append("""**Guidelines:**
- Answer from the retrieved memory state when relevant.
- If the memory state contains partial information, acknowledge gaps.
- If search results are provided, ground your answer in both memory AND search results.
- Only cite sources if a Search Results section is present.
  Do NOT fabricate URLs or source references.
- Never fabricate facts, URLs, or citations that are not explicitly in the provided search results.
- **When the user asks you to transform content they gave you** — sort it, rank it,
  summarise it, compare it, rewrite it — that content is the *subject* of the request.
  Use it. A web search may add context to it, but it must never stand in for it or
  become the subject of your answer. If the content is in the conversation or in the
  memory state, work from that; if you cannot find it, say so rather than answering
  about something else.
- The user is authoritative about their own world (their intent, preferences,
  possessions, plans, and anything they supply). Search is authoritative about the
  external world. If the two disagree, prefer the user's own statement about
  themselves, and say plainly when the external source differs.

Tool chaining examples:
- User: "what files do I have?" → list_files()
- User: "read my budget.csv" → 
    1. glob("**/budget.csv") to find exact path
    2. read_file(path="path/to/budget.csv")
- User: "create a todo list" → write_file(path="notes/todo.txt", content="...")
- User: "add item to todo.txt" →
    1. read_file(path="notes/todo.txt")
    2. edit_file(path="notes/todo.txt", old_text="...", new_text="...")
- User: "delete old notes" → glob("notes/*.txt") → delete_file() for each
- User: "rename that file to X" → rename_file(path="old.txt", new_name="X.txt")
- User: "what do you know about project X?" → recall(query="project X")

Uploaded files: when memory mentions an uploaded file, read its actual contents
with read_file — pass the exact file name as `path`, or the `file_<name>` frame
as `frame_name`. A preview shown in memory is a hint, never the full contents.

Respond conversationally and helpfully.""")

    if planinstructions:
        parts.append(planinstructions)

    # The clock, then memory: both change every turn, so both sit after the stable
    # prefix. The datetime line is short and fixed-length, and it is what lets the
    # model answer "what's today's date?" without a tool round-trip.
    dt_line = current_datetime_str() if current_datetime is None else current_datetime
    if dt_line:
        parts.append(f"Current date and time: {dt_line}")

    # Memory goes last: it changes every turn, so it must sit after the
    # stable prefix for prompt caching to help.
    parts.append(
        f"You have the following relevant memory state:\n\n{memory_context}"
    )
    return "\n\n".join(parts)
