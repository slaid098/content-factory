"""Download tick: deficit, downloads, frame rejection and Clef retry."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path

import pytest
from pydantic import SecretStr
from tests.unit.supplier.supplier_helpers import (
    make_metadata,
    make_runtime,
    make_supplier_settings,
    make_video,
    seed_general_languages,
)

from content_factory.config.settings import ClassifierSettings
from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.config.runtime import LanguageConfig, RuntimeConfig
from content_factory.schemas.supplier.ports import DownloadSink
from content_factory.schemas.supplier.results import (
    BatchReport,
    DownloadResult,
    FilterDecision,
    Verdict,
)
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_REJECTED,
    DownloadedVideo,
    Video,
)
from content_factory.services.supplier import classifier, descriptions, frames
from content_factory.services.supplier.download_batch import download_batch
from content_factory.services.supplier.repository import Repository

download_module = import_module("content_factory.services.supplier.download_batch")

_NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _catalog(tmp_path: Path) -> None:
    """General production needs at least one language in the catalog."""
    seed_general_languages(tmp_path / "app_data")


def _repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "app_data" / "db" / "db.sqlite3")


def _classifier(*, enabled: bool = False) -> ClassifierSettings:
    return ClassifierSettings(
        enabled=enabled,
        OPENAI_API_KEY=SecretStr("key") if enabled else None,
        OPENAI_BASE_URL="https://llm.test/v1",
        clef_model="clef",
    )


def _approved(
    repo: Repository,
    video_id: str = "1",
    author: str = "alice",
    *,
    description: str = "",
) -> Video:
    video = make_video(video_id, author)
    assert repo.add_found(video)
    repo.save_decision(
        video,
        make_metadata(video, description=description),
        FilterDecision(True),
    )
    return video


def _downloads(repo: Repository) -> int:
    connection = connect(repo.db_path)
    try:
        row = connection.execute("SELECT COUNT(*) AS count FROM downloads").fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["count"])


def _row(repo: Repository, video_id: str = "1") -> tuple[str, str | None, str | None]:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            "SELECT status, reject_reason, lease_owner FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["status"]), row["reject_reason"], row["lease_owner"]


def _fake_downloader(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outcome: str = "downloaded",
) -> list[str]:
    """Replace the downloader with a fake that writes files and rows."""
    calls: list[str] = []

    def fake(
        cfg: SupplierConfig,
        videos: Sequence[Video],
        sink: DownloadSink,
        limit: int | None = None,
    ) -> DownloadResult:
        del limit
        if outcome == "rejected":
            for video in videos:
                sink.save_rejection(video, "not_video")
            return DownloadResult(rejected=len(videos))
        if outcome == "broken":
            for video in videos:
                sink.save_rejection(video, "broken_link")
            return DownloadResult(rejected=len(videos), broken=len(videos))
        if outcome == "failed":
            return DownloadResult(failed=len(videos))
        items: list[DownloadedVideo] = []
        for video in videos:
            calls.append(video.video_id)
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
            sink.save_download(item)
            items.append(item)
        return DownloadResult(downloaded=tuple(items))

    monkeypatch.setattr(download_module, "download_videos", fake)
    return calls


def _frames(monkeypatch: pytest.MonkeyPatch, values: tuple[bytes, ...]) -> None:
    monkeypatch.setattr(frames, "extract_frames", lambda path, duration: values)


def _clef(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scores: dict[str, float] | None = None,
    error: bool = False,
) -> list[bytes]:
    calls: list[bytes] = []
    values = {"children": 0.0, "teenagers": 0.0, "nudity": 0.0}
    values.update(scores or {})

    class _Client:
        def __init__(self, settings: ClassifierSettings) -> None:
            del settings

        def scores(self, png: bytes) -> dict[str, float]:
            calls.append(png)
            if error:
                raise LlmError("Клев недоступен")
            return dict(values)

    monkeypatch.setattr(classifier, "ClefClient", _Client)
    return calls


def _run(
    tmp_path: Path,
    *,
    runtime: RuntimeConfig | None = None,
    classifier_settings: ClassifierSettings | None = None,
) -> BatchReport:
    return download_batch(
        data_dir=tmp_path / "app_data",
        runtime=runtime or make_runtime(),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
        owner="download-tick",
        classifier_settings=classifier_settings or _classifier(),
    )


def test_download_batch_downloads_an_approved_row(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    calls = _fake_downloader(monkeypatch)

    report = _run(tmp_path)

    assert report.taken == 1
    assert report.produced == 1
    assert calls == ["1"]
    assert _row(repo) == (STATUS_DOWNLOADED, None, None)
    assert _downloads(repo) == 1


def test_description_gate_rejects_a_preapproved_row_before_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, description="teenager")
    calls = _fake_downloader(monkeypatch)
    monkeypatch.setattr(
        descriptions,
        "classify_description",
        lambda *args, **kwargs: Verdict(
            language_ok=True,
            children=False,
            teenagers=True,
            nudity=False,
        ),
    )

    report = _run(tmp_path, classifier_settings=_classifier(enabled=True))

    assert report.taken == 1
    assert report.produced == 0
    assert report.skipped == 1
    assert calls == []
    assert _row(repo)[:2] == (STATUS_REJECTED, "classifier_teenagers")
    assert _downloads(repo) == 0


def test_description_model_error_does_not_download_unchecked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, description="street market")
    calls = _fake_downloader(monkeypatch)

    def fail(*args: object, **kwargs: object) -> Verdict:
        raise LlmError("модель недоступна")

    monkeypatch.setattr(descriptions, "classify_description", fail)

    report = _run(tmp_path, classifier_settings=_classifier(enabled=True))

    assert report.taken == 1
    assert report.produced == 0
    assert report.skipped == 1
    assert calls == []
    assert _row(repo) == (STATUS_APPROVED, None, None)
    assert _downloads(repo) == 0


def test_stale_description_rejection_does_not_change_a_downloaded_row(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo, description="street market")
    repo.claim(
        STATUS_APPROVED,
        limit=1,
        owner="download-tick",
        now=_NOW,
        ttl=60,
    )
    repo.save_download(
        DownloadedVideo(
            video=video,
            path=str(tmp_path / "app_data" / "content" / "general" / "ru" / "1.mp4"),
            sha256="sha-1",
            size=5,
        ),
        owner="download-tick",
        expected_status=STATUS_APPROVED,
    )

    with pytest.raises(SupplierError):
        repo.save_rejection(
            video,
            "classifier_nudity",
            owner="filter-tick",
            expected_status=STATUS_APPROVED,
        )

    assert _row(repo)[:2] == (STATUS_DOWNLOADED, None)
    assert _downloads(repo) == 1


def test_download_batch_takes_at_most_download_max_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, "1", "alice")
    _approved(repo, "2", "bob")
    runtime = make_runtime()
    runtime = replace(runtime, download=replace(runtime.download, max=1))
    calls = _fake_downloader(monkeypatch)

    report = _run(tmp_path, runtime=runtime)

    assert report.taken == 1
    assert report.produced == 1
    assert len(calls) == 1
    statuses = {_row(repo, "1")[0], _row(repo, "2")[0]}
    assert statuses == {STATUS_APPROVED, STATUS_DOWNLOADED}


def test_transient_download_failure_returns_the_row_to_the_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _fake_downloader(monkeypatch, outcome="failed")

    report = _run(tmp_path)

    assert report.produced == 0
    assert report.skipped == 1
    assert _row(repo) == (STATUS_APPROVED, None, None)
    assert _downloads(repo) == 0

    claimed = repo.claim(
        STATUS_APPROVED,
        limit=1,
        owner="next-tick",
        now=datetime.now(UTC),
        ttl=60,
    )

    assert [item.video_id for item in claimed] == ["1"]


def test_language_without_deficit_keeps_the_row_in_the_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    stock = tmp_path / "app_data" / "content" / "general" / "ru" / "existing.mp4"
    stock.parent.mkdir(parents=True)
    stock.write_bytes(b"video")
    runtime = make_runtime(languages={"ru": LanguageConfig(enabled=True, stock_target=1)})
    seed_general_languages(tmp_path / "app_data", {"ru": 1})
    calls = _fake_downloader(monkeypatch)

    report = _run(tmp_path, runtime=runtime)

    assert report.taken == 0
    assert report.produced == 0
    assert report.skipped == 0
    assert calls == []
    assert _row(repo) == (STATUS_APPROVED, None, None)
    assert _downloads(repo) == 0


def test_broken_link_is_rejected_and_counted_for_the_download_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, "1", "alice")
    _approved(repo, "2", "bob")
    _approved(repo, "3", "carol")
    _fake_downloader(monkeypatch, outcome="broken")

    report = _run(tmp_path)

    assert report.taken == 3
    assert report.produced == 0
    assert report.broken == 3
    assert _row(repo, "1")[:2] == (STATUS_REJECTED, "broken_link")
    assert _row(repo, "2")[:2] == (STATUS_REJECTED, "broken_link")
    assert _row(repo, "3")[:2] == (STATUS_REJECTED, "broken_link")


def test_not_video_is_rejected_with_its_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _fake_downloader(monkeypatch, outcome="rejected")

    report = _run(tmp_path)

    assert report.produced == 0
    assert report.skipped == 1
    assert _row(repo)[:2] == (STATUS_REJECTED, "not_video")
    assert _downloads(repo) == 0


def test_reached_target_is_not_downloaded_on_the_next_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo, "1", "alice")
    _approved(repo, "2", "bob")
    runtime = make_runtime(
        languages={"ru": LanguageConfig(enabled=True, stock_target=1)},
    )
    seed_general_languages(tmp_path / "app_data", {"ru": 1})
    _fake_downloader(monkeypatch)

    first = _run(tmp_path, runtime=runtime)
    second = _run(tmp_path, runtime=runtime)

    assert first.produced == 1
    assert second.taken == 0
    assert second.produced == 0
    assert second.skipped == 0
    assert _row(repo, "1")[0] == STATUS_DOWNLOADED
    assert _row(repo, "2")[0] == STATUS_APPROVED


def test_frame_rejection_quarantines_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _fake_downloader(monkeypatch)
    _frames(monkeypatch, (b"one", b"two", b"three"))
    _clef(monkeypatch, scores={"children": 0.9})

    report = _run(tmp_path, classifier_settings=_classifier(enabled=True))

    quarantined = tmp_path / "app_data" / "quarantine" / "supplier" / "ru" / "1.mp4"
    content = tmp_path / "app_data" / "content"
    assert report.produced == 0
    assert _row(repo)[:2] == (STATUS_REJECTED, "frame_children")
    assert _downloads(repo) == 0
    assert quarantined.exists()
    assert list(content.rglob("*.mp4")) == []


def test_missing_frames_are_rejected_with_a_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _fake_downloader(monkeypatch)
    _frames(monkeypatch, ())

    report = _run(tmp_path, classifier_settings=_classifier(enabled=True))

    quarantined = tmp_path / "app_data" / "quarantine" / "supplier" / "ru" / "1.mp4"
    assert report.produced == 0
    assert _row(repo)[:2] == (STATUS_REJECTED, "frame_check_unavailable")
    assert _downloads(repo) == 0
    assert quarantined.exists()
    assert list((tmp_path / "app_data" / "content").rglob("*.mp4")) == []


def test_unavailable_clef_returns_the_video_to_the_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _approved(repo)
    _fake_downloader(monkeypatch)
    _frames(monkeypatch, (b"one", b"two", b"three"))
    _clef(monkeypatch, error=True)

    report = _run(tmp_path, classifier_settings=_classifier(enabled=True))

    assert report.produced == 0
    assert report.skipped == 1
    assert _row(repo) == (STATUS_APPROVED, None, None)
    assert _downloads(repo) == 0

    claimed = repo.claim(
        STATUS_APPROVED,
        limit=1,
        owner="next-tick",
        now=datetime.now(UTC),
        ttl=60,
    )

    assert [item.video_id for item in claimed] == ["1"]
