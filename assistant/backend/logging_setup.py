"""Durable log capture, so evidence outlives a container (B-28).

The prod rebuild on 2026-11-01 erased the entire 2026-10-30 → 11-01 soak window:
Docker's json-file logs live in `/var/lib/docker/containers/<id>/`, and
recreating the container creates a new id, so the old lines go with the old
container. si03's three `ReadTimeout` lines now survive only as prose in its
verification file, and the next rebuild would do the same to anything the
current build writes.

Writing to a path inside a *mounted volume* fixes that: the volume outlives the
container, so the evidence does too. Rotation is required, not optional — the
app logs per turn and per LLM call, and an unbounded file would be the same
mistake as Docker's default json-file driver.

Off by default (`LOG_FILE` unset), so a bare `docker run` and the test suite are
unchanged, and stdout stays the primary sink.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

# One line per log record, matching `basicConfig` in `main.lifespan` so a line
# grepped out of the file looks like the same line on stdout.
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

DEFAULT_MAX_BYTES = 10_000_000  # 10 MB, the same ceiling the compose driver uses
DEFAULT_BACKUP_COUNT = 5


def configure_file_logging(
    path: str | None,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> RotatingFileHandler | None:
    """Attach a rotating file handler to the root logger, or do nothing.

    Returns the handler so a caller (and a test) can see what was installed.
    Idempotent for the same path: uvicorn's reload and repeated `lifespan`
    invocations must not stack handlers and write every line twice.

    **Best-effort by design.** A log sink is an observer; it must never be able to
    stop the application. This was learned the hard way: the first version of this
    function was called from `lifespan`, the configured path was a fresh named
    volume owned by root, and `PermissionError` took prod into a restart loop —
    a nice-to-have took the service down. A failure here warns and returns `None`,
    so logging falls back to stdout exactly as if the setting were unset.
    """
    if not path:
        return None

    target = Path(path)

    root = logging.getLogger()
    for existing in root.handlers:
        if (
            isinstance(existing, RotatingFileHandler)
            and Path(existing.baseFilename) == target
        ):
            return existing

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            target,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
    except OSError as exc:
        # OSError covers the permission case and a read-only mount. Warn once, on
        # stdout, and carry on: the turn path must not depend on this sink.
        logging.getLogger(__name__).warning(
            "Durable log file unavailable at %s (%s); continuing with stdout only",
            target,
            exc,
        )
        return None

    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root.addHandler(handler)
    return handler
