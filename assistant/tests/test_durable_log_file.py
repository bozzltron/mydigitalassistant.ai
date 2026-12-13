"""Log evidence must outlive the container that wrote it (B-28).

The 2026-11-01 prod rebuild erased the whole 2026-10-30 → 11-01 soak window.
Docker's json-file logs live under `/var/lib/docker/containers/<id>/`, and
recreating the container creates a new id, so the evidence went with the old
container. The probe's lines survive only as prose in a verification file, and
the next rebuild would do the same to anything the current build writes.

The capture is a rotating file at `LOG_FILE`, pointed at a named volume in
compose. These tests pin the parts a test can: that a configured path is written
and rotated, that the lines are still there after the writer goes away (which is
what "survives a rebuild" reduces to at the process level), and that an unset
path changes nothing.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from assistant.backend.logging_setup import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
    LOG_FORMAT,
    configure_file_logging,
)


@pytest.fixture(autouse=True)
def _remove_added_handlers():
    """Never leak a handler or a level into the rest of the suite's logging."""
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    # Production calls `basicConfig(level=INFO)`, so INFO records must reach the
    # handler there; pytest leaves the root at WARNING, which would filter them
    # before any handler saw them and make this file test the wrong thing.
    root.setLevel(logging.INFO)
    yield
    root.setLevel(level)
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()


def test_unset_path_installs_nothing():
    """The default is off: a bare container and the test suite are unchanged."""
    assert configure_file_logging("") is None
    assert configure_file_logging(None) is None


def test_a_configured_path_receives_the_lines(tmp_path):
    target = tmp_path / "logs" / "assistant.log"
    handler = configure_file_logging(str(target))
    assert handler is not None

    logging.getLogger("assistant.backend.pipeline.orchestrator").warning(
        "Streaming generation failed: ReadTimeout('')"
    )
    handler.flush()

    assert target.exists(), "the directory was not created, or nothing was written"
    written = target.read_text()
    assert "Streaming generation failed" in written
    assert "WARNING" in written
    assert "assistant.backend.pipeline.orchestrator" in written


def test_rotation_is_configured_rather_than_left_unbounded(tmp_path):
    """An unbounded file is the same mistake as json-file's default driver."""
    handler = configure_file_logging(str(tmp_path / "a.log"))
    assert handler is not None
    assert handler.maxBytes == DEFAULT_MAX_BYTES
    assert handler.backupCount == DEFAULT_BACKUP_COUNT
    assert DEFAULT_MAX_BYTES > 0 and DEFAULT_BACKUP_COUNT > 0
    assert handler.formatter is not None
    assert handler.formatter._fmt == LOG_FORMAT


def test_the_file_outlives_the_process_that_wrote_it(tmp_path):
    """What "survives a rebuild" reduces to: the evidence is not in memory.

    A container is recreated, not the volume. Closing the handler and re-reading
    the file is the process-level version of that: the lines are on disk, and a
    new writer appends rather than truncating.
    """
    target = tmp_path / "assistant.log"

    first = configure_file_logging(str(target))
    logging.getLogger("assistant.backend.scheduler.runner").error(
        "Task 'ai_news_briefing' failed"
    )
    first.flush()
    first.close()
    logging.getLogger().removeHandler(first)

    assert "ai_news_briefing" in target.read_text()

    # A second "container": a fresh handler on the same path must append.
    second = configure_file_logging(str(target))
    logging.getLogger("assistant.backend.main").info("Assistant started")
    second.flush()

    contents = target.read_text()
    assert "ai_news_briefing" in contents, "the earlier evidence was truncated away"
    assert "Assistant started" in contents


def test_configuring_the_same_path_twice_does_not_double_every_line(tmp_path):
    """uvicorn reload and a repeated lifespan must not stack handlers."""
    target = str(tmp_path / "assistant.log")
    first = configure_file_logging(target)
    second = configure_file_logging(target)
    assert first is second
    assert sum(
        1
        for handler in logging.getLogger().handlers
        if getattr(handler, "baseFilename", None) == str(Path(target))
    ) == 1


def test_an_unopenable_path_does_not_take_the_app_down(tmp_path, caplog):
    """The outage this file caused, pinned.

    The first version raised `PermissionError` from `lifespan` — a fresh named
    volume owned by root, a non-root app user — and prod went into a restart loop.
    A log sink observes; it must never be able to stop the service. The failure
    warns and leaves logging on stdout, exactly as if the setting were unset.

    The path is made unopenable by putting a *regular file* where a directory would
    have to be, not by chmod: the suite runs as root, and root writes to a
    read-only directory, so a permission-based test would pass or fail depending on
    the uid it happened to run under.
    """
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("this is a file, not a directory\n")

    handler = configure_file_logging(str(blocker / "assistant.log"))

    assert handler is None, "an unopenable sink must degrade, not raise"
    assert "Durable log file unavailable" in caplog.text, (
        "the degradation was silent; a missing sink must be visible once"
    )
