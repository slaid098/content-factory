"""Delivery archive assembly: media entries, their sidecars and cleanup."""

from __future__ import annotations

import json
import zipfile
from collections.abc import Sequence
from pathlib import Path

from loguru import logger

from content_factory.schemas.content.delivery import ContentType, DeliveryAsset
from content_factory.services.stock import photo_sidecar

_TMP_SUFFIX = ".tmp"
_SIDECAR_SUFFIX = ".json"


def count_archive_files(archive_path: Path) -> int:
    """Return the number of media entries in a built delivery archive.

    Args:
        archive_path: Path to a zip archive written by the delivery service.

    Returns:
        Number of media entries, one per delivered video or photo.

    Raises:
        OSError: The archive cannot be read.
        zipfile.BadZipFile: The file is not a valid zip archive.
    """
    with zipfile.ZipFile(archive_path) as archive:
        return sum(1 for name in archive.namelist() if not name.endswith(_SIDECAR_SUFFIX))


def build_archive(archive_path: Path, assets: Sequence[DeliveryAsset]) -> None:
    """Write the archive next to its final name and atomically replace it.

    The media entry keeps its source extension; ``NNN.json`` carries only the
    values YouTube Kit needs: the logical ``content_id`` and the video title
    with hashtags, or the photo text. Service fields of the delivery request
    and the production manifest never reach the archive. Any failure removes
    the staging file before the exception is re-raised, so a failed build never
    leaves ``.tmp`` next to the archive.
    """
    tmp_path = _tmp_path(archive_path)
    replaced = False
    try:
        tmp_path.unlink(missing_ok=True)
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for index, asset in enumerate(assets, start=1):
                prefix = f"{index:03d}"
                archive.write(asset.path, arcname=f"{prefix}{asset.path.suffix}")
                archive.writestr(
                    f"{prefix}{_SIDECAR_SUFFIX}",
                    json.dumps(_entry_sidecar(asset), ensure_ascii=False),
                )
        tmp_path.replace(archive_path)
        replaced = True
    finally:
        if not replaced:
            discard_tmp(archive_path)


def remove_sources(
    sources: Sequence[Path],
    content_type: ContentType = ContentType.VIDEO,
) -> None:
    """Delete delivered media and photo sidecars; a failed unlink is logged."""
    for source in sources:
        _remove(source)
        if content_type is ContentType.PHOTO:
            _remove(photo_sidecar(source))


def _entry_sidecar(asset: DeliveryAsset) -> dict[str, object]:
    """Build the minimal YouTube Kit sidecar of one archive entry."""
    if asset.content_type is ContentType.PHOTO:
        return {"content_id": asset.content_id, "text": asset.text or ""}
    return {
        "content_id": asset.content_id,
        "title": asset.title,
        "hashtags": list(asset.hashtags),
    }


def _tmp_path(archive_path: Path) -> Path:
    """Return the staging path of an archive."""
    return archive_path.with_suffix(_TMP_SUFFIX)


def discard_tmp(archive_path: Path) -> None:
    """Remove the staging file after a failed build, logging a failed unlink."""
    try:
        _tmp_path(archive_path).unlink(missing_ok=True)
    except OSError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось удалить временный архив {}",
            archive_path.name,
        )


def _remove(path: Path) -> None:
    """Delete one delivered file, tolerating its absence."""
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось удалить выданный файл {}",
            path.name,
        )


__all__ = ["build_archive", "count_archive_files", "discard_tmp", "remove_sources"]
