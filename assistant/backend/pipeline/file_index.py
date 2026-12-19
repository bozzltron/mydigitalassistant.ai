"""Reconcile host-dropped or mounted sandbox files into file frames.

Files copied into the sandbox have no memory frame until something indexes
them. This pass walks the active account's sandbox with the same visibility
rules as the files browser, reads changed/new files, and hands them to the one
write path ``apply_file_to_memory``. It is a metadata/profile index only:
memory holds pointers, derived shape and bounded entity slots — never file
content. File bytes stay on disk and reads continue through ``read_file``.

The pass is bounded and resumable: a per-pass file and byte budget plus a
cursor in the ``file_index_state`` system frame lets a large import finish over
several scheduler cycles without blocking chat or the scheduler loop. Stale
frames (a frame whose file is gone) are reported, never pruned automatically.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from assistant.backend.memory.store import (
    FILE_FRAME_SOURCE_TYPES,
    FILE_INDEX_SOURCE_TYPE,
    MemoryStore,
)
from assistant.backend.pipeline.file_names import file_frame_name
from assistant.backend.pipeline.files import apply_file_to_memory
from assistant.backend.pipeline.filesystem import (
    resolve_sandbox_path,
    walk_sandbox_files,
)

logger = logging.getLogger(__name__)

# Bounded list sizes in the API/CLI report; counts always stay exact.
_REPORT_LIST_LIMIT = 100
_SNIFF_BYTES = 4096
_FILE_INDEX_STATE_FRAME = "file_index_state"
_SOURCE_RELIABILITY = 0.7

# Formats that are binary documents on disk but have a real extractor. They
# must bypass the text sniff and go to extract_file_content.
_BINARY_DOC_EXTS = frozenset(
    {"pdf", "docx", "xlsx", "xls", "pptx", "odt", "ods", "odp", "rtf"}
)


@dataclass
class FileIndexReport:
    """Outcome of one bounded index pass."""

    files_seen: int
    indexed: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    stale: list[dict[str, object]] = field(default_factory=list)
    unchanged: int = 0
    budget_exhausted: bool = False
    cursor: str | None = None

    def to_dict(self) -> dict:
        return {
            "status": "ok",
            "files_seen": self.files_seen,
            "indexed": self.indexed,
            "indexed_count": len(self.indexed),
            "skipped": self.skipped[:_REPORT_LIST_LIMIT],
            "skipped_count": len(self.skipped),
            "stale": self.stale[:_REPORT_LIST_LIMIT],
            "stale_count": len(self.stale),
            "unchanged_count": self.unchanged,
            "budget_exhausted": self.budget_exhausted,
            "cursor": self.cursor,
        }


def _looks_like_text(sample: bytes) -> bool:
    """Cheap sniff: reject NUL bytes, invalid UTF-8 and control-heavy binary."""
    if not sample:
        return True
    if b"\x00" in sample:
        return False
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        text = decoder.decode(sample, final=False)
    except UnicodeDecodeError:
        return False
    if not text:
        return True
    controls = sum(
        1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r\f"
    )
    return controls / len(text) < 0.02


def _read_indexable_bytes(
    path: Path, ext: str, max_bytes: int
) -> tuple[str | None, bytes | None]:
    """Return ``(skip_reason, data)`` for one file in a worker thread."""
    try:
        stat = path.stat()
        if stat.st_size > max_bytes:
            return "too_large", None
        with path.open("rb") as handle:
            sample = handle.read(_SNIFF_BYTES)
            if ext not in _BINARY_DOC_EXTS and not _looks_like_text(sample):
                return "binary", None
            remaining = max_bytes - len(sample)
            if remaining < 0:
                return "too_large", None
            extra = handle.read(remaining + 1)
            if len(sample) + len(extra) > max_bytes:
                return "too_large", None
            return None, sample + extra
    except OSError:
        return "unreadable", None


async def _load_existing_file_frames(
    store: MemoryStore, owner_user_id: int | None
) -> dict[str, dict]:
    """Path -> frame metadata/marker slots for the account's file frames."""
    placeholders = ",".join("?" for _ in FILE_FRAME_SOURCE_TYPES)
    query = (
        "SELECT f.id, s.value, f.source_type FROM frames f "
        "JOIN slots s ON s.frame_id = f.id AND s.key = 'file_safe_name' "
        "WHERE f.deleted_at IS NULL AND f.priority > 0 "
        f"AND f.source_type IN ({placeholders})"
    )
    params: list = list(FILE_FRAME_SOURCE_TYPES)
    if owner_user_id is not None:
        query += " AND f.owner_user_id = ?"
        params.append(owner_user_id)
    query += " ORDER BY f.id"
    async with store._connect() as db:
        rows = await db.execute_fetchall(query, params)
    found: dict[str, dict] = {}
    for frame_id, path, source_type in rows:
        if not path or path in found:
            continue
        found[str(path)] = {
            "frame_id": int(frame_id),
            "source_type": source_type,
            "mtime": None,
            "size": None,
        }
    if not found:
        return found
    slots_by_id = await store.get_slots_for_frames(
        [info["frame_id"] for info in found.values()]
    )
    for info in found.values():
        slots = {slot.key: slot.value for slot in slots_by_id.get(info["frame_id"], [])}
        info["mtime"] = slots.get("file_mtime")
        info["size"] = slots.get("file_size")
    return found


async def _load_cursor(store: MemoryStore) -> str | None:
    frame = await store.get_frame_by_name(_FILE_INDEX_STATE_FRAME)
    if frame is None:
        return None
    slots = await store.get_slots_for_frame(frame.id)
    raw = next((slot.value for slot in slots if slot.key == "state"), None)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    cursor = data.get("cursor") if isinstance(data, dict) else None
    return str(cursor) if cursor else None


async def _save_cursor(store: MemoryStore, cursor: str | None) -> None:
    frame = await store.get_frame_by_name(_FILE_INDEX_STATE_FRAME)
    if frame is None:
        if cursor is None:
            return
        frame = await store.create_frame(
            _FILE_INDEX_STATE_FRAME,
            "system",
            confidence=1.0,
            priority=0.0,
            source_type="system",
        )
    await store.set_derived_slot(
        frame.id,
        "state",
        json.dumps({"cursor": cursor}),
        source_type="system",
    )


async def _index_one_file(
    store: MemoryStore,
    *,
    user_id: int | None,
    entry: dict,
    info: dict | None,
    byte_limit: int,
) -> tuple[str, str | None]:
    """Read and apply one new/changed file; returns ``(outcome, reason)``."""
    path = entry["path"]
    ext = entry.get("file_ext") or ""
    file_path = resolve_sandbox_path(path)
    status, data = await asyncio.to_thread(
        _read_indexable_bytes, file_path, ext, byte_limit
    )
    if status is not None or data is None:
        return "skipped", status or "unreadable"

    source_type = (
        info["source_type"]
        if info is not None and info.get("source_type")
        else FILE_INDEX_SOURCE_TYPE
    )
    try:
        summary = await apply_file_to_memory(
            store,
            frame_name=file_frame_name(path),
            safe_filename=path,
            ext=ext,
            content_bytes=data,
            user_id=user_id,
            source_type=source_type,
            source_reliability=_SOURCE_RELIABILITY,
            display_name=entry["name"],
        )
        frame_id = summary.get("frame_id")
        if frame_id is not None:
            await store.set_derived_slot(
                frame_id,
                "file_mtime",
                str(entry.get("mtime_ns", "")),
                source_type=source_type,
            )
    except Exception as exc:
        logger.warning("File index failed for %s: %s", path, exc)
        return "skipped", "error"
    return "indexed", None


async def index_sandbox_files(
    store: MemoryStore,
    *,
    user_id: int | None,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> dict:
    """Run one bounded file-index reconciliation pass for the active sandbox.

    New/changed files go through ``apply_file_to_memory`` with
    ``source_type="file_index"``; unchanged files are skipped using the derived
    ``file_mtime``/``file_size`` markers. Binary payloads with no supported
    extractor are skipped, oversized files are reported, and frames whose disk
    file is gone are reported as stale without being pruned. Returns the report
    as a plain dict (see ``FileIndexReport.to_dict``).
    """
    from assistant.backend.config import settings

    file_limit = max(
        1,
        int(
            settings.file_index_max_files_per_pass
            if max_files is None
            else max_files
        ),
    )
    byte_limit = max(
        1,
        int(
            settings.file_index_max_bytes_per_pass
            if max_bytes is None
            else max_bytes
        ),
    )

    entries = walk_sandbox_files("")
    disk_paths = {entry["path"] for entry in entries}
    existing = await _load_existing_file_frames(store, user_id)
    stale = [
        {"path": path, "frame_id": info["frame_id"]}
        for path, info in existing.items()
        if path not in disk_paths
    ]

    cursor = await _load_cursor(store)
    report = FileIndexReport(files_seen=len(entries), stale=stale)
    next_cursor = cursor
    bytes_used = 0

    for entry in entries:
        path = entry["path"]
        if cursor is not None and path <= cursor:
            continue

        info = existing.get(path)
        marker = str(entry.get("mtime_ns", ""))
        if (
            info is not None
            and info["mtime"] == marker
            and info["size"] == str(entry["size"])
        ):
            report.unchanged += 1
            next_cursor = path
            continue

        processed = len(report.indexed) + len(report.skipped)
        if processed >= file_limit:
            report.budget_exhausted = True
            break
        if entry["size"] > byte_limit:
            report.skipped.append({"path": path, "reason": "too_large"})
            next_cursor = path
            continue
        if processed > 0 and bytes_used + entry["size"] > byte_limit:
            report.budget_exhausted = True
            break

        outcome, reason = await _index_one_file(
            store,
            user_id=user_id,
            entry=entry,
            info=info,
            byte_limit=byte_limit,
        )
        if outcome == "indexed":
            report.indexed.append(path)
            bytes_used += entry["size"]
        else:
            report.skipped.append({"path": path, "reason": reason or "error"})
        next_cursor = path

    if not report.budget_exhausted:
        next_cursor = None
    report.cursor = next_cursor
    await _save_cursor(store, next_cursor)
    return report.to_dict()
