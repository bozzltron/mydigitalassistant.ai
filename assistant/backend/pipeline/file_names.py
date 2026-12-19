"""Deterministic, path-qualified frame names for sandbox files.

A file frame is named from its sandbox-relative path, not just its basename:
two project folders may legitimately both contain ``notes.md`` or ``README.md``,
and ``frames.name`` is UNIQUE per brain. The name keeps the historical ``file_``
prefix (so the reserved-frame and reserved-slot rules still apply) and
percent-encodes the path, so ``characters/the_champion.md`` becomes
``file_characters%2Fthe_champion.md`` while a root file keeps its old name
``file_report.md``. The encoding is injective: ``%`` itself is encoded, so two
different paths cannot collide.

``file_name`` remains the user-facing basename (``the_champion.md``);
``file_safe_name`` remains the sandbox-relative path. CSV row children embed the
parent's encoded stem so two folders' CSVs cannot collide either.
"""

from urllib.parse import quote


def _normalise(relative_path: str) -> str:
    """POSIX relative path form used by the sandbox store."""
    return str(relative_path).replace("\\", "/").strip("/")


def file_frame_name(relative_path: str) -> str:
    """Frame name for a file at ``relative_path`` (sandbox-relative, POSIX)."""
    return "file_" + quote(_normalise(relative_path), safe="._-~")


def file_row_frame_prefix(relative_path: str) -> str:
    """Prefix for a CSV's row frames, embedding the parent's encoded stem."""
    path = _normalise(relative_path)
    filename = path.rsplit("/", 1)[-1]
    stem_path = path[: -len(filename)] + filename.rsplit(".", 1)[0] if "." in filename else path
    return "file_" + quote(stem_path, safe="._-~") + ".csv_row_"


def file_row_frame_name(relative_path: str, index: int) -> str:
    """Name of CSV row frame ``index`` for a file at ``relative_path``."""
    return f"{file_row_frame_prefix(relative_path)}{index}"
