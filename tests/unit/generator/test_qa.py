"""MP4 and JPEG checks of a finished item."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from content_factory.exceptions.generator import QaError
from content_factory.services.generator import qa
from content_factory.services.generator.media import _MediaInfo


def _info(
    path: Path,
    *,
    duration: float = 5.0,
    size: int = 20_000,
    has_video: bool = True,
    has_audio: bool = True,
) -> _MediaInfo:
    return _MediaInfo(
        path=path,
        duration=duration,
        width=512,
        height=896,
        has_video=has_video,
        has_audio=has_audio,
        size=size,
    )


def test_valid_video_returns_its_facts(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "video.mp4"
    info = _info(path)
    monkeypatch.setattr(qa, "probe", lambda path: info)

    assert qa.check_video(path, 5.0) is info


def test_unreadable_video_is_an_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(qa, "probe", lambda path: None)

    with pytest.raises(QaError, match="не удалось прочитать"):
        qa.check_video(tmp_path / "video.mp4", 5.0)


def test_too_small_and_silent_files_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"

    with pytest.raises(QaError, match="слишком мал"):
        qa._check_media(_info(path, size=10), 5.0)

    with pytest.raises(QaError, match="нет видеопотока"):
        qa._check_media(_info(path, has_video=False), 5.0)


def test_duration_tolerance_uses_the_larger_of_ratio_and_minimum(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"

    qa._check_media(_info(path, duration=5.6), 5.0)
    qa._check_media(_info(path, duration=0.5), 1.0)

    with pytest.raises(QaError, match="вне допуска"):
        qa._check_media(_info(path, duration=6.0), 5.0)


def test_expected_audio_requires_a_track(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"

    qa._check_media(_info(path, has_audio=False), 5.0, expect_audio=False)
    qa._check_media(_info(path), 5.0, expect_audio=True)

    with pytest.raises(QaError, match="нет аудиодорожки"):
        qa._check_media(_info(path, has_audio=False), 5.0, expect_audio=True)


def test_check_video_passes_the_audio_expectation(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "video.mp4"
    info = _info(path, has_audio=False)
    monkeypatch.setattr(qa, "probe", lambda path: info)

    qa.check_video(path, 5.0)

    with pytest.raises(QaError, match="нет аудиодорожки"):
        qa.check_video(path, 5.0, expect_audio=True)


def test_video_size_is_checked_when_expected(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"

    qa._check_media(_info(path), 5.0, width=512, height=896)

    with pytest.raises(QaError, match="ширина"):
        qa._check_media(_info(path), 5.0, width=1080)
    with pytest.raises(QaError, match="высота"):
        qa._check_media(_info(path), 5.0, height=1920)


def test_check_image_accepts_a_matching_jpeg(tmp_path: Path) -> None:
    path = tmp_path / "post.jpg"
    Image.new("RGB", (544, 960), "white").save(path, format="JPEG", quality=90)

    assert qa.check_image(path, 544, 960) is None


def test_check_image_rejects_another_size_and_broken_files(tmp_path: Path) -> None:
    small = tmp_path / "small.jpg"
    Image.new("RGB", (10, 10), "white").save(small, format="JPEG")

    assert "размер" in str(qa.check_image(small, 544, 960))

    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not a jpeg")
    assert qa.check_image(broken, 544, 960) is not None

    empty = tmp_path / "empty.jpg"
    empty.write_bytes(b"")
    assert "пуст" in str(qa.check_image(empty, 544, 960))


def test_check_image_rejects_a_png_named_jpg(tmp_path: Path) -> None:
    path = tmp_path / "post.jpg"
    Image.new("RGB", (544, 960), "white").save(path, format="PNG")

    reason = qa.check_image(path, 544, 960)

    assert reason is not None
    assert "JPEG" in reason


def test_check_image_reports_a_decompression_bomb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bomb.jpg"
    path.write_bytes(b"jpeg")

    def bomb(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise Image.DecompressionBombError("too many pixels")

    monkeypatch.setattr(qa.Image, "open", bomb)

    reason = qa.check_image(path, 544, 960)

    assert reason is not None
    assert "большое" in reason
