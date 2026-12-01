from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tests.unit.supplier.supplier_helpers import make_config, make_metadata, make_video

from content_factory.config.settings import ClassifierSettings
from content_factory.db.connection import connect
from content_factory.exceptions.supplier import LlmError
from content_factory.exceptions.titles import TitleError
from content_factory.schemas.supplier.progress import Budget
from content_factory.schemas.supplier.results import (
    DownloadResult,
    FilterDecision,
    FilterResult,
    LanguageResult,
    StopReason,
)
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_REJECTED,
    DownloadedVideo,
    Video,
)
from content_factory.services.stock import stock_files
from content_factory.services.supplier import classifier, pipeline
from content_factory.services.supplier.pipeline import run_language
from content_factory.services.supplier.quarantine import quarantine_path
from content_factory.services.supplier.repository import Repository

_NEUTRAL = {
    "language_ok": True,
    "adult": True,
    "children": False,
    "off_topic": False,
    "reason": "",
}


def _payload(**flags: object) -> dict[str, object]:
    return {**_NEUTRAL, **flags}


def _settings(
    *,
    enabled: bool = True,
    vision_model: str = "vision-model",
) -> ClassifierSettings:
    return ClassifierSettings(
        enabled=enabled,
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        vision_model=vision_model,
    )


@dataclass
class _Call:
    messages: list[dict[str, Any]]
    model: str | None
    images: tuple[bytes, ...]


class _Chat:
    def __init__(
        self,
        *,
        text: dict[str, object] | None = None,
        frame: dict[str, object] | None = None,
        text_queue: list[dict[str, object]] | None = None,
        text_error: bool = False,
        frame_error: bool = False,
    ) -> None:
        self.text = text or _payload()
        self.frame = frame or _payload()
        self.text_queue = list(text_queue or [])
        self.text_error = text_error
        self.frame_error = frame_error
        self.calls: list[_Call] = []

    def __call__(
        self,
        settings: ClassifierSettings,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        images: tuple[bytes, ...] = (),
    ) -> object:
        del settings, temperature
        self.calls.append(_Call(messages, model, tuple(images)))
        if images:
            if self.frame_error:
                raise LlmError("кадры недоступны")
            return dict(self.frame)
        if self.text_error:
            raise LlmError("описание недоступно")
        if self.text_queue:
            return dict(self.text_queue.pop(0))
        return dict(self.text)


def _repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "app_data" / "db" / "db.sqlite3")


def _approved(
    repo: Repository,
    *,
    video_id: str = "1",
    author: str = "author",
    description: str = "описание",
) -> Video:
    video = make_video(video_id, author)
    assert repo.add_found(video)
    repo.save_decision(
        video,
        make_metadata(video, description=description, duration=10),
        FilterDecision(True),
    )
    return video


def _downloader(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    limits: list[int] = []

    def factory(cfg: object, repo: Repository) -> object:
        class Stage:
            def download(self, limit: int) -> DownloadResult:
                limits.append(limit)
                videos = repo.list_videos(
                    STATUS_APPROVED,
                    language=cfg.language,
                    limit=limit,
                )
                items: list[DownloadedVideo] = []
                for video in videos:
                    directory = Path(cfg.content_dir)
                    directory.mkdir(parents=True, exist_ok=True)
                    path = directory / f"{video.video_id}.mp4"
                    path.write_bytes(b"video")
                    item = DownloadedVideo(
                        video=video,
                        path=str(path),
                        sha256=video.video_id,
                        size=5,
                    )
                    repo.save_download(item)
                    items.append(item)
                return DownloadResult(downloaded=tuple(items))

        return Stage()

    monkeypatch.setattr(pipeline, "Downloader", factory)
    return limits


def _frames(
    monkeypatch: pytest.MonkeyPatch,
    frames: tuple[bytes, ...] | None = None,
    error: Exception | None = None,
) -> list[tuple[Path, int | None]]:
    calls: list[tuple[Path, int | None]] = []

    def extract(path: Path, duration: int | None) -> tuple[bytes, ...]:
        calls.append((path, duration))
        if error is not None:
            raise error
        return frames if frames is not None else (b"one", b"two", b"three")

    monkeypatch.setattr(pipeline, "extract_frames", extract)
    return calls


def _run(
    tmp_path: Path,
    repo: Repository,
    settings: ClassifierSettings,
    *,
    target: int = 1,
    budget: Budget | None = None,
) -> LanguageResult:
    return run_language(
        make_config(tmp_path),
        repo=repo,
        mcp=object(),
        queries=[],
        target=target,
        budget=budget or Budget(queries=10, filters=10),
        deadline=time.monotonic() + 60,
        classifier_settings=settings,
    )


def _row(repo: Repository, video_id: str) -> tuple[str, str | None]:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            "SELECT status, reject_reason FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["status"]), row["reject_reason"]


def _downloads(repo: Repository) -> int:
    connection = connect(repo.db_path)
    try:
        row = connection.execute("SELECT COUNT(*) AS count FROM downloads").fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["count"])


def _file(tmp_path: Path, video_id: str = "1") -> Path:
    return tmp_path / "app_data" / "content" / "ru" / f"{video_id}.mp4"


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ({"language_ok": False}, "classifier_language"),
        ({"children": True}, "classifier_children"),
        ({"adult": False}, "classifier_adult"),
        ({"off_topic": True}, "classifier_off_topic"),
    ],
)
def test_description_rejection_reasons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, object],
    reason: str,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    limits = _downloader(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat(text=_payload(**flags)))

    result = _run(tmp_path, repo, _settings(vision_model=""))

    assert result.classifier_rejected == 1
    assert result.downloaded == 0
    assert limits == []
    assert _row(repo, "1") == (STATUS_REJECTED, reason)


def test_empty_description_skips_the_text_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, description="  ")
    _downloader(monkeypatch)
    chat = _Chat()
    monkeypatch.setattr(classifier, "chat_json", chat)
    _frames(monkeypatch, error=AssertionError("кадры не нужны"))

    result = _run(tmp_path, repo, _settings(vision_model=""))

    assert chat.calls == []
    assert result.downloaded == 1
    assert _row(repo, "1")[0] == STATUS_DOWNLOADED
    assert any("Проверка кадров отключена" in record["message"] for record in log_records)


def test_description_error_keeps_the_video_approved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat(text_error=True))

    result = _run(tmp_path, repo, _settings(vision_model=""))

    assert result.classifier_rejected == 0
    assert result.downloaded == 1
    assert _row(repo, "1")[0] == STATUS_DOWNLOADED


def test_description_check_runs_when_the_filter_budget_is_spent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    assert repo.add_found(make_video("found", "found-author"))
    _approved(repo)
    limits = _downloader(monkeypatch)
    filter_calls: list[int] = []

    class _Filter:
        def filter(self, limit: int) -> FilterResult:
            filter_calls.append(limit)
            return FilterResult()

    def factory(cfg: object, repo: Repository) -> _Filter:
        return _Filter()

    monkeypatch.setattr(pipeline, "Filter", factory)
    monkeypatch.setattr(classifier, "chat_json", _Chat(text=_payload(off_topic=True)))
    budget = Budget(queries=10, filters=1)

    result = _run(tmp_path, repo, _settings(vision_model=""), budget=budget)

    assert filter_calls == [1]
    assert budget.filters == 0
    assert limits == []
    assert result.classifier_rejected == 1
    assert _row(repo, "1") == (STATUS_REJECTED, "classifier_off_topic")


def test_frame_error_removes_the_file_and_the_download_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    _frames(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat(frame_error=True))

    result = _run(tmp_path, repo, _settings())

    assert result.frame_rejected == 1
    assert result.downloaded == 0
    assert result.stop_reason is StopReason.NO_PROGRESS
    assert not _file(tmp_path).exists()
    assert _downloads(repo) == 0
    assert _row(repo, "1") == (STATUS_REJECTED, "frame_check_unavailable")


def test_zero_frames_remove_the_file_and_the_download_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    _frames(monkeypatch, frames=())
    monkeypatch.setattr(classifier, "chat_json", _Chat())

    result = _run(tmp_path, repo, _settings())

    assert result.frame_rejected == 1
    assert not _file(tmp_path).exists()
    assert _downloads(repo) == 0
    assert _row(repo, "1") == (STATUS_REJECTED, "frame_check_unavailable")


def test_title_error_is_treated_as_missing_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    _frames(monkeypatch, error=TitleError("ffmpeg"))
    monkeypatch.setattr(classifier, "chat_json", _Chat())

    result = _run(tmp_path, repo, _settings())

    assert result.frame_rejected == 1
    assert not _file(tmp_path).exists()
    assert _row(repo, "1") == (STATUS_REJECTED, "frame_check_unavailable")


def test_unlink_error_moves_the_file_to_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    _frames(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat(frame=_payload(children=True)))

    def fail_unlink(self: Path, missing_ok: bool = False) -> None:
        raise OSError("файл занят")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    result = _run(tmp_path, repo, _settings())

    content = tmp_path / "app_data" / "content"
    quarantined = tmp_path / "app_data" / "quarantine" / "supplier" / "ru" / "1.mp4"
    assert result.frame_rejected == 1
    assert not _file(tmp_path).exists()
    assert quarantined.exists()
    assert list(content.rglob("*.mp4")) == []
    assert stock_files(content) == []
    assert _downloads(repo) == 0
    assert _row(repo, "1") == (STATUS_REJECTED, "frame_children")
    assert any("карантин" in record["message"] for record in log_records)
    assert not any("Видео 1 удалено" in record["message"] for record in log_records)


def test_quarantine_moves_the_file_to_the_shared_path(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    source = tmp_path / "app_data" / "content" / "ru" / "1.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")

    destination = pipeline._quarantine(cfg, source)

    assert destination == quarantine_path(cfg.db_path, cfg.language, source.name)
    assert destination is not None
    assert destination.read_bytes() == b"video"
    assert not source.exists()


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ({"language_ok": False}, "frame_language"),
        ({"children": True}, "frame_children"),
        ({"adult": False}, "frame_off_topic"),
        ({"off_topic": True}, "frame_off_topic"),
    ],
)
def test_frame_rejection_reasons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, object],
    reason: str,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    _frames(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat(frame=_payload(**flags)))

    result = _run(tmp_path, repo, _settings())

    assert result.frame_rejected == 1
    assert not _file(tmp_path).exists()
    assert _downloads(repo) == 0
    assert _row(repo, "1") == (STATUS_REJECTED, reason)


def test_successful_frame_check_keeps_the_file_and_the_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    frames = _frames(monkeypatch)
    monkeypatch.setattr(classifier, "chat_json", _Chat())

    result = _run(tmp_path, repo, _settings())

    assert result.frame_rejected == 0
    assert result.downloaded == 1
    assert result.stop_reason is StopReason.TARGET_REACHED
    assert _file(tmp_path).exists()
    assert _downloads(repo) == 1
    assert _row(repo, "1")[0] == STATUS_DOWNLOADED
    assert frames == [(_file(tmp_path), 10)]


def test_disabled_classifier_calls_no_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    chat = _Chat()
    monkeypatch.setattr(classifier, "chat_json", chat)
    _frames(monkeypatch, error=AssertionError("кадры не нужны"))

    result = _run(tmp_path, repo, _settings(enabled=False))

    assert chat.calls == []
    assert result.downloaded == 1
    assert result.classifier_rejected == 0
    assert result.frame_rejected == 0
    assert any("Классификатор видео отключён" in record["message"] for record in log_records)


def test_empty_vision_model_checks_only_the_description(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _downloader(monkeypatch)
    chat = _Chat()
    monkeypatch.setattr(classifier, "chat_json", chat)
    _frames(monkeypatch, error=AssertionError("кадры не нужны"))

    result = _run(tmp_path, repo, _settings(vision_model=""))

    assert len(chat.calls) == 1
    assert chat.calls[0].images == ()
    assert result.downloaded == 1
    assert _row(repo, "1")[0] == STATUS_DOWNLOADED


def test_counters_reach_the_language_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, video_id="1", author="first", description="первое")
    _approved(repo, video_id="2", author="second", description="второе")
    _downloader(monkeypatch)
    _frames(monkeypatch)
    chat = _Chat(
        text_queue=[_payload(off_topic=True), _payload()],
        frame=_payload(children=True),
    )
    monkeypatch.setattr(classifier, "chat_json", chat)

    result = _run(tmp_path, repo, _settings())

    assert result.classifier_rejected == 1
    assert result.frame_rejected == 1
    assert result.downloaded == 0
    assert _row(repo, "1") == (STATUS_REJECTED, "classifier_off_topic")
    assert _row(repo, "2") == (STATUS_REJECTED, "frame_children")
    assert _downloads(repo) == 0
