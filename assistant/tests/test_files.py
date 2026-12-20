"""File viewer backend tests.

Tests for Files tab UI: upload, view, delete, cascade cleanup, bulk delete.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from assistant.backend.config import settings
from assistant.backend.db.sqlcipher import aiosqlite_connect
from assistant.backend.main import _state, app, get_orchestrator, get_store
from assistant.backend.memory.retrieval import Retriever
from assistant.backend.pipeline.files import apply_file_to_memory
from assistant.backend.pipeline.orchestrator import Orchestrator, OrchestratorDeps
from assistant.backend.pipeline.tool_executor import init_store
from assistant.tests.conftest import SignedInClient


@pytest.fixture
async def client(store, stub_llm, stub_search):
    """FastAPI TestClient with test dependencies wired in."""
    retriever = Retriever(store=store, llm_client=stub_llm)
    orchestrator = Orchestrator(
        deps=OrchestratorDeps(
            store=store,
            retriever=retriever,
            llm_client=stub_llm,
            search_tool=stub_search,
        )
    )

    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator

    _state["store"] = store
    _state["llm_client"] = stub_llm
    _state["retriever"] = retriever
    _state["orchestrator"] = orchestrator
    _state["search_tool"] = stub_search

    # Initialize tool executor with store and embed function
    # Use nomic-embed-text (768 dims) to match test embeddings
    init_store(store.db_path, embed_fn=orchestrator.embed_fn(), embedding_model="nomic-embed-text")

    # The account these tests act as. Every user-scoped endpoint requires one —
    # the API used to default to id 1, which assumed an account with that id
    # existed. This is a real row, so the id is whatever the DB assigns.
    test_user = await store.create_user("test_user")

    original_db_path = settings.database_path
    original_scheduler = settings.scheduler_enabled
    settings.database_path = store.db_path
    settings.scheduler_enabled = False
    try:
        with TestClient(app) as c:
            _state["llm_client"] = stub_llm
            _state["search_tool"] = stub_search
            yield SignedInClient(c, test_user.id)
    finally:
        settings.database_path = original_db_path
        settings.scheduler_enabled = original_scheduler
        app.dependency_overrides.clear()
        _state.clear()


@pytest.fixture
def tool_executor(store, stub_llm, stub_search):
    """Initialize tool executor for direct tool testing."""
    retriever = Retriever(store=store, llm_client=stub_llm)
    orchestrator = Orchestrator(
        deps=OrchestratorDeps(
            store=store,
            retriever=retriever,
            llm_client=stub_llm,
            search_tool=stub_search,
        )
    )
    init_store(store.db_path, embed_fn=orchestrator.embed_fn(), embedding_model="nomic-embed-text")
    # Create test user for foreign key constraints
    import asyncio
    asyncio.run(store.create_user("test_user"))
    return orchestrator


@pytest.fixture(autouse=True)
async def clean_sandbox():
    """Clean sandbox directory before and after each test."""
    import shutil
    from pathlib import Path

    def _clean():
        sandbox = Path("/app/data")
        if sandbox.exists():
            for item in sandbox.iterdir():
                if item.is_file() or item.is_symlink():
                    item.unlink()
                else:
                    shutil.rmtree(item)

    _clean()
    yield
    _clean()


class TestFileExtraction:
    """CSV/text extraction correctness tests.

    These test the core CSV extraction enhancement without needing
    the full TestClient infrastructure.
    """

    def test_csv_extraction_returns_row_data(self):
        """Enhanced CSV extraction returns row_data list of dicts."""
        from assistant.backend.pipeline.files import extract_text_from_csv

        csv_bytes = b"name,email,status\nAlice,a@b.com,active\nBob,b@c.com,pending"
        plain_text, key_entities, open_questions, row_data = extract_text_from_csv(csv_bytes)

        assert plain_text != "", "plain_text should not be empty"
        assert len(key_entities) > 0, "should extract key entities"
        assert open_questions != [], "should have open questions"
        assert row_data is not None, "should return row_data"
        assert isinstance(row_data, list), "row_data should be a list"
        assert len(row_data) == 2, f"expected 2 rows, got {len(row_data)}"
        assert row_data[0] == {"name": "Alice", "email": "a@b.com", "status": "active"}
        assert row_data[1] == {"name": "Bob", "email": "b@c.com", "status": "pending"}

    def test_csv_extraction_empty(self):
        """Empty CSV returns empty row_data."""
        from assistant.backend.pipeline.files import extract_text_from_csv

        plain_text, _key_entities, _open_questions, row_data = extract_text_from_csv(b"")
        assert row_data is None or row_data == []
        assert plain_text == ""

    def test_csv_extraction_no_data_rows(self):
        """CSV with only header returns row_data with no rows."""
        from assistant.backend.pipeline.files import extract_text_from_csv

        csv_bytes = b"name,email,status"
        plain_text, _key_entities, _open_questions, row_data = extract_text_from_csv(csv_bytes)
        assert len(row_data) == 0
        assert plain_text != ""


class TestFileViewerBackend:
    """Backend tests for Files tab functionality.

    Uses the `client` fixture with wired dependencies.
    """

    @pytest.mark.asyncio
    async def test_upload_txt_file(self, client, store, tmp_path):
        """Upload a .txt file and verify frame/slot creation."""

        # Use the TestClient from the fixture
        test_file = tmp_path / "test_hello.txt"
        test_file.write_text("Hello, world!\nThis is a test file.")

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("test_hello.txt", f.read(), "text/plain")},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["file_ext"] == "txt"
        assert data["file_name"] == "test_hello.txt"
        assert "frame_id" in data
        assert "frame_name" in data

        # Verify frame and slot exist in memory store
        frame_id = data["frame_id"]
        frame = await store.get_frame(frame_id)
        assert frame is not None
        assert frame.name == data["frame_name"]

        # Verify the identity slots were created.
        slots = await store.get_slots_for_frame(frame_id)
        slot_keys = [s.key for s in slots]
        assert "file_name" in slot_keys
        assert "file_size" in slot_keys
        # And that no content slot was: memory holds what a file IS, not what it
        # CONTAINS. The bytes are on disk and read verbatim.
        assert "file_content_preview" not in slot_keys
        assert "file_content" not in slot_keys

    @pytest.mark.asyncio
    async def test_upload_csv_file_creates_parent_and_row_frames(self, client, store, tmp_path):
        """CSV upload creates parent document frame + row record frames
        with part_of associations."""
        test_file = tmp_path / "users.csv"
        test_file.write_text(
            "name,email,status\n"
            "Alice,a@b.com,active\n"
            "Bob,b@c.com,pending\n"
        )

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("users.csv", f.read(), "text/csv")},
            )

        assert resp.status_code == 200
        data = resp.json()

        assert data["status"] == "ok"
        assert data["file_ext"] == "csv"
        assert data["row_count"] == 2
        assert "parent_frame_id" in data
        assert "row_frame_ids" in data

        parent_frame_id = data["parent_frame_id"]
        row_frame_ids = data["row_frame_ids"]

        # Verify parent frame
        parent_frame = await store.get_frame(parent_frame_id)
        assert parent_frame is not None
        assert parent_frame.type == "entity"

        # Verify row frames
        assert len(row_frame_ids) == 2
        for row_frame_id in row_frame_ids:
            row_frame = await store.get_frame(row_frame_id)
            assert row_frame is not None
            assert row_frame.type == "record"

        # Verify part_of associations
        associations = await store.get_all_associations_for_frame(parent_frame_id)
        part_of_links = [a for a in associations if a.relation_type == "part_of"]
        assert len(part_of_links) == 2, (
            f"expected 2 part_of associations, got {len(part_of_links)}"
        )

        # Verify parent has columns and row_count slots
        columns_slot = await store.get_slot(parent_frame_id, "columns")
        row_count_slot = await store.get_slot(parent_frame_id, "row_count")
        assert columns_slot is not None
        assert row_count_slot is not None
        assert columns_slot.value == '["name", "email", "status"]'
        assert row_count_slot.value == "2"

        # Verify row frame slots have column values
        for i, row_frame_id in enumerate(row_frame_ids):
            row_frame = await store.get_frame(row_frame_id)
            name_slot = await store.get_slot(row_frame_id, "name")
            assert name_slot is not None
            if i == 0:
                assert "Alice" in name_slot.value, (
                f"row {i} should have Alice, got '{name_slot.value}'"
            )
            elif i == 1:
                assert "Bob" in name_slot.value, (
                f"row {i} should have Bob, got '{name_slot.value}'"
            )

    @pytest.mark.asyncio
    async def test_upload_frame_name_is_readable(self, client, store, tmp_path):
        """Upload frames are named from the file's own name, and the on-disk
        copy keeps the exact uploaded filename too — nothing is renamed."""
        test_file = tmp_path / "members.csv"
        test_file.write_text("name,email\nAlice,a@b.com\n")

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("members.csv", f.read(), "text/csv")},
            )

        assert resp.status_code == 200
        data = resp.json()
        # Readable frame name, no upload_<timestamp>_ prefix
        assert data["frame_name"] == "file_members.csv"
        frame = await store.get_frame(data["parent_frame_id"])
        assert frame is not None and frame.name == "file_members.csv"

        # The on-disk copy keeps the exact uploaded name, tracked via the slot
        safe_name = await store.get_slot(frame.id, "file_safe_name")
        assert safe_name is not None and safe_name.value == "members.csv"

        # /files/list exposes the real uploaded filename for the Files page
        entries = client.get("/files/list").json()
        entry = next(e for e in entries if e["id"] == data["parent_frame_id"])
        assert entry["file_name"] == "members.csv"

    @pytest.mark.asyncio
    async def test_upload_preserves_exact_filename_on_disk(self, client, store, tmp_path):
        """Uploaded files keep their exact name on disk (no upload_<ts>_ prefix),
        and same-name re-uploads overwrite that single copy instead of leaving
        timestamped duplicates behind."""
        from pathlib import Path

        data_dir = Path("/app/data")
        disk = data_dir / "playlist.csv"

        # Upload -> stored exactly as "playlist.csv"
        test_file = tmp_path / "playlist.csv"
        test_file.write_text("song,artist\nA,X\n")
        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("playlist.csv", f.read(), "text/csv")},
            )
        assert resp.status_code == 200
        first = resp.json()
        assert disk.exists(), "must be stored under its exact uploaded name"
        assert disk.read_text() == "song,artist\nA,X\n"

        # Same-name re-upload -> same frame, same disk copy, new content
        test_file.write_text("song,artist\nB,Y\n")
        with open(test_file, "rb") as f:
            resp2 = client.post(
                "/files/upload",
                files={"file": ("playlist.csv", f.read(), "text/csv")},
            )
        assert resp2.status_code == 200
        second = resp2.json()
        assert second["parent_frame_id"] == first["parent_frame_id"]
        assert disk.read_text() == "song,artist\nB,Y\n"

        safe = await store.get_slot(first["parent_frame_id"], "file_safe_name")
        assert safe is not None and safe.value == "playlist.csv"

    @pytest.mark.asyncio
    async def test_reupload_same_name_rebuilds_rows(self, client, store, tmp_path):
        """Re-uploading the same filename merges into the existing frame and
        replaces its CSV row frames instead of accumulating duplicates."""
        test_file = tmp_path / "users.csv"
        test_file.write_text("name,email\nAlice,a@b.com\n")

        def upload():
            with open(test_file, "rb") as f:
                return client.post(
                    "/files/upload",
                    files={"file": ("users.csv", f.read(), "text/csv")},
                )

        first = upload()
        assert first.status_code == 200
        first = first.json()
        second = upload()
        assert second.status_code == 200
        second = second.json()

        # Merged into the same frame (frame names are UNIQUE)
        assert second["parent_frame_id"] == first["parent_frame_id"]
        assert second["frame_name"] == first["frame_name"] == "file_users.csv"

        # Only one set of row frames remains — the second upload replaces the first
        associations = await store.get_all_associations_for_frame(first["parent_frame_id"])
        part_of = [a for a in associations if a.relation_type == "part_of"]
        assert len(part_of) == 1, "row frames from the first upload must not linger"
        assert {a.to_frame_id for a in part_of} == set(second["row_frame_ids"])

    @pytest.mark.asyncio
    async def test_upload_entity_slots_are_capped(self, client, store, tmp_path):
        """A large CSV must not dump one entity_* slot per unique cell onto the
        file frame — the upload path caps entities (FILE_MAX_ENTITY_SLOTS=50)."""
        lines = ["name,email\n"] + [f"person{i},p{i}@x.com\n" for i in range(60)]
        test_file = tmp_path / "big.csv"
        test_file.write_text("".join(lines))

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("big.csv", f.read(), "text/csv")},
            )

        assert resp.status_code == 200
        data = resp.json()
        # Response mirrors what's actually stored
        assert len(data["key_entities"]) == 50

        slots = await store.get_slots_for_frame(data["parent_frame_id"])
        entity_count = sum(1 for s in slots if s.key.startswith("entity_"))
        assert entity_count == 50, f"expected 50 entity slots, got {entity_count}"

        # File identity slots survive untouched. No content slot appears: content
        # lives on disk, never in memory.
        keys = {s.key for s in slots}
        assert {
            "file_name", "file_size", "file_ext",
            "file_safe_name", "row_count", "columns",
        } <= keys
        assert "file_content_preview" not in keys

    @pytest.mark.asyncio
    async def test_delete_file_cascades(self, client, store, tmp_path):
        """DELETE /files/{frame_id} removes the frame, its memory, and the file.

        Regression: file delete used to soft-delete (priority 0) while leaving
        the frame in list_frames()/the brain graph, dangling after the physical
        file was gone.
        """
        test_file = tmp_path / "to_delete.txt"
        test_file.write_text("Delete me.")

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("to_delete.txt", f.read(), "text/plain")},
            )

        assert resp.status_code == 200
        frame_id = resp.json()["frame_id"]

        # Verify memory exists before delete
        frame_before = await store.get_frame(frame_id)
        assert frame_before is not None

        slots_before = await store.get_slots_for_frame(frame_id)
        assert len(slots_before) > 0

        # Delete the file
        del_resp = client.delete(f"/files/{frame_id}")
        assert del_resp.status_code == 200

        # Frame is permanently gone — not soft-deleted to priority 0
        assert await store.get_frame(frame_id) is None, "frame should be removed"

        # All its slots cascade away
        async with store._connect() as db:
            slot_count = (
                await db.execute_fetchall(
                    "SELECT COUNT(*) FROM slots WHERE frame_id = ?", (frame_id,)
                )
            )[0][0]
            assert slot_count == 0, "slots should be cascaded away"

        # Physical file gone — the upload wrote upload_<ts>_to_delete.txt into
        # /app/data and the delete must have unlinked it.
        from pathlib import Path
        assert not list(Path("/app/data").glob("*to_delete.txt")), (
            "physical file should be removed"
        )

    @pytest.mark.asyncio
    async def test_delete_csv_removes_row_frames(self, client, store, tmp_path):
        """DELETE parent CSV frame also removes all row frames and part_of associations."""
        test_file = tmp_path / "users.csv"
        test_file.write_text(
            "name,email,status\n"
            "Alice,a@b.com,active\n"
            "Bob,b@c.com,pending\n"
        )

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("users.csv", f.read(), "text/csv")},
            )

        assert resp.status_code == 200
        parent_frame_id = resp.json()["parent_frame_id"]
        row_frame_ids = resp.json()["row_frame_ids"]
        assert len(row_frame_ids) == 2

        # Delete parent frame
        del_resp = client.delete(f"/files/{parent_frame_id}")
        assert del_resp.status_code == 200

        # Parent is permanently gone
        assert await store.get_frame(parent_frame_id) is None, (
            "parent frame should be removed"
        )

        # Regression: row frames used to survive the delete, so the whole CSV
        # cluster kept polluting memory after the file was gone.
        for row_frame_id in row_frame_ids:
            assert await store.get_frame(row_frame_id) is None, (
                f"row frame {row_frame_id} should be removed with the file"
            )

        # part_of associations cascade away with the frames
        async with store._connect() as db:
            assoc_count = (
                await db.execute_fetchall(
                    "SELECT COUNT(*) FROM associations "
                    "WHERE from_frame_id = ? OR to_frame_id = ?",
                    (parent_frame_id, parent_frame_id),
                )
            )[0][0]
            assert assoc_count == 0, "part_of associations should be removed"


class TestFileSearchEndpoint:
    """`GET /files/search` — semantic search over uploaded files.

    Regression: the endpoint constructed its own `OllamaClient(url=..., model=...)`
    and then called a nonexistent `embed_query`, so *every* request raised
    TypeError → 500. Nothing in the UI calls this endpoint, so the failure was
    invisible. It also returned non-file frames and left `file_name` null.
    """

    async def _embed(self, store, stub_llm, frame_id):
        """Give a frame a vector under the model the endpoint searches with.

        Uploads do not embed inline (consolidation tops up misses), so without
        this every query matches nothing and the test would pass vacuously.
        """
        stored = await store.embed_frames(
            [frame_id], stub_llm.embed_one, settings.embedding_model
        )
        assert stored == 1, "test setup: frame should have one stored vector"

    @pytest.mark.asyncio
    async def test_search_finds_uploaded_file(self, client, store, stub_llm, tmp_path):
        test_file = tmp_path / "guitar_lesson.txt"
        test_file.write_text("My guitar practice log: alternate picking drills.")

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("guitar_lesson.txt", f.read(), "text/plain")},
            )
        assert resp.status_code == 200
        frame_id = resp.json()["frame_id"]
        await self._embed(store, stub_llm, frame_id)

        found = client.get("/files/search", params={"query": "guitar"})

        assert found.status_code == 200, found.text
        body = found.json()
        assert body["query"] == "guitar"
        assert [f["id"] for f in body["frames"]] == [frame_id]
        # The user's own filename, not the internal frame handle.
        assert body["frames"][0]["file_name"] == "guitar_lesson.txt"

    @pytest.mark.asyncio
    async def test_search_returns_only_files(self, client, store, stub_llm, tmp_path):
        """A memory frame that matches the query is not a file.

        It shares the embedding cluster on purpose, so only a file-only filter
        keeps it out of a "search my files" result.
        """
        test_file = tmp_path / "guitar_amp_notes.txt"
        test_file.write_text("Notes about my guitar amp settings.")

        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("guitar_amp_notes.txt", f.read(), "text/plain")},
            )
        file_frame_id = resp.json()["frame_id"]
        await self._embed(store, stub_llm, file_frame_id)

        memory_frame = await store.create_frame(
            "guitar_amp", "entity", owner_user_id=1, source_type="conversation"
        )
        await store.upsert_slot(
            frame_id=memory_frame.id, key="model", value="fender amp"
        )
        await self._embed(store, stub_llm, memory_frame.id)

        found = client.get("/files/search", params={"query": "guitar"})

        assert found.status_code == 200, found.text
        assert [f["id"] for f in found.json()["frames"]] == [file_frame_id]

    @pytest.mark.asyncio
    async def test_search_filters_by_file_type(self, client, store, stub_llm, tmp_path):
        text_file = tmp_path / "guitar_lesson.txt"
        text_file.write_text("My guitar practice log.")
        csv_file = tmp_path / "guitar_tabs.csv"
        csv_file.write_text("bar,note\n1,E\n2,B\n")

        frame_ids = {}
        for path, ctype in ((text_file, "text/plain"), (csv_file, "text/csv")):
            with open(path, "rb") as f:
                resp = client.post(
                    "/files/upload", files={"file": (path.name, f.read(), ctype)}
                )
            assert resp.status_code == 200
            frame_ids[resp.json()["file_ext"]] = resp.json()["frame_id"]
            await self._embed(store, stub_llm, resp.json()["frame_id"])

        found = client.get(
            "/files/search", params={"query": "guitar", "file_type": "csv"}
        )

        assert found.status_code == 200, found.text
        assert [f["id"] for f in found.json()["frames"]] == [frame_ids["csv"]]


class TestFileSandboxTools:
    """Regression tests for agent file sandbox tools (write, read, edit, delete, glob, recall)."""

    @pytest.fixture(autouse=True)
    async def _init_tools(self, tool_executor):
        """Ensure tool executor is initialized for each test."""
        self.tool_executor = tool_executor

    @pytest.mark.asyncio
    async def test_write_file_creates_file_and_frame(self, store, stub_llm):
        """write_file tool creates file in sandbox and memory frame."""
        from pathlib import Path

        from assistant.backend.pipeline.tool_executor import execute_write_file

        result = await execute_write_file(
            {"path": "test_agent.txt", "content": "Hello from agent"},
            user_id="1", session_id="test"
        )
        assert result.success
        assert result.data["path"] == "test_agent.txt"

        # Verify physical file
        assert Path("/app/data/test_agent.txt").read_text() == "Hello from agent"

        # Verify memory frame
        frame = await store.get_frame_by_name("file_test_agent.txt")
        assert frame is not None
        slots = await store.get_slots_for_frame(frame.id)
        # The content is on disk and read verbatim; memory records identity only.
        assert not any(s.key == "file_content_preview" for s in slots)
        assert Path("/app/data/test_agent.txt").read_text() == "Hello from agent"

    @pytest.mark.asyncio
    async def test_write_file_writes_html_as_a_document(self, store, stub_llm):
        """A .html write lands as a real document, not markup given an extension."""
        from pathlib import Path

        from assistant.backend.pipeline.tool_executor import execute_write_file

        result = await execute_write_file(
            {"path": "briefing.html", "content": "<h1>Briefing</h1>"},
            user_id="1", session_id="test"
        )
        assert result.success

        written = Path("/app/data/briefing.html").read_text()
        assert written.startswith("<!DOCTYPE html>")
        assert "<h1>Briefing</h1>" in written

    @pytest.mark.asyncio
    async def test_write_file_rejects_traversal(self, store, stub_llm):
        """write_file rejects paths escaping sandbox."""
        from assistant.backend.pipeline.tool_executor import execute_write_file

        result = await execute_write_file(
            {"path": "../../../etc/passwd", "content": "evil"},
            user_id="1", session_id="test"
        )
        assert not result.success
        assert "escapes sandbox" in result.error

    @pytest.mark.asyncio
    async def test_write_file_overwrite_protection(self, store, stub_llm):
        """write_file rejects overwrite without flag."""
        from assistant.backend.pipeline.tool_executor import execute_write_file

        await execute_write_file({"path": "same.txt", "content": "first"}, "1", "test")
        result = await execute_write_file({"path": "same.txt", "content": "second"}, "1", "test")
        assert not result.success
        assert "exists" in result.error

        # With overwrite=true should work
        result = await execute_write_file(
            {"path": "same.txt", "content": "second", "overwrite": True}, "1", "test"
        )
        assert result.success

    @pytest.mark.asyncio
    async def test_read_file_by_user_visible_name(self, store, stub_llm):
        """read_file reads by relative path (not frame_id)."""
        from assistant.backend.pipeline.tool_executor import execute_read_file, execute_write_file

        await execute_write_file(
            {"path": "notes/readme.md", "content": "# Readme\nContent here"}, "1", "test"
        )

        result = await execute_read_file({"path": "notes/readme.md"}, "1", "test")
        assert result.success
        assert result.data["content"] == "# Readme\nContent here"

    @pytest.mark.asyncio
    async def test_read_file_returns_html_source_not_stripped_text(self, store, stub_llm):
        """A writable format must be readable as source.

        Regression: `.html` went through the HTML extractor, which strips every
        tag, so a model asked to rewrite a template received a run of text with
        no structure and wrote that back inside a `<p>`.
        """
        from assistant.backend.pipeline.tool_executor import execute_read_file, execute_write_file

        await execute_write_file(
            {"path": "src.html", "content": "<!DOCTYPE html><h1>Brief</h1><p>x</p>"},
            "1", "test",
        )
        result = await execute_read_file({"path": "src.html"}, "1", "test")
        assert result.success
        assert "<h1>Brief</h1>" in result.data["content"]
        assert "<!DOCTYPE html>" in result.data["content"]

    @pytest.mark.asyncio
    async def test_read_file_rejects_traversal(self, store, stub_llm):
        """read_file rejects paths escaping sandbox."""
        from assistant.backend.pipeline.tool_executor import execute_read_file

        result = await execute_read_file({"path": "../../../etc/passwd"}, "1", "test")
        assert not result.success
        assert "escapes sandbox" in result.error

    @pytest.mark.asyncio
    async def test_edit_file_surgical_replace(self, store, stub_llm):
        """edit_file replaces exact text match."""
        from assistant.backend.pipeline.tool_executor import (
            execute_edit_file,
            execute_read_file,
            execute_write_file,
        )

        await execute_write_file({"path": "edit_test.txt", "content": "foo bar baz"}, "1", "test")

        result = await execute_edit_file(
            {"path": "edit_test.txt", "old_text": "bar", "new_text": "BAR"},
            "1", "test"
        )
        assert result.success
        assert result.data["changes"] == 1

        read_result = await execute_read_file({"path": "edit_test.txt"}, "1", "test")
        assert "foo BAR baz" in read_result.data["content"]

    @pytest.mark.asyncio
    async def test_edit_file_ambiguous_anchor_is_refused(self, store, stub_llm):
        """An ambiguous old_text is refused, not silently replaced.

        `replace_all` defaults to false: a short anchor that matches more than
        once must not rewrite the file (or guess which occurrence was meant) —
        the error names each match so the model can disambiguate.
        """
        from assistant.backend.pipeline.tool_executor import (
            execute_edit_file,
            execute_read_file,
            execute_write_file,
        )

        await execute_write_file({"path": "multi.txt", "content": "foo bar baz bar"}, "1", "test")

        result = await execute_edit_file(
            {"path": "multi.txt", "old_text": "bar", "new_text": "BAR"},
            "1", "test"
        )
        assert not result.success
        assert "matches 2 regions" in result.error

        read_result = await execute_read_file({"path": "multi.txt"}, "1", "test")
        assert read_result.data["content"] == "foo bar baz bar"  # unchanged

    @pytest.mark.asyncio
    async def test_edit_file_refuses_a_binary_document(self, store, stub_llm):
        """A .docx cannot be edited in place; the refusal redirects to rewrite.

        `read_file` extracts a document to text, but `edit_file` operates on the
        bytes (a zip), so an exact match can never be found. It used to report a
        misleading "old_text not found"; it now names the real problem.
        """
        from assistant.backend.pipeline.tool_executor import (
            execute_edit_file,
            execute_write_file,
        )

        await execute_write_file({"path": "report.docx", "content": "Ada Lovelace"}, "1", "test")

        result = await execute_edit_file(
            {"path": "report.docx", "old_text": "Ada", "new_text": "Grace"},
            "1", "test",
        )
        assert not result.success
        assert "binary document" in result.error
        assert "write_file" in result.error

    @pytest.mark.asyncio
    async def test_edit_file_tolerates_whitespace_differences(self, store, stub_llm):
        """A collapsed blank line or trailing space must not defeat the edit.

        The most common reason an otherwise-correct old_text fails to match.
        """
        from assistant.backend.pipeline.tool_executor import (
            execute_edit_file,
            execute_read_file,
            execute_write_file,
        )

        await execute_write_file(
            {"path": "notes_ws.md", "content": "line one\n\nline two  \nline three"},
            "1", "test",
        )

        # old_text has the blank line collapsed to a single newline and no
        # trailing spaces; it must still match.
        result = await execute_edit_file(
            {"path": "notes_ws.md", "old_text": "line one\nline two", "new_text": "CHANGED"},
            "1", "test",
        )
        assert result.success, result.error

        read_result = await execute_read_file({"path": "notes_ws.md"}, "1", "test")
        assert read_result.data["content"].startswith("CHANGED")

    @pytest.mark.asyncio
    async def test_edit_file_failure_names_the_closest_region(self, store, stub_llm):
        """A no-match failure must hand the model something to correct with."""
        from assistant.backend.pipeline.tool_executor import (
            execute_edit_file,
            execute_write_file,
        )

        await execute_write_file(
            {"path": "closest.md", "content": "alpha beta\ngamma delta\nepsilon zeta"},
            "1", "test",
        )

        result = await execute_edit_file(
            {"path": "closest.md", "old_text": "gamma omega", "new_text": "X"},
            "1", "test",
        )
        assert not result.success
        assert "old_text not found" in result.error
        assert "Closest region" in result.error
        assert "gamma delta" in result.error

    @pytest.mark.asyncio
    async def test_delete_file_removes_file_and_frame(self, store, stub_llm):
        """delete_file removes physical file and prunes the memory frame."""
        from pathlib import Path

        from assistant.backend.pipeline.tool_executor import execute_delete_file, execute_write_file

        await execute_write_file({"path": "to_delete.txt", "content": "delete me"}, "1", "test")

        result = await execute_delete_file({"path": "to_delete.txt"}, "1", "test")
        assert result.success

        # Physical file gone
        assert not Path("/app/data/to_delete.txt").exists()

        # Regression: frame used to be soft-deleted (priority 0) and stayed
        # visible in list_frames()/the brain graph after the file was gone.
        assert await store.get_frame_by_name("file_to_delete.txt") is None, (
            "frame should be removed with the file"
        )

    @pytest.mark.asyncio
    async def test_glob_finds_files_by_pattern(self, store, stub_llm):
        """glob tool finds files matching pattern."""
        from assistant.backend.pipeline.tool_executor import execute_glob, execute_write_file

        await execute_write_file({"path": "notes/a.txt", "content": "a"}, "1", "test")
        await execute_write_file({"path": "notes/b.txt", "content": "b"}, "1", "test")
        await execute_write_file({"path": "scripts/c.py", "content": "c"}, "1", "test")

        result = await execute_glob({"pattern": "notes/*.txt"}, "1", "test")
        assert result.success
        assert result.data["count"] == 2
        paths = [f["path"] for f in result.data["files"]]
        assert "notes/a.txt" in paths
        assert "notes/b.txt" in paths
        assert "scripts/c.py" not in paths

    @pytest.mark.asyncio
    async def test_glob_rejects_traversal(self, store, stub_llm):
        """glob rejects patterns with traversal."""
        from assistant.backend.pipeline.tool_executor import execute_glob

        result = await execute_glob({"pattern": "../../../etc/*"}, "1", "test")
        assert not result.success
        assert "escapes sandbox" in result.error or "traversal" in result.error

    @pytest.mark.asyncio
    async def test_recall_returns_semantic_matches(self, store, stub_llm):
        """recall tool embeds query and searches frames."""
        from assistant.backend.pipeline.tool_executor import execute_recall

        # Create some frames with known content
        frame = await store.create_frame("person_alice", "person", owner_user_id=1)
        await store.upsert_slot(frame.id, "name", "Alice", source_type="test")
        await store.upsert_slot(frame.id, "role", "engineer", source_type="test")

        # Embed and index using stub_llm's embed method (deterministic)
        embed_resp = await stub_llm.embed("Alice engineer")
        await store.store_frame_embedding(frame.id, embed_resp.embedding, "nomic-embed-text")

        result = await execute_recall({"query": "Alice engineer"}, "1", "test")
        assert result.success
        assert result.data["count"] >= 1
        assert any("Alice" in str(r["slots"]) for r in result.data["results"])

    @pytest.mark.asyncio
    async def test_csv_write_creates_row_frames(self, store, stub_llm):
        """write_file with CSV content creates parent + row frames."""
        from assistant.backend.pipeline.tool_executor import execute_write_file

        csv_content = "name,email\nAlice,a@b.com\nBob,b@c.com"
        result = await execute_write_file(
            {"path": "users.csv", "content": csv_content},
            "1", "test"
        )
        assert result.success

        # Verify parent frame has row_count
        frame = await store.get_frame_by_name("file_users.csv")
        row_count = await store.get_slot(frame.id, "row_count")
        assert row_count.value == "2"

        # Verify row frames exist
        associations = await store.get_all_associations_for_frame(frame.id)
        part_of = [a for a in associations if a.relation_type == "part_of"]
        assert len(part_of) == 2

    @pytest.mark.asyncio
    async def test_large_csv_write_caps_row_frames(self, store, stub_llm, monkeypatch):
        """write_file CSV past CSV_MAX_ROW_FRAMES creates only the first `cap` rows.

        Regression: upload created `cap` row frames while the tool created NONE —
        a silent divergence. Both now create up to the cap; the rest stays on disk
        for read_file, so memory cannot explode per-row.
        """
        from assistant.backend.pipeline.tool_executor import execute_write_file, init_store

        user = await store.create_user("big_csv_user")
        init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
        monkeypatch.setattr(settings, "csv_max_row_frames", 2)
        csv_content = "name,email\n" + "".join(f"u{i},u{i}@x.com\n" for i in range(4))
        result = await execute_write_file(
            {"path": "big.csv", "content": csv_content}, str(user.id), "test"
        )
        assert result.success

        frame = await store.get_frame_by_name("file_big.csv")
        assert frame is not None
        row_count = await store.get_slot(frame.id, "row_count")
        columns = await store.get_slot(frame.id, "columns")
        assert row_count is not None and row_count.value == "4"
        assert columns is not None and "email" in columns.value

        # Exactly `cap` row frames — the rest stays on disk.
        associations = await store.get_all_associations_for_frame(frame.id)
        part_of = [a for a in associations if a.relation_type == "part_of"]
        assert len(part_of) == 2

    @pytest.mark.asyncio
    async def test_csv_delete_cascades_to_row_frames(self, store, stub_llm):
        """delete_file on CSV parent also prunes its per-row frames."""
        from assistant.backend.pipeline.tool_executor import execute_delete_file, execute_write_file

        csv_content = "name,email\nAlice,a@b.com\nBob,b@c.com"
        await execute_write_file({"path": "users.csv", "content": csv_content}, "1", "test")

        frame = await store.get_frame_by_name("file_users.csv")
        associations = await store.get_all_associations_for_frame(frame.id)
        row_frame_ids = [a.to_frame_id for a in associations if a.relation_type == "part_of"]
        assert len(row_frame_ids) == 2

        # Delete parent
        await execute_delete_file({"path": "users.csv"}, "1", "test")

        # Regression: row frames used to be soft-deleted (priority 0) and kept
        # the entire CSV cluster alive in memory after the file was gone.
        assert await store.get_frame_by_name("file_users.csv") is None, (
            "parent frame should be removed"
        )
        for row_id in row_frame_ids:
            assert await store.get_frame(row_id) is None, (
                f"row frame {row_id} should be removed with the file"
            )

    @pytest.mark.asyncio
    async def test_list_files_shows_sandbox_files(self, store, stub_llm):
        """list_files returns files from sandbox with memory enrichment."""
        from assistant.backend.pipeline.tool_executor import execute_list_files, execute_write_file

        await execute_write_file({"path": "notes/list_test.txt", "content": "listed"}, "1", "test")

        result = await execute_list_files({}, "1", "test")
        assert result.success
        assert result.data["count"] >= 1
        paths = [f.get("path") for f in result.data["files"]]
        assert "notes/list_test.txt" in paths


class TestFileWriteParity:
    """Regression tests for assistant/experiments/file_write_parity/.

    The experiment found write_file could not produce a valid binary document
    (it wrote the string into a .docx and Word/its library refused it), and that
    memory diverged from upload for csv/json. These pin the fixes.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ext",
        ["docx", "xlsx", "xls", "odt", "ods", "odp", "pptx", "pdf"],
    )
    async def test_write_file_produces_a_real_document(self, store, stub_llm, ext):
        """write_file writes bytes the owning library can open, not a string.

        Regression: `write_file` used `write_text`, so a `.docx` was the literal
        string and python-docx raised PackageNotFoundError.
        """
        import io

        from assistant.backend.pipeline.tool_executor import execute_write_file, init_store

        user = await store.create_user(f"parity_doc_{ext}")
        init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")

        result = await execute_write_file(
            {"path": f"parity_doc.{ext}", "content": "Quarterly Report\nAda Lovelace.",
             "overwrite": True},
            str(user.id), "test",
        )
        assert result.success, result.error

        data = Path(f"/app/data/parity_doc.{ext}").read_bytes()
        # Zip-based Office/ODF formats must start with the PK signature; PDF with
        # %PDF; legacy xls with the OLE header. A text file fails all of these —
        # which is exactly the bug.
        if ext in ("docx", "xlsx", "odt", "ods", "odp", "pptx"):
            assert data[:2] == b"PK", f"{ext} is not a zip container"
        elif ext == "pdf":
            assert data[:4] == b"%PDF"
        elif ext == "xls":
            assert data[:4] == b"\xd0\xcf\x11\xe0"

        # And the owning library actually opens it.
        if ext == "docx":
            from docx import Document

            assert "Ada Lovelace" in "\n".join(
                p.text for p in Document(io.BytesIO(data)).paragraphs
            )
        elif ext == "pdf":
            from pypdf import PdfReader

            text = " ".join(
                (p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages
            )
            assert "Ada Lovelace" in text

    @pytest.mark.asyncio
    async def test_write_file_refuses_unwritable_extension(self, store, stub_llm):
        """An extension with no writer is refused, not written as a fake file."""
        from assistant.backend.pipeline.tool_executor import execute_write_file

        result = await execute_write_file(
            {"path": "parity_script.py", "content": "print('hi')"}, "1", "test"
        )
        assert not result.success
        assert "no writer" in result.error

    @pytest.mark.asyncio
    async def test_write_file_csv_matches_upload_memory(self, store, stub_llm):
        """Agent-written and uploaded CSV produce the same frame slot set.

        Regression: upload wrote entity_* slots and row frames; write_file wrote
        neither, so identical bytes produced two different memories.
        """
        from assistant.backend.main import upload_file_to_memory
        from assistant.backend.pipeline.tool_executor import execute_write_file, init_store

        user = await store.create_user("parity_csv_user")
        init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
        csv = "name,role\nAda Lovelace,engineer\nGrace Hopper,admiral\n"

        await execute_write_file(
            {"path": "parity.csv", "content": csv}, str(user.id), "test"
        )
        written = await store.get_frame_by_name("file_parity.csv")

        uploaded_result = await upload_file_to_memory(
            "parity.csv", csv.encode(), "csv", store, user_id=user.id
        )
        uploaded = await store.get_frame(uploaded_result["frame_id"])

        async def slot_keys(frame_id):
            return sorted(s.key for s in await store.get_slots_for_frame(frame_id))

        async def safe_name(frame_id):
            slot = await store.get_slot(frame_id, "file_safe_name")
            return slot.value if slot else None

        assert written is not None and uploaded is not None
        assert await slot_keys(written.id) == await slot_keys(uploaded.id)
        # Values too, not just keys: file_safe_name must agree between the paths,
        # or read_file resolves one of them to the wrong on-disk location.
        assert await safe_name(written.id) == await safe_name(uploaded.id)
        # Entity slots now exist on the written frame (they did not before).
        assert any(k.startswith("entity_") for k in await slot_keys(written.id))

    @pytest.mark.asyncio
    async def test_write_file_json_matches_upload_memory(self, store, stub_llm):
        """Agent-written and uploaded JSON produce the same frame slot set."""
        import json

        from assistant.backend.main import upload_file_to_memory
        from assistant.backend.pipeline.tool_executor import execute_write_file, init_store

        user = await store.create_user("parity_json_user")
        init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
        payload = json.dumps({"lead": "Ada Lovelace", "project": "engine"})

        await execute_write_file(
            {"path": "parity.json", "content": payload}, str(user.id), "test"
        )
        written = await store.get_frame_by_name("file_parity.json")

        uploaded_result = await upload_file_to_memory(
            "parity.json", payload.encode(), "json", store, user_id=user.id
        )
        uploaded = await store.get_frame(uploaded_result["frame_id"])

        async def slot_keys(frame_id):
            return sorted(s.key for s in await store.get_slots_for_frame(frame_id))

        assert written is not None and uploaded is not None
        assert await slot_keys(written.id) == await slot_keys(uploaded.id)

    @pytest.mark.asyncio
    async def test_write_file_nested_path_keeps_relative_safe_name(self, store, stub_llm):
        """A nested file stores its sandbox-relative path, so read resolves it."""
        from assistant.backend.pipeline.tool_executor import execute_write_file, init_store

        user = await store.create_user("parity_nested_user")
        init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")

        await execute_write_file(
            {"path": "parity_notes/weekly.md", "content": "hello"},
            str(user.id), "test",
        )
        from assistant.backend.pipeline.file_names import file_frame_name

        frame = await store.get_frame_by_name(file_frame_name("parity_notes/weekly.md"))
        assert frame is not None, "frame is named from the sandbox-relative path"
        safe = await store.get_slot(frame.id, "file_safe_name")
        assert safe is not None
        assert safe.value == "parity_notes/weekly.md"
        display = await store.get_slot(frame.id, "file_name")
        assert display is not None and display.value == "weekly.md"

    @pytest.mark.asyncio
    async def test_write_file_requires_extension(self, store, stub_llm):
        """A path with no extension is refused (no writer can be chosen)."""
        from assistant.backend.pipeline.tool_executor import execute_write_file

        result = await execute_write_file({"path": "noext", "content": "x"}, "1", "test")
        assert not result.success
        assert "extension" in result.error

    async def test_the_agent_can_write_a_geojson_file(self, client, store):
        """`.geojson` is writable, so the agent writes a map rather than a `.json`.

        Regression, from a live session's log:

            write_file(path='ship-tracker.geojson') -> failed: cannot write .geojson:
              no writer. Writable formats: csv, docx, ics, json, md, ...
            write_file(path='ship-tracker.json') -> ok

        The model asked for a map, was refused, and fell back to a `.json` the map page
        would not list. GeoJSON *is* JSON, so it shares the JSON writer — and the
        file it writes is a map the page can find.
        """
        from assistant.backend.pipeline.tool_executor import execute_write_file

        user_id = client.post("/users", params={"name": "mapper"}).json()["id"]
        result = await execute_write_file(
            {
                "path": "track.geojson",
                "content": '{"type": "FeatureCollection", "features": []}',
            },
            str(user_id),
            "sess",
        )

        assert result.success, result.error
        assert "track.geojson" in client.get("/map/files").json()["files"]

    @pytest.mark.asyncio
    async def test_agent_written_file_appears_in_files_list(self, client, store):
        """A write_file'd file shows up in GET /files/list.

        Regression: /files/list filtered to source_type=='file_upload', so every
        agent-written file (file_create) was invisible in the Files page even
        though it was on disk and in the graph. The user saw an empty list after
        asking the agent to save something.
        """
        from assistant.backend.pipeline.tool_executor import execute_write_file

        user_id = client.post("/users", params={"name": "lister"}).json()["id"]
        await execute_write_file(
            {"path": "visible_note.md", "content": "# hi"}, str(user_id), "sess"
        )

        listed = client.get("/files/list", params={"user_id": user_id}).json()
        names = {entry["file_name"] for entry in listed}
        assert "visible_note.md" in names
        assert any(e["source_type"] == "file_create" for e in listed)


class TestFileListMetadataAndDownload:
    """The Files page needs a size and extension per row, and a real download.

    Regression: `/files/list` returned only the frame, so the grid rendered the
    frame type as the extension and `NaN` as the size, and there was no route
    that served a file's original bytes -- the `/content` route decodes as UTF-8,
    which is garbage for a binary document.
    """

    @pytest.mark.asyncio
    async def test_list_includes_ext_and_size(self, client, store, tmp_path):
        body = "# Hello\n"
        test_file = tmp_path / "notes.md"
        test_file.write_text(body)
        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("notes.md", f.read(), "text/markdown")},
            )
        assert resp.status_code == 200
        frame_id = resp.json()["frame_id"]

        entries = client.get("/files/list").json()
        entry = next(e for e in entries if e["id"] == frame_id)
        assert entry["file_ext"] == "md"
        assert entry["file_size"] == len(body.encode())

    @pytest.mark.asyncio
    async def test_download_returns_the_original_bytes(self, client, store, tmp_path):
        body = "# Hello\n"
        test_file = tmp_path / "notes.md"
        test_file.write_text(body)
        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("notes.md", f.read(), "text/markdown")},
            )
        assert resp.status_code == 200
        frame_id = resp.json()["frame_id"]

        download = client.get(f"/files/{frame_id}/download")
        assert download.status_code == 200
        assert download.content == body.encode()
        disposition = download.headers["content-disposition"]
        assert "attachment" in disposition
        assert "notes.md" in disposition

    @pytest.mark.asyncio
    async def test_inline_serves_the_real_mime_type_without_attachment(
        self, client, store, tmp_path
    ):
        """`?inline=true` renders in the browser (a PDF opens in a tab)."""
        body = b"%PDF-1.4 minimal"
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(body)
        with open(test_file, "rb") as f:
            resp = client.post(
                "/files/upload",
                files={"file": ("doc.pdf", f.read(), "application/pdf")},
            )
        assert resp.status_code == 200
        frame_id = resp.json()["frame_id"]

        inline = client.get(f"/files/{frame_id}/download?inline=true")
        assert inline.status_code == 200
        assert inline.content == body
        assert inline.headers["content-type"].startswith("application/pdf")
        # Inline: no attachment disposition, so the browser renders it.
        assert "content-disposition" not in inline.headers

    @pytest.mark.asyncio
    async def test_download_missing_file_is_404(self, client, store):
        assert client.get("/files/999999/download").status_code == 404


def _upload_file(client, tmp_path, name: str, content: bytes = b"hello") -> int:
    path = tmp_path / name
    path.write_bytes(content)
    with open(path, "rb") as f:
        resp = client.post("/files/upload", files={"file": (name, f.read())})
    assert resp.status_code == 200
    return resp.json()["frame_id"]


class TestFileRenameEndpoint:
    """`PATCH /files/{id}` renames the disk file and its memory frame together."""

    @pytest.mark.asyncio
    async def test_rename_updates_the_listed_display_name(self, client, store, tmp_path):
        frame_id = _upload_file(client, tmp_path, "old.md", b"# hi")

        renamed = client.patch(f"/files/{frame_id}", json={"new_name": "new.md"})
        assert renamed.status_code == 200
        assert renamed.json()["path"] == "new.md"

        entry = next(
            e for e in client.get("/files/list").json() if e["id"] == frame_id
        )
        assert entry["file_name"] == "new.md"

    @pytest.mark.asyncio
    async def test_rename_clash_is_409(self, client, store, tmp_path):
        a = _upload_file(client, tmp_path, "a.md")
        _upload_file(client, tmp_path, "b.md")

        resp = client.patch(f"/files/{a}", json={"new_name": "b.md"})
        assert resp.status_code == 409

    @pytest.mark.asyncio
    async def test_rename_extension_change_is_400(self, client, store, tmp_path):
        frame_id = _upload_file(client, tmp_path, "old.md")

        resp = client.patch(f"/files/{frame_id}", json={"new_name": "new.docx"})
        assert resp.status_code == 400

    def test_rename_missing_file_is_404(self, client, store):
        assert (
            client.patch("/files/999999", json={"new_name": "x.md"}).status_code == 404
        )


class TestFileContentSaveEndpoint:
    """`PUT /files/{id}/content` saves edited text through the one memory path."""

    @pytest.mark.asyncio
    async def test_save_writes_the_file_and_refreshes_memory(
        self, client, store, tmp_path
    ):
        frame_id = _upload_file(client, tmp_path, "notes.md", b"# old")

        resp = client.put(
            f"/files/{frame_id}/content", json={"content": "# new\n\nmore"}
        )
        assert resp.status_code == 200
        assert resp.json()["size"] == len(b"# new\n\nmore")

        # The bytes changed on disk...
        assert (
            client.get(f"/files/{frame_id}/content").json()["content"]
            == "# new\n\nmore"
        )
        # ...and memory followed (apply_file_to_memory ran: the size slot moved).
        entry = next(
            e for e in client.get("/files/list").json() if e["id"] == frame_id
        )
        assert entry["file_size"] == len(b"# new\n\nmore")

    @pytest.mark.asyncio
    async def test_save_refuses_a_binary_document(self, client, store):
        # A textarea cannot round-trip binary bytes; the ext gate refuses before
        # any write, so the frame needs only the slots the route reads.
        user = await store.create_user("save_binary_user")
        frame = await store.create_frame(
            "file_report.docx", "entity", owner_user_id=user.id
        )
        await store.upsert_slot(frame.id, "file_ext", "docx")
        await store.upsert_slot(frame.id, "file_safe_name", "report.docx")

        resp = client.put(f"/files/{frame.id}/content", json={"content": "text"})
        assert resp.status_code == 415

    def test_save_missing_file_is_404(self, client, store):
        assert (
            client.put("/files/999999/content", json={"content": "x"}).status_code
            == 404
        )



@pytest.mark.asyncio
async def test_rewriting_a_file_moves_its_updated_at(store):
    """A file frame's ``updated_at`` must move when its bytes change.

    Regression: ``apply_file_to_memory`` refreshed the file's slots (so the size was
    right) but never the frame row, so ``frames.updated_at`` stayed at creation — and
    the Files list shows and sorts on exactly that, so an edited file never moved up.
    """
    await store.create_user("tester")  # frames need an owner (FK to users.id)
    common = dict(
        frame_name="file_moved.txt",
        safe_filename="moved.txt",
        ext="txt",
        user_id=1,
        source_type="file_create",
        source_reliability=0.9,
    )

    await apply_file_to_memory(store, content_bytes=b"first", **common)
    # Backdate the frame instead of sleeping: `datetime('now')` has one-second
    # resolution, and a 1.1s sleep was the price of waiting for the clock. The
    # property under test is that an edit sets a *newer* timestamp, not that the
    # clock ticked.
    async with aiosqlite_connect(store.db_path) as db:
        await db.execute(
            "UPDATE frames SET updated_at = datetime('now', '-1 hour') WHERE name = ?",
            ("file_moved.txt",),
        )
        await db.commit()
    created = await store.get_frame_by_name("file_moved.txt")

    await apply_file_to_memory(store, content_bytes=b"second, and longer", **common)
    edited = await store.get_frame_by_name("file_moved.txt")

    assert edited.updated_at > created.updated_at, (
        "an edit must move the frame's updated_at, or the Files list never re-sorts"
    )


@pytest.mark.asyncio
async def test_upload_writes_to_the_active_account_sandbox_root(store, tmp_path):
    """Account 2's upload must land under its own root, not hardcoded /app/data."""
    from assistant.backend.main import upload_file_to_memory
    from assistant.backend.pipeline import filesystem

    user = await store.create_user("sandbox_upload_user")
    account_root = tmp_path / "users" / str(user.id)
    account_root.mkdir(parents=True)
    filesystem.set_active_root(account_root)
    try:
        result = await upload_file_to_memory(
            "notes.txt", b"hello account", "txt", store, user.id
        )
        assert (account_root / "notes.txt").read_bytes() == b"hello account"
        assert not (filesystem.SANDBOX_ROOT / "notes.txt").exists()
        frame = await store.get_frame_by_name("file_notes.txt")
        assert frame is not None
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
        assert slots["file_safe_name"] == "notes.txt"
        assert slots["file_name"] == "notes.txt"
        assert result["file_name"] == "notes.txt"
    finally:
        filesystem.set_active_root(None)
        (filesystem.SANDBOX_ROOT / "notes.txt").unlink(missing_ok=True)


class TestHierarchicalFileBrowserApi:
    """H2: folder browsing, path-based mutations, upload target, isolation."""

    @pytest.mark.asyncio
    async def test_browse_nested_folders_enriches_frames_and_shows_untracked(
        self, client, store
    ):
        from assistant.backend.pipeline import filesystem

        created = client.post("/files/folders", json={"path": "characters"})
        assert created.status_code == 200, created.text
        assert created.json()["path"] == "characters"
        nested = client.post("/files/folders", json={"path": "characters/villains"})
        assert nested.status_code == 200

        uploaded = client.post(
            "/files/upload",
            params={"path": "characters"},
            files={"file": ("hero.md", b"# Hero")},
        )
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json()["path"] == "characters/hero.md"
        assert (filesystem.SANDBOX_ROOT / "characters/hero.md").read_bytes() == b"# Hero"
        assert not (filesystem.SANDBOX_ROOT / "hero.md").exists()

        (filesystem.SANDBOX_ROOT / "characters/raw-notes.txt").write_text("on disk")
        (filesystem.SANDBOX_ROOT / "characters/.hidden").write_text("hidden")

        # A frame whose file is gone (left by an older/host edit) is not shown
        # and does not break the disk-backed listing.
        stale = await store.create_frame(
            "file_characters%2Fgone.md", "entity", source_type="file_create",
            owner_user_id=client.user_id,
        )
        await store.upsert_slot(
            stale.id, "file_name", "gone.md", source_type="file_create"
        )
        await store.upsert_slot(
            stale.id, "file_safe_name", "characters/gone.md", source_type="file_create"
        )

        root = client.get("/files/browse")
        assert root.status_code == 200
        root_body = root.json()
        assert root_body["path"] == ""
        assert root_body["parent"] is None
        assert [f["name"] for f in root_body["folders"]] == ["characters"]
        assert all(f["name"] != "users" for f in root_body["folders"])

        root_counted = client.get(
            "/files/browse", params={"include_counts": "true"}
        )
        assert root_counted.status_code == 200
        assert root_counted.json()["folders"][0]["file_count"] == 3

        listing = client.get("/files/browse", params={"path": "characters"})
        assert listing.status_code == 200
        body = listing.json()
        assert body["path"] == "characters"
        assert body["parent"] == ""
        assert [f["path"] for f in body["folders"]] == ["characters/villains"]
        files = {entry["name"]: entry for entry in body["files"]}
        assert set(files) == {"hero.md", "raw-notes.txt"}  # dotfile hidden
        assert files["hero.md"]["path"] == "characters/hero.md"
        assert files["hero.md"]["frame_id"] is not None
        assert files["hero.md"]["file_name"] == "hero.md"
        assert files["raw-notes.txt"]["frame_id"] is None
        assert files["raw-notes.txt"]["file_size"] == len(b"on disk")

        hidden = client.get(
            "/files/browse", params={"path": "characters", "include_hidden": "true"}
        )
        assert ".hidden" in [entry["name"] for entry in hidden.json()["files"]]

        # List response now carries the relative path too.
        listed = client.get("/files/list").json()
        hero = next(entry for entry in listed if entry["file_name"] == "hero.md")
        assert hero["path"] == "characters/hero.md"

    @pytest.mark.asyncio
    async def test_list_files_tool_lists_untracked_and_download_frames(
        self, client, store
    ):
        from assistant.backend.pipeline import filesystem
        from assistant.backend.pipeline.tool_executor import execute_list_files

        user_id = str(client.user_id)
        assert client.post("/files/folders", json={"path": "characters"}).status_code == 200
        uploaded = client.post(
            "/files/upload",
            params={"path": "characters"},
            files={"file": ("hero.md", b"# Hero")},
        )
        assert uploaded.status_code == 200
        (filesystem.SANDBOX_ROOT / "characters/raw-notes.txt").write_text("on disk")

        download = await store.create_frame(
            "file_characters%2Fdownloaded.pdf",
            "entity",
            source_type="download",
            owner_user_id=client.user_id,
            source_reliability=0.7,
        )
        await store.upsert_slot(
            download.id, "file_name", "downloaded.pdf", source_type="download"
        )
        await store.upsert_slot(
            download.id, "file_safe_name", "characters/downloaded.pdf", source_type="download"
        )
        await store.upsert_slot(
            download.id, "file_ext", "pdf", source_type="download"
        )
        await store.upsert_slot(
            download.id, "file_size", "4", source_type="download"
        )
        (filesystem.SANDBOX_ROOT / "characters/downloaded.pdf").write_bytes(b"%PDF")

        result = await execute_list_files({}, user_id, "test")
        assert result.success
        by_path = {entry["path"]: entry for entry in result.data["files"]}
        assert by_path["characters/hero.md"]["frame_id"] == uploaded.json()["frame_id"]
        assert by_path["characters/raw-notes.txt"]["frame_id"] is None
        assert by_path["characters/raw-notes.txt"]["file_size"] == len(b"on disk")
        assert by_path["characters/downloaded.pdf"]["frame_id"] == download.id

    @pytest.mark.asyncio
    async def test_index_now_endpoint_reconciles_disk_file(self, client, store):
        from assistant.backend.pipeline import filesystem

        (filesystem.SANDBOX_ROOT / "indexed.md").write_text("# Indexed")
        response = client.post("/files/index")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["indexed"] == ["indexed.md"]
        assert body["indexed_count"] == 1

        listing = client.get("/files/browse").json()
        entry = next(item for item in listing["files"] if item["name"] == "indexed.md")
        assert entry["frame_id"] is not None
        assert entry["source_type"] == "file_index"
        slots = {
            slot.key: slot.value
            for slot in await store.get_slots_for_frame(entry["frame_id"])
        }
        assert slots["file_safe_name"] == "indexed.md"
        assert "file_content" not in slots
        assert "file_content_preview" not in slots

    @pytest.mark.asyncio
    async def test_folder_create_and_upload_validation(self, client):
        assert client.post("/files/folders", json={"path": ""}).status_code == 400
        assert client.post("/files/folders", json={"path": "a/b"}).status_code == 404
        created = client.post("/files/folders", json={"path": "a/b", "parents": True})
        assert created.status_code == 200
        assert client.post("/files/folders", json={"path": "a/b"}).status_code == 409
        bad = client.post(
            "/files/upload",
            params={"path": "missing"},
            files={"file": ("x.txt", b"x")},
        )
        assert bad.status_code == 404
        traversal = client.post(
            "/files/upload",
            params={"path": "../escape"},
            files={"file": ("x.txt", b"x")},
        )
        assert traversal.status_code == 400

    @pytest.mark.asyncio
    async def test_image_upload_accepts_valid_png_and_rejects_corrupt_bytes(self, client):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        ok = client.post("/files/upload", files={"file": ("photo.png", png)})
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["path"] == "photo.png"
        assert body["content_preview"] == ""
        assert body["file_ext"] == "png"

        bad = client.post(
            "/files/upload", files={"file": ("bad.png", b"not an image")}
        )
        assert bad.status_code == 400
        assert "Invalid .png image data" in bad.json()["detail"]

        unsupported = client.post(
            "/files/upload", files={"file": ("anim.gif", b"GIF89a")}
        )
        assert unsupported.status_code == 400

    @pytest.mark.asyncio
    async def test_raw_read_and_download_work_for_tracked_and_untracked_files(self, client):
        from assistant.backend.pipeline import filesystem

        (filesystem.SANDBOX_ROOT / "notes.txt").write_text("untracked bytes")
        raw = client.get("/files/raw", params={"path": "notes.txt"})
        assert raw.status_code == 200, raw.text
        assert raw.json()["content"] == "untracked bytes"
        assert raw.json()["frame_id"] is None
        assert raw.json()["file_name"] == "notes.txt"

        # Reading is from disk on every call; an edit is immediately visible.
        (filesystem.SANDBOX_ROOT / "notes.txt").write_text("edited bytes")
        edited = client.get("/files/raw", params={"path": "notes.txt"})
        assert edited.json()["content"] == "edited bytes"

        dl = client.get("/files/raw/download", params={"path": "notes.txt"})
        assert dl.status_code == 200 and dl.content == b"edited bytes"
        inline = client.get(
            "/files/raw/download", params={"path": "notes.txt", "inline": "true"}
        )
        assert inline.status_code == 200 and inline.content == b"edited bytes"

        uploaded = client.post(
            "/files/upload", files={"file": ("tracked.txt", b"tracked bytes")}
        )
        assert uploaded.status_code == 200
        raw_tracked = client.get("/files/raw", params={"path": "tracked.txt"})
        assert raw_tracked.json()["frame_id"] == uploaded.json()["frame_id"]
        assert raw_tracked.json()["content"] == "tracked bytes"

        assert client.get("/files/raw", params={"path": "../etc/passwd"}).status_code == 400
        assert client.get("/files/raw", params={"path": "absent.txt"}).status_code == 404
        assert client.get("/files/raw/download", params={"path": "absent.txt"}).status_code == 404

    @pytest.mark.asyncio
    async def test_move_file_and_folder_keeps_frames_in_sync(self, client, store):
        from assistant.backend.pipeline import filesystem
        from assistant.backend.pipeline.file_names import file_frame_name

        assert client.post("/files/folders", json={"path": "project_a"}).status_code == 200
        assert client.post("/files/folders", json={"path": "project_b"}).status_code == 200
        up = client.post(
            "/files/upload",
            params={"path": "project_a"},
            files={"file": ("notes.txt", b"project a")},
        )
        assert up.status_code == 200
        frame_id = up.json()["frame_id"]

        moved = client.post(
            "/files/move",
            json={"from_path": "project_a/notes.txt", "to_path": "project_b/notes.txt"},
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["moved_files"] == 1
        assert moved.json()["moved_frames"] == 1
        assert not (filesystem.SANDBOX_ROOT / "project_a/notes.txt").exists()
        assert (filesystem.SANDBOX_ROOT / "project_b/notes.txt").read_bytes() == b"project a"
        frame = await store.get_frame(frame_id)
        assert frame is not None and frame.name == file_frame_name("project_b/notes.txt")
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame_id)}
        assert slots["file_safe_name"] == "project_b/notes.txt"
        assert slots["file_name"] == "notes.txt"

        # Move a whole folder (with tracked + untracked files) -> frames follow.
        (filesystem.SANDBOX_ROOT / "project_b/untracked.txt").write_text("raw")
        assert client.post("/files/folders", json={"path": "archive"}).status_code == 200
        folder_move = client.post(
            "/files/move",
            json={"from_path": "project_b", "to_path": "archive/project_b"},
        )
        assert folder_move.status_code == 200, folder_move.text
        assert folder_move.json()["moved_files"] == 2
        assert folder_move.json()["moved_frames"] == 1
        assert (
            filesystem.SANDBOX_ROOT / "archive/project_b/notes.txt"
        ).read_bytes() == b"project a"
        assert (filesystem.SANDBOX_ROOT / "archive/project_b/untracked.txt").read_text() == "raw"
        assert not (filesystem.SANDBOX_ROOT / "project_b").exists()
        frame = await store.get_frame(frame_id)
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame_id)}
        assert frame.name == file_frame_name("archive/project_b/notes.txt")
        assert slots["file_safe_name"] == "archive/project_b/notes.txt"

        # Refusals: existing destination, folder into itself, traversal, missing parent.
        assert client.post(
            "/files/move",
            json={
                "from_path": "archive/project_b/notes.txt",
                "to_path": "archive/project_b/notes.txt",
            },
        ).status_code == 409
        assert client.post(
            "/files/move",
            json={"from_path": "archive", "to_path": "archive/inside"},
        ).status_code == 400
        assert client.post(
            "/files/move",
            json={"from_path": "../x", "to_path": "y"},
        ).status_code == 400
        assert client.post(
            "/files/move",
            json={"from_path": "archive/project_b/notes.txt", "to_path": "no_parent/x.txt"},
        ).status_code == 404

    @pytest.mark.asyncio
    async def test_delete_path_file_and_folder_prunes_frames(self, client, store):
        from assistant.backend.pipeline import filesystem
        from assistant.backend.pipeline.file_names import file_frame_name

        assert client.post("/files/folders", json={"path": "trash"}).status_code == 200
        assert client.post("/files/folders", json={"path": "trash/sub"}).status_code == 200
        up = client.post(
            "/files/upload",
            params={"path": "trash/sub"},
            files={"file": ("old.txt", b"old")},
        )
        assert up.status_code == 200
        frame_id = up.json()["frame_id"]
        (filesystem.SANDBOX_ROOT / "trash/sub/raw.txt").write_text("raw")

        nonempty = client.delete("/files/path", params={"path": "trash"})
        assert nonempty.status_code == 409
        assert (filesystem.SANDBOX_ROOT / "trash/sub/old.txt").exists()

        deleted = client.delete(
            "/files/path", params={"path": "trash", "recursive": "true"}
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["files_removed"] == 2
        assert deleted.json()["pruned_frames"] == 1
        assert not (filesystem.SANDBOX_ROOT / "trash").exists()
        assert await store.get_frame(frame_id) is None
        assert await store.get_frame_by_name(file_frame_name("trash/sub/old.txt")) is None
        assert client.delete("/files/path", params={"path": "trash"}).status_code == 404
        assert client.delete("/files/path", params={"path": ".."}).status_code == 400
        assert client.delete("/files/path", params={"path": "trash/../x"}).status_code == 400

    @pytest.mark.asyncio
    async def test_legacy_root_users_subtree_and_escaping_symlinks_are_denied(
        self, client, tmp_path
    ):
        from assistant.backend.pipeline import filesystem

        other = filesystem.SANDBOX_ROOT / "users" / "2"
        other.mkdir(parents=True, exist_ok=True)
        (other / "secret.txt").write_text("other account")
        try:
            root = client.get("/files/browse")
            assert root.status_code == 200
            assert "users" not in [entry["name"] for entry in root.json()["folders"]]

            for path in ("users", "users/2", "users/2/secret.txt"):
                assert client.get("/files/browse", params={"path": path}).status_code == 400
                assert client.get("/files/raw", params={"path": path}).status_code == 400
                assert client.get("/files/raw/download", params={"path": path}).status_code == 400
                created = client.post("/files/folders", json={"path": f"{path}/new"})
                assert created.status_code == 400
                assert client.post(
                    "/files/move",
                    json={"from_path": path, "to_path": "elsewhere"},
                ).status_code == 400
                assert client.delete("/files/path", params={"path": path}).status_code == 400
            upload = client.post(
                "/files/upload",
                params={"path": "users/2"},
                files={"file": ("x.txt", b"x")},
            )
            assert upload.status_code == 400

            outside = tmp_path / "outside.txt"
            outside.write_text("outside")
            link = filesystem.SANDBOX_ROOT / "escape-link.txt"
            link.symlink_to(outside)
            try:
                assert not any(
                    entry["name"] == "escape-link.txt"
                    for entry in client.get("/files/browse").json()["files"]
                )
                raw = client.get("/files/raw", params={"path": "escape-link.txt"})
                assert raw.status_code == 400
                deleted = client.delete(
                    "/files/path", params={"path": "escape-link.txt"}
                )
                assert deleted.status_code == 400
            finally:
                link.unlink(missing_ok=True)
        finally:
            import shutil

            shutil.rmtree(filesystem.SANDBOX_ROOT / "users", ignore_errors=True)

    @pytest.mark.asyncio
    async def test_patch_rename_of_nested_file_keeps_folder_and_updates_path(self, client, store):
        from assistant.backend.pipeline import filesystem
        from assistant.backend.pipeline.file_names import file_frame_name

        assert client.post("/files/folders", json={"path": "characters"}).status_code == 200
        uploaded = client.post(
            "/files/upload",
            params={"path": "characters"},
            files={"file": ("the_trickster.md", b"# trickster")},
        )
        assert uploaded.status_code == 200
        frame_id = uploaded.json()["frame_id"]
        renamed = client.patch(
            f"/files/{frame_id}", json={"new_name": "the_champion.md"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["path"] == "characters/the_champion.md"
        assert (filesystem.SANDBOX_ROOT / "characters/the_champion.md").is_file()
        assert not (filesystem.SANDBOX_ROOT / "the_champion.md").exists()
        frame = await store.get_frame(frame_id)
        assert frame is not None and frame.name == file_frame_name(
            "characters/the_champion.md"
        )
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame_id)}
        assert slots["file_name"] == "the_champion.md"
        assert slots["file_safe_name"] == "characters/the_champion.md"
        entry = next(
            e for e in client.get("/files/list").json() if e["id"] == frame_id
        )
        assert entry["path"] == "characters/the_champion.md"
