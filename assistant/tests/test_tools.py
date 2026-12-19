"""Tests for the M5 tool framework: registry, handlers, and the tool loop."""

from unittest.mock import AsyncMock

import httpx
import pytest

from assistant.backend.pipeline import tools
from assistant.backend.pipeline.search import WebSearchTool
from assistant.backend.pipeline.tools import (
    _make_fetch_url_handler,
    builtin_tools,
)


@pytest.fixture
def isolated_sandbox(tmp_path):
    """Point the active sandbox at an empty temp root for disk-aware assertions."""
    from assistant.backend.pipeline import filesystem

    root = tmp_path / "sandbox"
    root.mkdir()
    filesystem.set_active_root(root)
    try:
        yield root
    finally:
        filesystem.set_active_root(None)


class EnabledSearch:
    enabled = True

    async def search(self, query: str, num_results: int = 5):
        from assistant.backend.pipeline.search import SearchResult

        return [
            SearchResult(
                title=f"Result for {query}",
                url="http://127.0.0.1:8080/x",
                snippet="snip",
            )
        ]

    async def search_with_info(
        self, query: str, num_results: int = 5, llm_client=None, user_consent=False
    ):
        from assistant.backend.pipeline.search import SearchInfo, SearchResult
        return [
            SearchResult(
                title=f"Result for {query}",
                url="http://127.0.0.1:8080/x",
                snippet="snip",
            )
        ], SearchInfo(backend="test", query=query, results=[])

    def close(self):
        pass


def test_builtin_tools_gated_on_search():
    with_search = builtin_tools(EnabledSearch())
    without_search = builtin_tools(WebSearchTool(enabled=False))
    names_with = {t["function"]["name"] for t in with_search}
    names_without = {t["function"]["name"] for t in without_search}
    assert "web_search" in names_with
    assert "web_search" not in names_without
    # Core tools always available
    assert {"upsert_slot", "recall", "finalize"} <= names_without


def test_tool_def_shape():
    tools = builtin_tools(WebSearchTool(enabled=False))
    upsert_tool = next(t for t in tools if t["function"]["name"] == "upsert_slot")
    d = upsert_tool
    assert d["type"] == "function"
    assert d["function"]["name"] == "upsert_slot"
    assert "parameters" in d["function"]


def test_edit_file_description_steers_to_line_addressed_edits():
    """Editing via chat took several turns on ambiguous anchors; prefer the range.

    The line range (the numbers read_file shows) needs no exact-text anchor, so it
    cannot fail on whitespace or an ambiguous match — the retries that cost turns.
    """
    tools = builtin_tools(WebSearchTool(enabled=False))
    edit = next(t for t in tools if t["function"]["name"] == "edit_file")
    desc = edit["function"]["description"]
    assert "PREFER start_line/end_line" in desc
    assert "several attempts" in desc


async def test_upsert_slot_handler(store):
    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    # Create a test user
    await store.create_user("test_user")

    result = await execute_tool(
        "upsert_slot",
        {
            "frame_name": "test_entity",
            "slot_key": "test_key",
            "slot_value": "test_value",
        },
        "1",  # user_id must match created user
        "test_session"
    )
    assert result.success
    assert result.data["slot_key"] == "test_key"
    assert result.data["new_value"] == "test_value"


async def test_recall_handler(store):
    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    result = await execute_tool("recall", {"query": "test query"}, "1", "test_session")
    assert result.success
    assert "results" in result.data


# ---------------------------------------------------------------------------
# fetch_url integration tests
# ---------------------------------------------------------------------------


class TestFetchUrlHandlerIntegration:
    """Test the fetch_url tool's integration with memory and extraction.

    These tests mock httpx at the module level so we control the network
    layer without requiring a live server.
    """

    @pytest.fixture
    def mock_fetch(self, monkeypatch):
        """Serve a public URL with a MockTransport; skip the DNS/SSRF check."""
        async def allow_public(url):
            return None

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text="Article text.", headers={"content-type": "text/plain"}
            )

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient
        monkeypatch.setattr(tools, "assert_public_url", allow_public)
        monkeypatch.setattr(
            tools.httpx,
            "AsyncClient",
            lambda *args, **kwargs: real_client(transport=transport, **kwargs),
        )
        yield

    @pytest.mark.asyncio
    async def test_no_store_no_extraction(self, mock_fetch):
        """Without store/llm_client, fetch returns content without calling LLM."""
        handler = _make_fetch_url_handler(store=None, llm_client=None)
        result = await handler("http://example.com/article")
        assert "Article text" in result

    @pytest.mark.asyncio
    async def test_with_store_and_llm_calls_extraction(self, mock_fetch, store, stub_llm):
        """With store + llm_client, extraction is called and facts stored."""
        stub_llm.set_extraction_result(
            slots=[
                {
                    "frame_name": "test_article",
                    "frame_type": "entity",
                    "key": "author",
                    "value": "Jane Doe",
                },
            ],
            associations=[],
        )

        handler = _make_fetch_url_handler(store=store, llm_client=stub_llm)
        result = await handler("http://example.com/article")
        assert "Article text" in result

        frame = await store.get_frame_by_name("test_article")
        assert frame is not None
        assert frame.id is not None
        slots = await store.get_slots_for_frame(frame.id)
        slot = next((s for s in slots if s.key == "author"), None)
        assert slot is not None
        assert slot.value == "Jane Doe"

    @pytest.mark.asyncio
    async def test_extraction_error_does_not_break_fetch(self, mock_fetch, store):
        """If extraction raises, fetched content is still returned."""
        bad_llm = type("BadLLM", (), {
            "utility_model": "none",
            "chat": AsyncMock(side_effect=RuntimeError("LLM down")),
            "close": lambda self: None,
        })()

        handler = _make_fetch_url_handler(store=store, llm_client=bad_llm)
        result = await handler("http://example.com/page")
        assert "Article text" in result

    @pytest.mark.asyncio
    async def test_fetch_error_returns_error_message(self, store, stub_llm, monkeypatch):
        """Network errors are returned as error strings, not raised."""
        async def allow_public(url):
            return None

        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        transport = httpx.MockTransport(failing_handler)
        real_client = httpx.AsyncClient
        monkeypatch.setattr(tools, "assert_public_url", allow_public)
        monkeypatch.setattr(
            tools.httpx,
            "AsyncClient",
            lambda *args, **kwargs: real_client(transport=transport, **kwargs),
        )
        handler = _make_fetch_url_handler(store=store, llm_client=stub_llm)
        result = await handler("http://example.com/page")
        assert result.startswith("Error fetching")


async def test_list_files_tool(store):
    """Test the list_files tool returns uploaded files."""
    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    # Create a file frame directly
    frame = await store.create_frame(
        "file_test_upload.txt",
        "entity",
        source_type="file_upload",
        owner_user_id=1,
        source_reliability=0.7,
    )
    
    await store.upsert_slot(
        frame_id=frame.id,
        key="file_name",
        value="test_upload.txt",
        essential=0,
        priority=0.5,
        source_type="file_upload",
        source_reliability=0.8,
    )
    await store.upsert_slot(
        frame_id=frame.id,
        key="file_size",
        value="11",
        essential=0,
        priority=0.5,
        source_type="file_upload",
        source_reliability=0.8,
    )
    await store.upsert_slot(
        frame_id=frame.id,
        key="file_ext",
        value="txt",
        essential=0,
        priority=0.5,
        source_type="file_upload",
        source_reliability=0.8,
    )
    await store.upsert_slot(
        frame_id=frame.id,
        key="file_safe_name",
        value="test_upload.txt",
        essential=0,
        priority=0.5,
        source_type="file_upload",
        source_reliability=0.7,
    )

    result = await execute_tool("list_files", {}, "1", "test_session")
    assert result.success
    assert "files" in result.data
    assert result.data["count"] >= 1
    assert any(f["file_name"] == "test_upload.txt" for f in result.data["files"])


async def test_list_files_filters_by_user(store, isolated_sandbox):
    """Test list_files only returns files for the requesting user."""
    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")
    await store.create_user("other_user")

    # Create file for user 1
    frame1 = await store.create_frame(
        "file_user1.txt",
        "entity",
        source_type="file_upload",
        owner_user_id=1,
        source_reliability=0.7,
    )
    await store.upsert_slot(frame_id=frame1.id, key="file_name", value="user1.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_size", value="11",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_ext", value="txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_safe_name", value="user1.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.7)

    # Create file for user 2
    frame2 = await store.create_frame(
        "file_user2.txt",
        "entity",
        source_type="file_upload",
        owner_user_id=2,
        source_reliability=0.7,
    )
    await store.upsert_slot(frame_id=frame2.id, key="file_name", value="user2.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_size", value="11",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_ext", value="txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_safe_name", value="user2.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.7)

    # User 1 should only see their file
    result = await execute_tool("list_files", {}, "1", "test_session")
    assert result.success
    assert result.data["count"] == 1
    assert result.data["files"][0]["file_name"] == "user1.txt"

    # User 2 should only see their file
    result = await execute_tool("list_files", {}, "2", "test_session")
    assert result.success
    assert result.data["count"] == 1
    assert result.data["files"][0]["file_name"] == "user2.txt"


async def test_list_files_excludes_soft_deleted(store, isolated_sandbox):
    """Test list_files excludes files with frame priority=0 (soft deleted)."""
    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    # Create active file (default frame priority is 0.5)
    frame1 = await store.create_frame(
        "file_active.txt",
        "entity",
        source_type="file_upload",
        owner_user_id=1,
        source_reliability=0.7,
    )
    await store.upsert_slot(frame_id=frame1.id, key="file_name", value="active.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_size", value="11",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_ext", value="txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame1.id, key="file_safe_name", value="active.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.7)

    # Create soft-deleted file (frame priority=0)
    frame2 = await store.create_frame(
        "file_deleted.txt",
        "entity",
        source_type="file_upload",
        owner_user_id=1,
        source_reliability=0.7,
        priority=0.0,  # Frame-level soft delete
    )
    await store.upsert_slot(frame_id=frame2.id, key="file_name", value="deleted.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_size", value="11",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_ext", value="txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
    await store.upsert_slot(frame_id=frame2.id, key="file_safe_name", value="deleted.txt",
        essential=0, priority=0.5, source_type="file_upload", source_reliability=0.7)

    # Should only see active file
    result = await execute_tool("list_files", {}, "1", "test_session")
    assert result.success
    assert result.data["count"] == 1
    assert result.data["files"][0]["file_name"] == "active.txt"


async def test_read_file_after_list_files(store):
    """Test the full flow: list_files -> read_file."""
    import tempfile
    from pathlib import Path

    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    # Create a temp file on disk
    with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, dir="/app/data") as f:
        f.write("name,email\nAlice,a@b.com\nBob,b@c.com")
        temp_path = Path(f.name)
        safe_name = temp_path.name

    try:
        # Create file frame
        frame = await store.create_frame(
            f"file_{safe_name}",
            "entity",
            source_type="file_upload",
            owner_user_id=1,
            source_reliability=0.7,
        )
        await store.upsert_slot(frame_id=frame.id, key="file_name", value="test.csv",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_size", value="30",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_ext", value="csv",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_safe_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.7)

        # List files
        list_result = await execute_tool("list_files", {}, "1", "test_session")
        assert list_result.success
        assert list_result.data["count"] >= 1
        csv_file = next(f for f in list_result.data["files"] if f["file_ext"] == "csv")

        # Read the file using frame_id from list
        read_result = await execute_tool(
            "read_file",
            {"frame_id": csv_file["frame_id"]},
            "1",
            "test_session",
        )
        assert read_result.success
        assert "Alice" in read_result.data["content"]
        assert "Bob" in read_result.data["content"]
        assert read_result.data["file_ext"] == "csv"
    finally:
        temp_path.unlink(missing_ok=True)


async def test_read_file_resolves_frame_name_given_as_path(store):
    """Regression: read_file(path='file_<name>') must resolve via the file frame.

    The model historically passed the frame name (which carries a 'file_'
    prefix) as the sandbox path. That literal lookup failed even though the
    uploaded file existed on disk under its exact name.
    """
    import tempfile
    from pathlib import Path

    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, dir="/app/data") as f:
        f.write("name,email\nAlice,a@b.com\nBob,b@c.com")
        temp_path = Path(f.name)
        safe_name = temp_path.name

    try:
        frame = await store.create_frame(
            f"file_{safe_name}",
            "entity",
            source_type="file_upload",
            owner_user_id=1,
            source_reliability=0.7,
        )
        await store.upsert_slot(frame_id=frame.id, key="file_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_ext", value="csv",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_safe_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)

        # The frame name (with 'file_' prefix) is passed as the path.
        result = await execute_tool("read_file", {"path": frame.name}, "1", "test_session")
        assert result.success
        assert "Alice" in result.data["content"]
        assert result.data["frame_name"] == frame.name
        assert result.data["path"] == safe_name
    finally:
        temp_path.unlink(missing_ok=True)


async def test_read_file_resolves_stale_frame_name_from_old_conversation(store):
    """Regression (logged bug): the model recalled the OLD frame name from a
    past conversation and passed it to read_file(path=...).

    The current frame is 'file_subscribers_active.csv' but past episodes still
    quote 'file_upload_20260917_172108_..._subscribers_active.csv'. The stale
    name must resolve to the current file, not fail the literal lookup.
    """
    import tempfile
    from pathlib import Path

    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, dir="/app/data") as f:
        f.write("email,status\na@b.com,active\nc@d.com,inactive")
        temp_path = Path(f.name)
        safe_name = temp_path.name

    try:
        frame = await store.create_frame(
            "file_subscribers_active.csv",
            "entity",
            source_type="file_upload",
            owner_user_id=1,
            source_reliability=0.7,
        )
        await store.upsert_slot(frame_id=frame.id, key="file_name", value="subscribers_active.csv",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_ext", value="csv",
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_safe_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)

        stale = "file_upload_20260917_172108_1789683647_198897719522100940_subscribers_active.csv"
        result = await execute_tool("read_file", {"path": stale}, "1", "test_session")
        assert result.success
        assert "a@b.com" in result.data["content"]
        assert result.data["frame_name"] == "file_subscribers_active.csv"
        assert result.data["path"] == safe_name
    finally:
        temp_path.unlink(missing_ok=True)


async def test_read_file_miss_reports_available_files(store):
    """A failed read_file must say what the user actually has, so the model
    can self-correct with a real name instead of retrying blindly."""
    import tempfile
    from pathlib import Path

    from assistant.backend.pipeline.tool_executor import execute_tool, init_store
    init_store(str(store.db_path))
    await store.create_user("test_user")

    with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False, dir="/app/data") as f:
        f.write("hello world")
        temp_path = Path(f.name)
        safe_name = temp_path.name

    try:
        frame = await store.create_frame(
            f"file_{safe_name}",
            "entity",
            source_type="file_upload",
            owner_user_id=1,
            source_reliability=0.7,
        )
        await store.upsert_slot(frame_id=frame.id, key="file_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)
        await store.upsert_slot(frame_id=frame.id, key="file_safe_name", value=safe_name,
            essential=0, priority=0.5, source_type="file_upload", source_reliability=0.8)

        result = await execute_tool("read_file", {"path": "no_such_thing.csv"}, "1", "test_session")
        assert not result.success
        assert "File not found" in result.error
        assert safe_name in result.error  # the available file is named in the error
    finally:
        temp_path.unlink(missing_ok=True)
