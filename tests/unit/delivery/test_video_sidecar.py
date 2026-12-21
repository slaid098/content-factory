"""Video sidecar metadata in stock accounting, archive and cleanup."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from content_factory.schemas.content.delivery import ContentType, DeliveryAsset
from content_factory.services.delivery.packing import (
    build_archive,
    count_archive_files,
    remove_sources,
)
from content_factory.services.stock import stock_files


def _video_with_sidecar(tmp_path: Path) -> tuple[Path, Path]:
    directory = tmp_path / "content" / "general" / "ru"
    directory.mkdir(parents=True)
    video = directory / "clip.mp4"
    video.write_bytes(b"video")
    sidecar = directory / "clip.json"
    sidecar.write_text(
        json.dumps(
            {
                "type": "video",
                "language": "ru",
                "profile_id": "dating/profile_1",
                "title": "Название",
                "meta": {"run_id": "run-1"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return video, sidecar


def test_video_sidecar_is_metadata_not_a_separate_stock_item(tmp_path: Path) -> None:
    video, _sidecar = _video_with_sidecar(tmp_path)

    only_video = stock_files(tmp_path / "content", content_type=ContentType.VIDEO)
    both_types = stock_files(tmp_path / "content", content_type=None)

    assert [item.path for item in only_video] == [video]
    assert [item.path for item in both_types] == [video]
    assert [item.content_type for item in both_types] == [ContentType.VIDEO]


def test_archive_contains_video_with_json_sidecar_and_counts_one_media(tmp_path: Path) -> None:
    video, _sidecar = _video_with_sidecar(tmp_path)
    archive_path = tmp_path / "archives" / "ru" / "request.zip"
    archive_path.parent.mkdir(parents=True)
    asset = DeliveryAsset(
        path=video,
        relative="content/general/ru/clip.mp4",
        asset_id="11111111-1111-4111-8111-111111111111",
        asset_sha256="a" * 64,
        language="ru",
        content_type=ContentType.VIDEO,
        profile_id=None,
        title="Название",
        hashtags=("#dating",),
        text=None,
        uniqueization=None,
    )

    build_archive(archive_path, [asset])

    with zipfile.ZipFile(archive_path) as archive:
        assert sorted(archive.namelist()) == ["001.json", "001.mp4"]
        sidecar = json.loads(archive.read("001.json"))
    assert sidecar == {
        "asset_id": "11111111-1111-4111-8111-111111111111",
        "title": "Название",
        "hashtags": ["#dating"],
    }
    assert count_archive_files(archive_path) == 1


def test_remove_sources_removes_video_and_its_json_sidecar(tmp_path: Path) -> None:
    video, sidecar = _video_with_sidecar(tmp_path)

    remove_sources([video], ContentType.VIDEO)

    assert not video.exists()
    assert not sidecar.exists()
