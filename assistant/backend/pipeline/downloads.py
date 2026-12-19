"""Download a document from a URL into the sandbox (P3 · T2).

The first feature that writes network bytes to disk, so every refusal is
explicit and nothing is written unless the whole download passed:

  - only http/https, with the shared SSRF check re-run on every redirect hop
    (`url_safety.safe_stream`);
  - robots.txt honoured for our product token;
  - an allowlist of readable documents, by URL extension or, when there is none,
    by content type;
  - a per-file cap and a sandbox-wide quota, checked before the write;
  - a temp file and an atomic rename, so a failed download leaves no partial
    file;
  - provenance: the frame records the source URL.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from assistant.backend.pipeline.tools import (
    FETCH_TIMEOUT_SECONDS,
    ROBOTS_USER_AGENT,
    _check_robots_txt,
)
from assistant.backend.pipeline.url_safety import UnsafeURLError, assert_public_url, safe_stream
from assistant.backend.retry import retry_transient

logger = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_SANDBOX_BYTES = 512 * 1024 * 1024

DOWNLOAD_EXTS = frozenset({"pdf", "docx", "xlsx", "pptx", "txt", "csv", "md", "html", "json"})

CONTENT_TYPE_EXT = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/plain": "txt",
    "text/csv": "csv",
    "text/markdown": "md",
    "text/html": "html",
    "application/json": "json",
}


class DownloadError(Exception):
    """A refusal or failure with a message meant for the model/user."""


def _ext_from_url(url: str) -> str:
    suffix = Path(unquote(urlparse(url).path)).suffix.lower().lstrip(".")
    return suffix if suffix in DOWNLOAD_EXTS else ""


def _sandbox_bytes() -> int:
    from assistant.backend.pipeline.filesystem import get_sandbox_root

    root = get_sandbox_root()
    total = 0
    if root.exists():
        for path in root.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


async def _fetch_document(url: str) -> tuple[bytes, str]:
    """Fetch `url` as bytes and return (data, extension), or raise DownloadError."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise DownloadError(f"only http/https URLs can be downloaded, got {parsed.scheme!r}")
    try:
        await assert_public_url(url)
    except UnsafeURLError as exc:
        raise DownloadError(str(exc)) from exc

    ext = _ext_from_url(url)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(FETCH_TIMEOUT_SECONDS, read=30.0),
        follow_redirects=False,
        headers={"User-Agent": ROBOTS_USER_AGENT},
    ) as client:
        if not await _check_robots_txt(client, url, ROBOTS_USER_AGENT):
            raise DownloadError(
                f"{url} is blocked by robots.txt — the site disallows automated "
                "access to this path."
            )
        async with safe_stream(client, url) as response:
            if response.status_code >= 400:
                raise DownloadError(f"HTTP {response.status_code} from {url}")
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if ext not in DOWNLOAD_EXTS:
                ext = CONTENT_TYPE_EXT.get(content_type, "")
            if ext not in DOWNLOAD_EXTS:
                allowed = ", ".join(sorted(DOWNLOAD_EXTS))
                raise DownloadError(
                    f"{content_type or 'unknown content type'} is not a downloadable "
                    f"document. Allowed: {allowed}."
                )

            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_DOWNLOAD_BYTES:
                    raise DownloadError(
                        f"the document is larger than the {MAX_DOWNLOAD_BYTES} byte cap"
                    )
            if not data:
                raise DownloadError("the server returned an empty document")
            return bytes(data), ext


def _target_path(url: str, path: str | None, ext: str) -> str:
    from assistant.backend.pipeline.filesystem import get_sandbox_root, resolve_sandbox_path

    if path:
        resolved = resolve_sandbox_path(path)  # traversal check before any write
        suffix = resolved.suffix.lower().lstrip(".")
        if suffix and suffix not in DOWNLOAD_EXTS:
            raise DownloadError(f".{suffix} is not an allowed document type")
        relative = str(resolved.relative_to(get_sandbox_root()))
        return relative if suffix else f"{relative}.{ext}"

    name = Path(unquote(urlparse(url).path)).name or "download"
    if "." in name:
        name = name.rsplit(".", 1)[0]
    return f"downloads/{name}.{ext}"


def _free_name(relative: str) -> str:
    from assistant.backend.pipeline.filesystem import get_sandbox_root

    root = get_sandbox_root()
    candidate = Path(relative)
    target = root / candidate
    if not target.exists():
        return relative
    stem, suffix = candidate.stem, candidate.suffix
    for i in range(1, 100):
        alternate = candidate.with_name(f"{stem}-{i}{suffix}")
        if not (root / alternate).exists():
            return str(alternate)
    raise DownloadError("could not find a free name in downloads/")


async def download_to_sandbox(
    url: str,
    path: str | None = None,
    store=None,
    user_id: int | None = None,
) -> dict:
    """Download `url` into the sandbox. Returns {path, size, frame_id, source_url}."""
    # A GET is idempotent; a transient network blip is retried before any write.
    data, ext = await retry_transient(
        lambda: _fetch_document(url), label=f"download_file {url}"
    )

    if _sandbox_bytes() + len(data) > MAX_SANDBOX_BYTES:
        raise DownloadError(
            f"the sandbox is at its {MAX_SANDBOX_BYTES} byte quota; delete files first"
        )

    if store is None:
        # A file on disk that memory does not know about is the failure this tool
        # exists to avoid: the user cannot find it, and a later turn cannot recall
        # it. Refuse instead of writing an orphan.
        raise DownloadError("memory is not available, so the file was not saved")

    relative = _free_name(_target_path(url, path, ext))
    from assistant.backend.pipeline.filesystem import get_sandbox_root, write_sandbox_bytes

    written = write_sandbox_bytes(relative, data, overwrite=False)
    sandbox_relative = str(written.relative_to(get_sandbox_root()))
    from assistant.backend.pipeline.file_names import file_frame_name

    frame_name = file_frame_name(sandbox_relative)

    try:
        from assistant.backend.pipeline.files import apply_file_to_memory

        summary = await apply_file_to_memory(
            store,
            frame_name=frame_name,
            safe_filename=sandbox_relative,
            ext=ext,
            content_bytes=data,
            user_id=user_id,
            source_type="download",
            source_reliability=0.6,
            display_name=written.name,
            source_url=url,
        )
    except Exception as exc:
        # Roll back: a successful tool result must mean "downloaded AND in memory".
        written.unlink(missing_ok=True)
        raise DownloadError(
            f"the file was not saved because memory could not be updated: {exc}"
        ) from exc

    logger.info("download_file: %s -> %s (%d bytes)", url, written, len(data))
    return {
        "path": sandbox_relative,
        "size": len(data),
        "frame_id": summary.get("frame_id"),
        "frame_name": frame_name,
        "source_url": url,
    }
