"""P3 · T2: downloading a document into the sandbox — every refusal is explicit."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from assistant.backend.pipeline import downloads, filesystem
from assistant.backend.pipeline.url_safety import UnsafeURLError


class FakeResponse:
    def __init__(self, data: bytes, ctype: str = "application/pdf", status: int = 200):
        self._data = data
        self.status_code = status
        self.headers = {"content-type": ctype}

    async def aiter_bytes(self):
        yield self._data


def _wire(monkeypatch, tmp_path, response, *, robots=True, ssrf_error=None):
    monkeypatch.setattr(filesystem, "SANDBOX_ROOT", tmp_path)

    async def fake_assert(url, **kwargs):
        if ssrf_error:
            raise ssrf_error

    async def fake_robots(client, url, agent):
        return robots

    @asynccontextmanager
    async def fake_stream(client, url, **kwargs):
        yield response

    monkeypatch.setattr(downloads, "assert_public_url", fake_assert)
    monkeypatch.setattr(downloads, "_check_robots_txt", fake_robots)
    monkeypatch.setattr(downloads, "safe_stream", fake_stream)


@pytest.mark.asyncio
async def test_downloaded_document_is_written_with_provenance(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"%PDF-1.4 test", "application/pdf"))
    captured = {}

    async def fake_apply(store, **kwargs):
        captured.update(kwargs)
        return {"frame_id": 42}

    monkeypatch.setattr(
        "assistant.backend.pipeline.files.apply_file_to_memory", fake_apply
    )

    result = await downloads.download_to_sandbox(
        "https://example.com/reports/q3.pdf", store=object(), user_id=1
    )

    assert result["path"] == "downloads/q3.pdf"
    assert (tmp_path / "downloads" / "q3.pdf").read_bytes() == b"%PDF-1.4 test"
    assert result["frame_id"] == 42
    from assistant.backend.pipeline.file_names import file_frame_name

    assert result["frame_name"] == file_frame_name("downloads/q3.pdf")
    assert captured["source_type"] == "download"
    assert captured["source_url"] == "https://example.com/reports/q3.pdf"
    assert captured["safe_filename"] == "downloads/q3.pdf"


@pytest.mark.asyncio
async def test_a_disallowed_type_is_refused_and_writes_nothing(tmp_path, monkeypatch):
    _wire(
        monkeypatch,
        tmp_path,
        FakeResponse(b"MZ...", "application/octet-stream"),
    )
    with pytest.raises(downloads.DownloadError):
        await downloads.download_to_sandbox("https://example.com/tool.exe")
    assert not (tmp_path / "downloads").exists()


@pytest.mark.asyncio
async def test_a_document_over_the_cap_is_refused(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"x" * 64, "text/plain"))
    monkeypatch.setattr(downloads, "MAX_DOWNLOAD_BYTES", 16)
    with pytest.raises(downloads.DownloadError):
        await downloads.download_to_sandbox("https://example.com/notes.txt")
    assert not (tmp_path / "downloads").exists()


@pytest.mark.asyncio
async def test_robots_blocks_the_download(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"x", "text/plain"), robots=False)
    with pytest.raises(downloads.DownloadError, match="robots"):
        await downloads.download_to_sandbox("https://example.com/notes.txt")


@pytest.mark.asyncio
async def test_an_ssrf_target_is_refused(tmp_path, monkeypatch):
    _wire(
        monkeypatch,
        tmp_path,
        FakeResponse(b"x", "text/plain"),
        ssrf_error=UnsafeURLError("cannot resolve host 'localhost'"),
    )
    with pytest.raises(downloads.DownloadError):
        await downloads.download_to_sandbox("http://localhost/secret.txt")


@pytest.mark.asyncio
async def test_the_sandbox_quota_is_checked_before_writing(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"x" * 20, "text/plain"))
    monkeypatch.setattr(downloads, "MAX_SANDBOX_BYTES", 10)
    with pytest.raises(downloads.DownloadError, match="quota"):
        await downloads.download_to_sandbox("https://example.com/notes.txt")
    assert not (tmp_path / "downloads").exists()


@pytest.mark.asyncio
async def test_a_duplicate_name_gets_a_suffix(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"one", "application/pdf"))

    async def fake_apply(store, **kwargs):
        return {"frame_id": 1}

    monkeypatch.setattr(
        "assistant.backend.pipeline.files.apply_file_to_memory", fake_apply
    )
    first = await downloads.download_to_sandbox(
        "https://example.com/report.pdf", store=object()
    )
    second = await downloads.download_to_sandbox(
        "https://example.com/report.pdf", store=object()
    )

    assert first["path"] == "downloads/report.pdf"
    assert second["path"] == "downloads/report-1.pdf"
    assert (tmp_path / "downloads" / "report.pdf").read_bytes() == b"one"
    assert (tmp_path / "downloads" / "report-1.pdf").read_bytes() == b"one"


def test_a_downloaded_file_is_visible_as_a_file_frame():
    """A downloaded file must appear where an upload does, or the download is invisible."""
    from assistant.backend.memory.store import FILE_FRAME_SOURCE_TYPES

    assert "download" in FILE_FRAME_SOURCE_TYPES


@pytest.mark.asyncio
async def test_a_failed_memory_update_rolls_back_the_file(tmp_path, monkeypatch):
    """A successful download must mean the file is in memory too — not just on disk."""
    _wire(monkeypatch, tmp_path, FakeResponse(b"data", "application/pdf"))

    async def broken_apply(store, **kwargs):
        raise RuntimeError("store is down")

    monkeypatch.setattr(
        "assistant.backend.pipeline.files.apply_file_to_memory", broken_apply
    )

    with pytest.raises(downloads.DownloadError, match="memory"):
        await downloads.download_to_sandbox(
            "https://example.com/report.pdf", store=object()
        )
    assert not (tmp_path / "downloads" / "report.pdf").exists()


@pytest.mark.asyncio
async def test_no_store_means_no_orphan_file(tmp_path, monkeypatch):
    _wire(monkeypatch, tmp_path, FakeResponse(b"data", "application/pdf"))
    with pytest.raises(downloads.DownloadError, match="memory"):
        await downloads.download_to_sandbox("https://example.com/report.pdf")
    assert not (tmp_path / "downloads").exists()
