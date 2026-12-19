"""Sandbox filesystem operations with safety enforcement.

All file operations go through this module to ensure:
- Path traversal prevention (no ../ escape)
- Symlink validation (no links pointing outside sandbox)
- Size limits (configurable per operation)
- Atomic writes (temp file + rename)
"""

import shutil
from contextvars import ContextVar
from pathlib import Path

from assistant.backend.config import settings

# Sandbox root - all paths resolved relative to this
SANDBOX_ROOT = Path("/app/data").resolve()

# P4: each household member's files live under their own root. The first
# account keeps SANDBOX_ROOT itself, because the migrated brain's file frames
# reference paths at the root that already exist there. The root is set from
# the account's brain for the duration of a request or a scheduled run, so two
# accounts in flight cannot see each other's files.
_active_root: ContextVar[Path | None] = ContextVar("sandbox_root", default=None)


def set_active_root(root: Path | None) -> None:
    """Scope file operations to one account's sandbox (None restores the default)."""
    _active_root.set(root)

# No file-size limits. This is a local, disk-backed project: the user's disk is
# the limit and the user limits themselves. A cap here was never a safety control
# -- it was a policy on the user's own files, and it is why a 6.7 MB PDF that
# uploaded fine could not then be read. The one real bound is the model's context
# window, applied where text is handed to the model, not here.
MAX_GLOB_RESULTS = getattr(settings, "sandbox_max_glob_results", 1000)      # 1000 results


class SandboxError(Exception):
    """Base exception for sandbox violations."""
    pass


class PathTraversalError(SandboxError):
    """Raised when a path attempts to escape the sandbox."""
    pass


class SymlinkEscapeError(SandboxError):
    """Raised when a symlink points outside the sandbox."""
    pass


class DirectoryNotEmptyError(SandboxError):
    """Raised when deleting a non-empty folder without recursive=True."""
    pass


# On the legacy first-account root other accounts' sandboxes live in
# `/app/data/users/<id>`. The folder browser must treat that top-level subtree as
# reserved system space, not as a user project.
_RESERVED_LEGACY_ROOT_ENTRIES = ("users",)


def _is_legacy_root() -> bool:
    """True for account 1's root (the one that contains other accounts)."""
    return get_sandbox_root().resolve() == SANDBOX_ROOT


def _is_reserved_path(path: Path) -> bool:
    """True when ``path`` falls inside the legacy root's reserved users/ tree."""
    if not _is_legacy_root():
        return False
    try:
        rel = path.relative_to(get_sandbox_root())
    except ValueError:
        return True
    return bool(rel.parts) and rel.parts[0].lower() in _RESERVED_LEGACY_ROOT_ENTRIES


def normalize_sandbox_relative(
    relative_path: str | None, *, allow_root: bool = True
) -> str:
    """Canonical POSIX relative path for the public path routes.

    ``""`` is the sandbox root. Backslashes, absolute paths, NUL bytes and any
    ``..`` path component is refused rather than silently normalized; callers that
    want the tool behaviour of resolving ``a/../b`` still use
    ``resolve_sandbox_path`` directly.
    """
    raw = "" if relative_path is None else str(relative_path)
    if "\x00" in raw:
        raise PathTraversalError("Path contains a NUL byte")
    if "\\" in raw:
        raise PathTraversalError("Backslashes are not allowed in sandbox paths")
    if raw.strip() in ("", ".", "/"):
        if allow_root:
            return ""
        raise PathTraversalError("A path is required")
    if raw.startswith("/"):
        raise PathTraversalError("Path must be relative to the sandbox root")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathTraversalError(f"Path '{relative_path}' escapes sandbox")
        parts.append(part)
    if not parts:
        if allow_root:
            return ""
        raise PathTraversalError("A path is required")
    return "/".join(parts)


def resolve_sandbox_path(relative_path: str) -> Path:
    """Resolve a relative path within the sandbox, preventing traversal.

    Args:
        relative_path: Path relative to sandbox root (e.g., "notes/todo.txt")

    Returns:
        Absolute Path object within sandbox

    Raises:
        PathTraversalError: If path escapes sandbox
        ValueError: If path is empty or invalid
    """
    if not relative_path or not relative_path.strip():
        raise ValueError("Path cannot be empty")

    # Normalize: collapse .. and . but don't resolve symlinks yet
    # We want to check the logical path before following symlinks
    root = get_sandbox_root()
    requested = (root / relative_path).resolve()

    # Verify the resolved path is within sandbox
    try:
        requested.relative_to(root)
    except ValueError as e:
        raise PathTraversalError(f"Path '{relative_path}' escapes sandbox") from e
    if _is_reserved_path(requested):
        raise PathTraversalError(
            f"Path '{relative_path}' is reserved for another account's sandbox"
        )

    return requested


def validate_path_safety(path: Path) -> None:
    """Additional safety checks on a resolved path.

    Args:
        path: Already resolved absolute path

    Raises:
        SymlinkEscapeError: If symlink points outside sandbox
    """
    # Check symlinks - resolve and verify target is in sandbox.
    #
    # This is a security control and stays. The size check that used to live
    # below it was a file policy, not a safety property, and has been removed
    # (see the note on SANDBOX_ROOT).
    if path.is_symlink():
        try:
            target = path.resolve()
            target.relative_to(get_sandbox_root())
        except ValueError as e:
            raise SymlinkEscapeError("Symlink points outside sandbox") from e


def list_sandbox_files(pattern: str = "**/*") -> list[dict]:
    """List files matching a glob pattern within the sandbox.

    Args:
        pattern: Glob pattern relative to sandbox root (e.g., "*.txt", "notes/**/*.md")

    Returns:
        List of file dicts with path, size, modified time, extension
    """
    # Security: ensure pattern doesn't escape via parent traversal in the pattern itself
    # by checking the base directory of the pattern
    try:
        # Get the non-glob prefix of the pattern
        pattern_parts = Path(pattern).parts
        # If pattern starts with .. or uses absolute path, reject
        if any(p == ".." for p in pattern_parts) or Path(pattern).is_absolute():
            raise PathTraversalError(f"Glob pattern '{pattern}' attempts traversal")
    except PathTraversalError:
        raise
    except Exception:
        # If we can't parse pattern safely, default to listing root
        pattern = "**/*"

    root = get_sandbox_root()
    matches = list(root.glob(pattern))
    files = []

    for m in matches[:MAX_GLOB_RESULTS]:
        if _is_reserved_path(m):
            continue
        if m.is_file():
            try:
                rel = m.relative_to(root)
                files.append({
                    "path": str(rel),
                    "size": m.stat().st_size,
                    "modified": m.stat().st_mtime,
                    "ext": m.suffix.lstrip(".").lower()
                })
            except ValueError:
                # Skip files that somehow escaped (shouldn't happen)
                continue

    return files


def read_sandbox_file(relative_path: str) -> str:
    """Read a file from the sandbox as text.

    Args:
        relative_path: Path relative to sandbox root

    Returns:
        File content as string

    Raises:
        PathTraversalError, FileNotFoundError

    Note on binary formats: this reads bytes as UTF-8 with `errors="replace"`,
    which is correct for text files and meaningless for a PDF or a .docx. Callers
    that may be handed a document must go through
    `files.extract_file_content`, which dispatches on the extension. The
    `max_size` parameter that used to sit here was dead (no caller passed it) and
    is gone with the size limits.
    """
    path = resolve_sandbox_path(relative_path)
    validate_path_safety(path)

    if not path.exists():
        raise FileNotFoundError(f"File not found: {relative_path}")

    if not path.is_file():
        raise ValueError(f"Not a file: {relative_path}")

    return path.read_text(encoding="utf-8", errors="replace")


def write_sandbox_bytes(relative_path: str, data: bytes, overwrite: bool = False) -> Path:
    """Write bytes to the sandbox atomically.

    The bytes counterpart of ``write_sandbox_file``. Binary documents (docx, pdf,
    xlsx, …) cannot survive ``write_text``, so every writer funnels through here;
    text writers pass already-encoded bytes. One atomic-write implementation and
    one place for the traversal/symlink checks.

    Raises PathTraversalError, FileExistsError.
    """
    path = resolve_sandbox_path(relative_path)
    validate_path_safety(path)

    if path.exists() and not overwrite:
        raise FileExistsError(f"File exists: {relative_path} (use overwrite=True)")

    # Atomic write: write to temp file then rename.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")

    try:
        tmp_path.write_bytes(data)
        tmp_path.rename(path)
    except Exception:
        # Cleanup temp file on failure.
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise

    return path


def write_sandbox_file(relative_path: str, content: str, overwrite: bool = False) -> Path:
    """Write a UTF-8 text file to the sandbox atomically.

    Delegates to ``write_sandbox_bytes``. Callers writing a binary document must
    use ``write_sandbox_bytes`` directly (or, better, ``files.render_file_bytes``,
    which dispatches on the extension); this text path is for plain formats only.

    Args:
        relative_path: Path relative to sandbox root
        content: File content to write
        overwrite: Allow overwriting existing file

    Returns:
        Path object of written file

    Raises:
        PathTraversalError, FileExistsError
    """
    return write_sandbox_bytes(relative_path, content.encode("utf-8"), overwrite)


def delete_sandbox_file(relative_path: str) -> Path:
    """Delete a file from the sandbox.

    Args:
        relative_path: Path relative to sandbox root

    Returns:
        Path object of deleted file

    Raises:
        PathTraversalError, FileNotFoundError
    """
    path = resolve_sandbox_path(relative_path)

    if not path.exists():
        raise FileNotFoundError(f"File not found: {relative_path}")

    if not path.is_file():
        raise ValueError(f"Not a file: {relative_path}")

    path.unlink()
    return path


def rename_sandbox_file(relative_path: str, new_name: str) -> tuple[Path, Path]:
    """Rename a file within the sandbox.

    ``new_name`` is a file name; a bare name keeps the file in its folder, while a
    name with a slash moves it. The extension is not validated here (the tool
    layer keeps it fixed) — this is the filesystem primitive.

    Refuses to overwrite an existing file: a rename that clobbers is silent data
    loss, worse than a failed rename.

    Returns ``(old_path, new_path)``.

    Raises PathTraversalError, FileNotFoundError, FileExistsError.
    """
    old_path = resolve_sandbox_path(relative_path)
    if not old_path.exists():
        raise FileNotFoundError(f"File not found: {relative_path}")
    if not old_path.is_file():
        raise ValueError(f"Not a file: {relative_path}")

    new_rel = new_name if "/" in new_name else str(Path(relative_path).parent / new_name)
    new_path = resolve_sandbox_path(new_rel)
    validate_path_safety(new_path)

    if new_path.exists():
        raise FileExistsError(f"File exists: {new_rel}")

    new_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.rename(new_path)
    return old_path, new_path



def _is_skipped_entry(child: Path, *, include_hidden: bool = False) -> bool:
    """The one visibility rule shared by the browser and the file indexer.

    Dotfiles/hidden folders are omitted by default, symlinks are never followed,
    and the legacy root's reserved ``users/`` tree is never exposed.
    """
    if not include_hidden and child.name.startswith("."):
        return True
    if child.is_symlink():
        return True
    if _is_reserved_path(child):
        return True
    return False


def list_directory(
    relative_path: str = "",
    *,
    include_hidden: bool = False,
    include_counts: bool = False,
) -> dict:
    """List one folder inside the active account's sandbox.

    Returns ``{path, parent, folders, files}``. The disk is the source of truth;
    frames are added by the HTTP layer for entries that have one. Dotfiles and
    symlinks are omitted by default, and the legacy root's ``users/`` subtree is
    never returned.
    """
    normalized = normalize_sandbox_relative(relative_path, allow_root=True)
    root = get_sandbox_root()
    target = root if normalized == "" else resolve_sandbox_path(normalized)
    validate_path_safety(target)
    if not target.exists():
        raise FileNotFoundError(f"Folder not found: {normalized or '/'}")
    if not target.is_dir():
        raise NotADirectoryError(f"Not a folder: {normalized}")

    folders: list[dict] = []
    files: list[dict] = []
    for child in target.iterdir():
        if _is_skipped_entry(child, include_hidden=include_hidden):
            continue
        try:
            stat = child.stat()
            rel = child.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if child.is_dir():
            entry = {
                "name": child.name,
                "path": rel,
                "modified": stat.st_mtime,
            }
            if include_counts:
                entry["file_count"] = sum(
                    1
                    for item in child.rglob("*")
                    if item.is_file() and not item.is_symlink()
                )
            folders.append(entry)
        elif child.is_file():
            files.append(
                {
                    "name": child.name,
                    "path": rel,
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                    "file_ext": child.suffix.lstrip(".").lower(),
                }
            )
    folders.sort(key=lambda entry: entry["name"].casefold())
    files.sort(key=lambda entry: entry["name"].casefold())
    parent = None if normalized == "" else (
        normalized.rsplit("/", 1)[0] if "/" in normalized else ""
    )
    return {"path": normalized, "parent": parent, "folders": folders, "files": files}


def walk_sandbox_files(
    relative_path: str = "", *, include_hidden: bool = False
) -> list[dict]:
    """Recursively list files under a sandbox folder with the browser's filters.

    Metadata only (``stat``), never file contents. The returned dicts carry
    ``name``, ``path``, ``size``, ``modified``, ``mtime_ns`` and ``file_ext``,
    sorted by relative path for a deterministic resumable cursor.
    """
    normalized = normalize_sandbox_relative(relative_path, allow_root=True)
    root = get_sandbox_root()
    start = root if normalized == "" else resolve_sandbox_path(normalized)
    validate_path_safety(start)
    if not start.exists():
        raise FileNotFoundError(f"Folder not found: {normalized or '/'}")
    if not start.is_dir():
        raise NotADirectoryError(f"Not a folder: {normalized}")

    files: list[dict] = []
    stack = [start]
    while stack:
        directory = stack.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for child in children:
            if _is_skipped_entry(child, include_hidden=include_hidden):
                continue
            try:
                if child.is_dir():
                    stack.append(child)
                    continue
                if not child.is_file():
                    continue
                stat = child.stat()
                rel = child.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            files.append(
                {
                    "name": child.name,
                    "path": rel,
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                    "mtime_ns": stat.st_mtime_ns,
                    "file_ext": child.suffix.lstrip(".").lower(),
                }
            )
    files.sort(key=lambda entry: entry["path"])
    return files


def make_directory(relative_path: str, *, parents: bool = False) -> str:
    """Create one folder inside the active sandbox and return its relative path."""
    normalized = normalize_sandbox_relative(relative_path, allow_root=False)
    path = resolve_sandbox_path(normalized)
    validate_path_safety(path)
    if path == get_sandbox_root():
        raise ValueError("Cannot create the sandbox root")
    if path.exists():
        raise FileExistsError(f"Path already exists: {normalized}")
    if not parents and not path.parent.is_dir():
        raise FileNotFoundError(f"Parent folder not found: {normalized.rsplit('/', 1)[0]}")
    path.mkdir(parents=parents, exist_ok=False)
    return path.relative_to(get_sandbox_root()).as_posix()


def move_sandbox_path(from_path: str, to_path: str) -> tuple[Path, Path]:
    """Move/rename a file or folder inside the active sandbox.

    Destination's parent must already exist; destination itself must not exist.
    A folder cannot be moved into one of its own descendants, and the sandbox
    root cannot be moved. Returns the resolved ``(old, new)`` paths.
    """
    old_rel = normalize_sandbox_relative(from_path, allow_root=False)
    new_rel = normalize_sandbox_relative(to_path, allow_root=False)
    old_path = resolve_sandbox_path(old_rel)
    new_path = resolve_sandbox_path(new_rel)
    validate_path_safety(old_path)
    validate_path_safety(new_path)
    root = get_sandbox_root()
    if old_path == root or new_path == root:
        raise ValueError("Cannot move the sandbox root")
    if not old_path.exists():
        raise FileNotFoundError(f"Path not found: {old_rel}")
    if new_path.exists():
        raise FileExistsError(f"Path already exists: {new_rel}")
    if not new_path.parent.is_dir():
        raise FileNotFoundError(f"Destination folder not found: {new_rel.rsplit('/', 1)[0]}")
    if old_path.is_dir() and (new_path == old_path or new_path.is_relative_to(old_path)):
        raise ValueError("Cannot move a folder into itself")
    old_path.rename(new_path)
    return old_path, new_path


def delete_sandbox_path(relative_path: str, *, recursive: bool = False) -> dict:
    """Delete a file or folder inside the active sandbox.

    A non-empty folder requires ``recursive=True``. Returns counts of removed
    files/folders so the API can report and confirm what was deleted.
    """
    normalized = normalize_sandbox_relative(relative_path, allow_root=False)
    path = resolve_sandbox_path(normalized)
    validate_path_safety(path)
    if path == get_sandbox_root():
        raise ValueError("Cannot delete the sandbox root")
    if not path.exists():
        raise FileNotFoundError(f"Path not found: {normalized}")
    if path.is_dir():
        has_entries = any(path.iterdir())
        if has_entries and not recursive:
            raise DirectoryNotEmptyError(
                f"Folder is not empty: {normalized}; pass recursive=true to delete it"
            )
        files_removed = sum(1 for p in path.rglob("*") if p.is_file())
        dirs_removed = sum(1 for p in path.rglob("*") if p.is_dir()) + 1
        shutil.rmtree(path)
        return {"files_removed": files_removed, "dirs_removed": dirs_removed}
    path.unlink()
    return {"files_removed": 1, "dirs_removed": 0}

def get_sandbox_root() -> Path:
    """The sandbox root for the current account (for testing/inspection)."""
    return _active_root.get() or SANDBOX_ROOT