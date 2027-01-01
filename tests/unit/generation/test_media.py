"""Metadata cleanup: stream copy, atomic replacement and failure safety."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.generator import GeneratorError
from content_factory.services.generation import media


def _fake_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Emulate a successful remux and return the commands ffmpeg received."""
    calls: list[list[str]] = []

    def fake_run(command: list[str], timeout: float) -> None:
        calls.append(command)
        source = Path(command[command.index("-i") + 1])
        Path(command[-1]).write_bytes(source.read_bytes())

    monkeypatch.setattr(media, "_run", fake_run)
    return calls


def _value(command: list[str], flag: str) -> str:
    """Return the argument that follows *flag* in the command."""
    return command[command.index(flag) + 1]


def test_strip_metadata_remuxes_without_reencoding(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"raw")
    calls = _fake_ffmpeg(monkeypatch)

    media.strip_metadata(source)

    command = calls[0]
    assert command[0] == "ffmpeg"
    assert _value(command, "-i") == str(source)
    assert _value(command, "-map") == "0"
    assert _value(command, "-c") == "copy"
    assert _value(command, "-map_metadata") == "-1"
    assert _value(command, "-map_chapters") == "-1"
    assert _value(command, "-fflags") == "+bitexact"
    assert _value(command, "-metadata") == "encoder="
    assert "-dn" in command
    # Stream copy has no re-encode, scale or frame-rate options at all.
    assert not {"-vf", "-filter_complex", "-c:v", "-crf", "-s", "-r"} & set(command)


def test_strip_metadata_replaces_the_file_atomically(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"raw")
    calls = _fake_ffmpeg(monkeypatch)

    media.strip_metadata(source)

    target = Path(calls[0][-1])
    assert target.parent == source.parent
    assert target != source
    assert not target.exists()
    assert source.read_bytes() == b"raw"
    assert list(tmp_path.iterdir()) == [source]


def test_ffmpeg_failure_keeps_the_original_file(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"raw")

    def failing_run(command: list[str], timeout: float) -> None:
        Path(command[-1]).write_bytes(b"partial")
        raise GeneratorError("ffmpeg завершился с кодом 1: boom")

    monkeypatch.setattr(media, "_run", failing_run)

    with pytest.raises(GeneratorError, match="boom"):
        media.strip_metadata(source)

    assert source.read_bytes() == b"raw"
    assert list(tmp_path.iterdir()) == [source]


def test_empty_ffmpeg_output_keeps_the_original_file(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"raw")

    def empty_run(command: list[str], timeout: float) -> None:
        Path(command[-1]).write_bytes(b"")

    monkeypatch.setattr(media, "_run", empty_run)

    with pytest.raises(GeneratorError, match="не создал выходной файл"):
        media.strip_metadata(source)

    assert source.read_bytes() == b"raw"
    assert list(tmp_path.iterdir()) == [source]


def test_replace_failure_keeps_the_original_file(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"raw")
    _fake_ffmpeg(monkeypatch)

    def failing_replace(source_path: Path, target_path: Path) -> None:
        raise OSError("disk error")

    monkeypatch.setattr(media.os, "replace", failing_replace)

    with pytest.raises(OSError, match="disk error"):
        media.strip_metadata(source)

    assert source.read_bytes() == b"raw"
    assert list(tmp_path.iterdir()) == [source]


def test_missing_file_is_rejected_without_running_ffmpeg(tmp_path: Path, monkeypatch) -> None:
    calls = _fake_ffmpeg(monkeypatch)

    with pytest.raises(GeneratorError, match="нет файла"):
        media.strip_metadata(tmp_path / "missing.mp4")

    assert calls == []


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("ffmpeg", 1)])
def test_run_reports_missing_or_hung_ffmpeg(monkeypatch, error: Exception) -> None:
    def failing_run(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(media.subprocess, "run", failing_run)

    with pytest.raises(GeneratorError, match="не запустился"):
        media._run(["ffmpeg"], 1)


def test_run_reports_nonzero_exit_with_the_stderr_tail(monkeypatch) -> None:
    completed = subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr="x" * 500 + " tail")

    monkeypatch.setattr(media.subprocess, "run", lambda *args, **kwargs: completed)

    with pytest.raises(GeneratorError, match="кодом 1: .*tail"):
        media._run(["ffmpeg"], 1)
