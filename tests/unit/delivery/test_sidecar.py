"""Minimal delivery sidecars: Shorts, Posts and a null title."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from content_factory.schemas.content.delivery import ContentType, DeliveryAsset
from content_factory.services.delivery.packing import build_archive

_CONTENT_ID = "11111111-1111-4111-8111-111111111111"
_SERVICE_FIELDS = {
    "type",
    "language",
    "profile_id",
    "theme",
    "uniqueization",
    "prompt",
    "card",
    "recipe",
    "seed",
}


def _asset(
    tmp_path: Path,
    *,
    content_type: ContentType,
    title: str | None = None,
    hashtags: tuple[str, ...] = (),
    text: str | None = None,
    uniqueization: dict[str, object] | None = None,
) -> DeliveryAsset:
    """Build one delivered asset over a real media file."""
    source = tmp_path / ("001.mp4" if content_type is ContentType.VIDEO else "001.jpg")
    source.write_bytes(b"media")
    return DeliveryAsset(
        path=source,
        relative=f"content/dating/ru/{source.name}",
        content_id=_CONTENT_ID,
        asset_sha256="a" * 64,
        language="ru",
        content_type=content_type,
        profile_id="dating/profile_1",
        title=title,
        hashtags=hashtags,
        text=text,
        uniqueization=uniqueization,
    )


def _write_sidecar(tmp_path: Path, asset: DeliveryAsset) -> dict[str, Any]:
    """Pack one asset and return its parsed ``001.json``."""
    archive_path = tmp_path / "ru" / "request.zip"
    archive_path.parent.mkdir(parents=True)
    build_archive(archive_path, [asset])
    with zipfile.ZipFile(archive_path) as archive:
        return dict(json.loads(archive.read("001.json")))


def test_shorts_sidecar_has_only_content_id_title_and_hashtags(tmp_path: Path) -> None:
    asset = _asset(
        tmp_path,
        content_type=ContentType.VIDEO,
        title="Вечернее название",
        hashtags=("#dating", "#вечер"),
    )

    sidecar = _write_sidecar(tmp_path, asset)

    assert sidecar == {
        "content_id": _CONTENT_ID,
        "title": "Вечернее название",
        "hashtags": ["#dating", "#вечер"],
    }


def test_shorts_sidecar_allows_a_null_title_and_empty_hashtags(tmp_path: Path) -> None:
    asset = _asset(tmp_path, content_type=ContentType.VIDEO)

    sidecar = _write_sidecar(tmp_path, asset)

    assert sidecar == {
        "content_id": _CONTENT_ID,
        "title": None,
        "hashtags": [],
    }


def test_posts_sidecar_has_content_id_and_text_without_title(tmp_path: Path) -> None:
    asset = _asset(
        tmp_path,
        content_type=ContentType.PHOTO,
        title="Не должно попасть в Posts",
        hashtags=("#dating",),
        text="Текст поста",
    )

    sidecar = _write_sidecar(tmp_path, asset)

    assert sidecar == {"content_id": _CONTENT_ID, "text": "Текст поста"}
    assert "title" not in sidecar


@pytest.mark.parametrize("content_type", [ContentType.VIDEO, ContentType.PHOTO])
def test_sidecar_never_carries_service_or_production_fields(
    tmp_path: Path,
    content_type: ContentType,
) -> None:
    asset = _asset(
        tmp_path,
        content_type=content_type,
        title="Название",
        hashtags=("#dating",),
        text="Текст поста",
        uniqueization={"copy_id": "a" * 64, "seed": 17},
    )

    sidecar = _write_sidecar(tmp_path, asset)

    assert set(sidecar) & _SERVICE_FIELDS == set()
