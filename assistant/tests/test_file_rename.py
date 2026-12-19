"""`rename_file`: the disk file and its memory frame move together.

Regression: renaming a file had no tool, so the model flailed through
read+write+delete and could not complete it (a live turn asked to rename a
calendar). A rename is a first-class file operation; this pins that the disk file
moves, the ``file_<name>`` frame moves with it, and a clash or an extension change
is refused rather than silently applied.
"""

from __future__ import annotations

import pytest

from assistant.backend.pipeline import filesystem
from assistant.backend.pipeline.file_names import (
    file_frame_name,
    file_row_frame_name,
)

_SANDBOX_FILES = ("rename_old.txt", "rename_new.txt", "rename_taken.txt")


def _cleanup() -> None:
    for name in _SANDBOX_FILES:
        (filesystem.SANDBOX_ROOT / name).unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_rename_moves_the_file_and_its_frame(store, stub_llm):
    from assistant.backend.pipeline.tool_executor import (
        execute_read_file,
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_user")
    uid = str(user.id)
    try:
        await execute_write_file({"path": "rename_old.txt", "content": "hello"}, uid, "s")
        assert (filesystem.SANDBOX_ROOT / "rename_old.txt").exists()

        result = await execute_rename_file(
            {"path": "rename_old.txt", "new_name": "rename_new.txt"}, uid, "s"
        )
        assert result.success, result.error
        assert not (filesystem.SANDBOX_ROOT / "rename_old.txt").exists()
        assert (filesystem.SANDBOX_ROOT / "rename_new.txt").exists()

        assert await store.get_frame_by_name("file_rename_old.txt") is None
        frame = await store.get_frame_by_name("file_rename_new.txt")
        assert frame is not None
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
        assert slots["file_name"] == "rename_new.txt"
        assert slots["file_safe_name"] == "rename_new.txt"

        read = await execute_read_file({"path": "rename_new.txt"}, uid, "s")
        assert read.success and read.data["content"] == "hello"
    finally:
        _cleanup()


@pytest.mark.asyncio
async def test_rename_refuses_to_overwrite(store, stub_llm):
    from assistant.backend.pipeline.tool_executor import (
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_user")
    uid = str(user.id)
    try:
        await execute_write_file({"path": "rename_old.txt", "content": "a"}, uid, "s")
        await execute_write_file({"path": "rename_taken.txt", "content": "b"}, uid, "s")

        result = await execute_rename_file(
            {"path": "rename_old.txt", "new_name": "rename_taken.txt"}, uid, "s"
        )
        assert not result.success
        assert "already exists" in result.error
        assert (filesystem.SANDBOX_ROOT / "rename_old.txt").exists()
    finally:
        _cleanup()


@pytest.mark.asyncio
async def test_rename_refuses_an_extension_change(store, stub_llm):
    from assistant.backend.pipeline.tool_executor import (
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_user")
    uid = str(user.id)
    try:
        await execute_write_file({"path": "rename_old.txt", "content": "a"}, uid, "s")

        result = await execute_rename_file(
            {"path": "rename_old.txt", "new_name": "rename_new.docx"}, uid, "s"
        )
        assert not result.success
        assert "extension" in result.error
        assert (filesystem.SANDBOX_ROOT / "rename_old.txt").exists()
    finally:
        _cleanup()


@pytest.mark.asyncio
async def test_rename_keeps_display_name_and_path_distinct_for_a_nested_file(
    store, stub_llm
):
    """A nested file's display name is its basename, not its sandbox path.

    Regression: rename wrote the path into *both* `file_name` and
    `file_safe_name`, so a nested file's display name became `nested/x.txt` (and
    an upload lost its original name).
    """
    import shutil

    from assistant.backend.pipeline.tool_executor import (
        execute_read_file,
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_nested_user")
    uid = str(user.id)
    try:
        await execute_write_file(
            {"path": "rename_nested/old.txt", "content": "hi"}, uid, "s"
        )

        result = await execute_rename_file(
            {"path": "rename_nested/old.txt", "new_name": "new.txt"}, uid, "s"
        )
        assert result.success, result.error
        assert result.data["path"] == "rename_nested/new.txt"

        frame = await store.get_frame_by_name(file_frame_name("rename_nested/new.txt"))
        assert frame is not None
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
        assert slots["file_name"] == "new.txt"  # display name = basename
        assert slots["file_safe_name"] == "rename_nested/new.txt"  # path

        read = await execute_read_file({"path": "rename_nested/new.txt"}, uid, "s")
        assert read.success and read.data["content"] == "hi"
    finally:
        shutil.rmtree(filesystem.SANDBOX_ROOT / "rename_nested", ignore_errors=True)


@pytest.mark.asyncio
async def test_rename_renames_csv_row_frames(store, stub_llm):
    """CSV row children embed the parent's base; a rename must move them too.

    Regression: after renaming a CSV, its row frames kept the old base
    (`file_<old>.csv_row_N`), so memory still named the file by its old name.
    """
    from assistant.backend.pipeline.tool_executor import (
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_csv_user")
    uid = str(user.id)
    try:
        csv = "name,city\nalice,austin\nbob,dallas\n"
        await execute_write_file({"path": "rename_people.csv", "content": csv}, uid, "s")
        assert await store.get_frame_by_name("file_rename_people.csv_row_1") is not None

        result = await execute_rename_file(
            {"path": "rename_people.csv", "new_name": "rename_contacts.csv"}, uid, "s"
        )
        assert result.success, result.error
        assert await store.get_frame_by_name("file_rename_people.csv_row_1") is None
        assert await store.get_frame_by_name("file_rename_contacts.csv_row_1") is not None
    finally:
        for name in ("rename_people.csv", "rename_contacts.csv"):
            (filesystem.SANDBOX_ROOT / name).unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_renaming_a_nested_file_keeps_its_folder(store, stub_llm):
    """Reported regression: characters/the_trickster.md -> characters/the_champion.md.

    The disk file must remain in ``characters/`` and the frame's path slot must
    stay nested while the display name is the basename, so a flat list cannot
    make the folder look lost.
    """
    import shutil

    from assistant.backend.pipeline.files import file_frame_for_path
    from assistant.backend.pipeline.tool_executor import (
        execute_read_file,
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("rename_characters_user")
    uid = str(user.id)
    try:
        created = await execute_write_file(
            {"path": "characters/the_trickster.md", "content": "# trickster"}, uid, "s"
        )
        assert created.success, created.error
        old_frame_name = file_frame_name("characters/the_trickster.md")
        assert await store.get_frame_by_name(old_frame_name) is not None

        result = await execute_rename_file(
            {"path": "characters/the_trickster.md", "new_name": "the_champion.md"},
            uid,
            "s",
        )
        assert result.success, result.error
        assert result.data["path"] == "characters/the_champion.md"

        assert (filesystem.SANDBOX_ROOT / "characters/the_champion.md").is_file()
        assert not (filesystem.SANDBOX_ROOT / "characters/the_trickster.md").exists()
        assert not (filesystem.SANDBOX_ROOT / "the_champion.md").exists()

        frame = await file_frame_for_path(store, "characters/the_champion.md")
        assert frame is not None
        assert frame.name == file_frame_name("characters/the_champion.md")
        slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
        assert slots["file_name"] == "the_champion.md"
        assert slots["file_safe_name"] == "characters/the_champion.md"
        assert await store.get_frame_by_name(old_frame_name) is None

        read = await execute_read_file({"path": "characters/the_champion.md"}, uid, "s")
        assert read.success and read.data["content"] == "# trickster"
    finally:
        shutil.rmtree(filesystem.SANDBOX_ROOT / "characters", ignore_errors=True)


@pytest.mark.asyncio
async def test_same_basename_in_two_folders_are_independent_frames(store, stub_llm):
    """Path-qualified frames: two projects' notes.md never share/delete each other."""
    import shutil

    from assistant.backend.pipeline.files import file_frame_for_path
    from assistant.backend.pipeline.tool_executor import (
        execute_delete_file,
        execute_rename_file,
        execute_write_file,
        init_store,
    )

    init_store(store.db_path, embed_fn=stub_llm.embed, embedding_model="nomic-embed-text")
    user = await store.create_user("duplicate_basename_user")
    uid = str(user.id)
    try:
        for folder in ("project_a", "project_b"):
            result = await execute_write_file(
                {"path": f"{folder}/notes.md", "content": f"# {folder}"}, uid, "s"
            )
            assert result.success, result.error

        a = await file_frame_for_path(store, "project_a/notes.md")
        b = await file_frame_for_path(store, "project_b/notes.md")
        assert a is not None and b is not None and a.id != b.id
        assert a.name == file_frame_name("project_a/notes.md")
        assert b.name == file_frame_name("project_b/notes.md")

        renamed = await execute_rename_file(
            {"path": "project_a/notes.md", "new_name": "readme.md"}, uid, "s"
        )
        assert renamed.success, renamed.error
        assert await file_frame_for_path(store, "project_a/notes.md") is None
        assert await file_frame_for_path(store, "project_a/readme.md") is not None
        assert await file_frame_for_path(store, "project_b/notes.md") is not None
        assert (filesystem.SANDBOX_ROOT / "project_b/notes.md").is_file()

        deleted = await execute_delete_file({"path": "project_b/notes.md"}, uid, "s")
        assert deleted.success, deleted.error
        assert await file_frame_for_path(store, "project_b/notes.md") is None
        surviving = await file_frame_for_path(store, "project_a/readme.md")
        assert surviving is not None
        assert (filesystem.SANDBOX_ROOT / "project_a/readme.md").is_file()
    finally:
        for folder in ("project_a", "project_b"):
            shutil.rmtree(filesystem.SANDBOX_ROOT / folder, ignore_errors=True)


@pytest.mark.asyncio
async def test_init_db_backfills_legacy_nested_file_frames(store):
    """Existing basename-named nested frames become path-qualified on startup."""
    from assistant.backend.db.schema import init_db

    user = await store.create_user("legacy_file_user")
    frame = await store.create_frame(
        "file_old.csv", "entity", source_type="file_create", owner_user_id=user.id
    )
    await store.upsert_slot(
        frame.id, "file_name", "characters/old.csv", source_type="file_create"
    )
    await store.upsert_slot(
        frame.id, "file_safe_name", "characters/old.csv", source_type="file_create"
    )
    child = await store.create_frame(
        "file_old.csv_row_1", "record", source_type="csv_row", owner_user_id=user.id
    )
    await store.create_association(frame.id, child.id, "part_of")
    # The session template already ran the backfill once; clear its marker so
    # this seeded legacy row exercises the migration.
    async with store._connect() as db:
        await db.execute(
            "DELETE FROM metadata WHERE key = 'file_frames_path_qualified_v1'"
        )
        await db.commit()

    await init_db(store.db_path)

    migrated = await store.get_frame_by_name(
        file_frame_name("characters/old.csv")
    )
    assert migrated is not None and migrated.id == frame.id
    assert await store.get_frame_by_name("file_old.csv") is None
    slots = {s.key: s.value for s in await store.get_slots_for_frame(frame.id)}
    assert slots["file_name"] == "old.csv"
    assert slots["file_safe_name"] == "characters/old.csv"
    child_migrated = await store.get_frame_by_name(
        file_row_frame_name("characters/old.csv", 1)
    )
    assert child_migrated is not None and child_migrated.id == child.id
