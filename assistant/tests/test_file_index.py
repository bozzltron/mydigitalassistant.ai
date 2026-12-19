"""H5: bounded reconciliation of host-dropped sandbox files into file frames."""

import json
import os

import pytest

from assistant.backend.memory.store import FILE_INDEX_SOURCE_TYPE
from assistant.backend.pipeline.file_index import index_sandbox_files
from assistant.backend.pipeline.file_names import file_frame_name


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """An isolated sandbox root that behaves like the legacy first-account root."""
    from assistant.backend.pipeline import filesystem

    root = tmp_path / "sandbox"
    root.mkdir()
    monkeypatch.setattr(filesystem, "SANDBOX_ROOT", root.resolve())
    filesystem.set_active_root(root)
    try:
        yield root
    finally:
        filesystem.set_active_root(None)


def _write(root, rel: str, data: bytes):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def _slots(store, frame_id: int) -> dict[str, str]:
    return {slot.key: slot.value for slot in await store.get_slots_for_frame(frame_id)}


@pytest.mark.asyncio
async def test_indexes_host_dropped_files_as_metadata_only(store, sandbox, tmp_path):
    user = await store.create_user("alice")
    _write(sandbox, "notes/hello.md", b"# Hello\n\nWorld")
    _write(sandbox, "characters/hero.txt", b"Hero")
    _write(sandbox, ".hidden/secret.txt", b"hidden")
    _write(sandbox, "users/2/secret.txt", b"other account")
    _write(sandbox, "blob.mp4", b"\x00\x00\x00 ftypmp42")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (sandbox / "escape-link.txt").symlink_to(outside)

    report = await index_sandbox_files(store, user_id=user.id)

    assert report["indexed_count"] == 2
    assert sorted(report["indexed"]) == [
        "characters/hero.txt",
        "notes/hello.md",
    ]
    assert {"path": "blob.mp4", "reason": "binary"} in report["skipped"]
    assert not any(
        path in (".hidden/secret.txt", "users/2/secret.txt", "escape-link.txt")
        for path in report["indexed"]
    )

    frame = await store.get_frame_by_name(file_frame_name("notes/hello.md"))
    assert frame is not None
    assert frame.source_type == FILE_INDEX_SOURCE_TYPE
    assert frame.owner_user_id == user.id
    slots = await _slots(store, frame.id)
    assert slots["file_name"] == "hello.md"
    assert slots["file_safe_name"] == "notes/hello.md"
    assert slots["file_ext"] == "md"
    assert "file_profile" in slots
    assert "file_mtime" in slots
    assert "file_content" not in slots
    assert "file_content_preview" not in slots

    assert await store.get_frame_by_name(file_frame_name("blob.mp4")) is None
    assert await store.get_frame_by_name(file_frame_name("users/2/secret.txt")) is None


@pytest.mark.asyncio
async def test_second_pass_does_not_reapply_unchanged_files(
    store, sandbox, monkeypatch
):
    import assistant.backend.pipeline.file_index as file_index

    user = await store.create_user("alice")
    _write(sandbox, "notes.md", b"first")

    calls = []
    real = file_index.apply_file_to_memory

    async def counting_apply(*args, **kwargs):
        calls.append(kwargs.get("safe_filename"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(file_index, "apply_file_to_memory", counting_apply)

    first = await index_sandbox_files(store, user_id=user.id)
    assert first["indexed_count"] == 1
    assert calls == ["notes.md"]

    calls.clear()
    second = await index_sandbox_files(store, user_id=user.id)
    assert second["indexed_count"] == 0
    assert second["unchanged_count"] == 1
    assert calls == []


@pytest.mark.asyncio
async def test_changed_file_updates_same_frame_and_metadata(store, sandbox):
    user = await store.create_user("alice")
    path = _write(sandbox, "notes.md", b"short")
    await index_sandbox_files(store, user_id=user.id)
    frame = await store.get_frame_by_name(file_frame_name("notes.md"))
    assert frame is not None
    before = await _slots(store, frame.id)

    path.write_bytes(b"much longer content now")
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 5))
    report = await index_sandbox_files(store, user_id=user.id)

    assert report["indexed_count"] == 1
    same = await store.get_frame_by_name(file_frame_name("notes.md"))
    assert same is not None and same.id == frame.id
    after = await _slots(store, frame.id)
    assert after["file_size"] == str(len(b"much longer content now"))
    assert after["file_size"] != before["file_size"]
    assert after["file_mtime"] != before["file_mtime"]
    assert "file_content" not in after
    assert json.loads(after["file_profile"])["kind"] == "markdown"


@pytest.mark.asyncio
async def test_bounded_pass_resumes_from_cursor(store, sandbox):
    user = await store.create_user("alice")
    for name in ("a.txt", "b.txt", "c.txt"):
        _write(sandbox, name, name.encode())

    first = await index_sandbox_files(store, user_id=user.id, max_files=1)
    assert first["indexed"] == ["a.txt"]
    assert first["budget_exhausted"] is True
    assert first["cursor"] == "a.txt"

    second = await index_sandbox_files(store, user_id=user.id, max_files=1)
    assert second["indexed"] == ["b.txt"]
    assert second["budget_exhausted"] is True
    assert second["cursor"] == "b.txt"

    third = await index_sandbox_files(store, user_id=user.id, max_files=1)
    assert third["indexed"] == ["c.txt"]
    assert third["budget_exhausted"] is False
    assert third["cursor"] is None

    fourth = await index_sandbox_files(store, user_id=user.id, max_files=1)
    assert fourth["indexed_count"] == 0
    assert fourth["unchanged_count"] == 3
    assert fourth["files_seen"] == 3
    frames = [
        frame
        for frame in await store.list_frames(owner_user_id=user.id)
        if frame.source_type == FILE_INDEX_SOURCE_TYPE
    ]
    assert len(frames) == 3


@pytest.mark.asyncio
async def test_stale_frame_is_reported_not_pruned(store, sandbox):
    user = await store.create_user("alice")
    path = _write(sandbox, "gone.md", b"exists first")
    await index_sandbox_files(store, user_id=user.id)
    frame = await store.get_frame_by_name(file_frame_name("gone.md"))
    assert frame is not None

    path.unlink()
    report = await index_sandbox_files(store, user_id=user.id)

    assert report["stale_count"] == 1
    assert report["stale"][0] == {"path": "gone.md", "frame_id": frame.id}
    still = await store.get_frame(frame.id)
    assert still is not None and still.deleted_at is None


@pytest.mark.asyncio
async def test_oversized_file_is_skipped_without_blocking_others(store, sandbox):
    user = await store.create_user("alice")
    _write(sandbox, "a-small.txt", b"small")
    _write(sandbox, "b-big.txt", b"x" * 100)
    _write(sandbox, "c-small.txt", b"small")

    report = await index_sandbox_files(store, user_id=user.id, max_bytes=50)

    assert report["indexed"] == ["a-small.txt", "c-small.txt"]
    assert {"path": "b-big.txt", "reason": "too_large"} in report["skipped"]
    assert await store.get_frame_by_name(file_frame_name("b-big.txt")) is None


@pytest.mark.asyncio
async def test_account_root_is_scoped_to_its_own_sandbox(store, tmp_path, monkeypatch):
    from assistant.backend.pipeline import filesystem

    data_root = tmp_path / "data"
    account_root = data_root / "users" / "2"
    account_root.mkdir(parents=True)
    monkeypatch.setattr(filesystem, "SANDBOX_ROOT", data_root.resolve())
    filesystem.set_active_root(account_root)
    try:
        user = await store.create_user("bob")
        _write(account_root, "notes.txt", b"account two")
        _write(data_root, "root.txt", b"account one")
        report = await index_sandbox_files(store, user_id=user.id)
        assert report["indexed"] == ["notes.txt"]
        frame = await store.get_frame_by_name(file_frame_name("notes.txt"))
        assert frame is not None and frame.owner_user_id == user.id
        assert await store.get_frame_by_name(file_frame_name("root.txt")) is None
        assert not (data_root / "notes.txt").exists()
    finally:
        filesystem.set_active_root(None)


@pytest.mark.asyncio
async def test_scheduler_helper_runs_a_pass(store, sandbox):
    from assistant.backend.scheduler.runner import _run_file_index

    user = await store.create_user("alice")
    _write(sandbox, "host.txt", b"from host")
    report = await _run_file_index(store, user.id)
    assert report is not None
    assert report["indexed"] == ["host.txt"]
