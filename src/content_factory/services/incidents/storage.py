"""Writing one incident directory: layout, permissions and atomic metadata."""

from __future__ import annotations

import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.config.settings import Settings
from content_factory.constants import INCIDENTS_DIR
from content_factory.schemas.incidents.store import PROJECT, IncidentMeta

MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024
TRUNCATION_MARKER = "…[truncated]"
META_FILENAME = "meta.json"
TMP_META_FILENAME = ".meta.json.tmp"
SCREENSHOT_PREFIX = "screenshot."

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_WEBP_MAGIC = b"WEBP"


def incidents_root(settings: Settings) -> Path | None:
    """Return the incident root, or ``None`` for an unsafe location.

    A symlink is rejected before any resolution, ``/`` and the process
    working directory are rejected too: retention must never scan, delete or
    write through a link even when the environment is wrong. The returned path
    is absolute but keeps the configured components, so the caller never
    operates on the link target.
    """
    root = (settings.incidents_data_dir or settings.data_dir / INCIDENTS_DIR).expanduser()
    if root.is_symlink():
        return None
    absolute = root.absolute()
    resolved = absolute.resolve()
    if resolved == Path("/") or resolved == Path.cwd().resolve():
        return None
    return absolute


def to_utc(moment: datetime) -> datetime:
    """Return an aware UTC moment; a naive value is treated as UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def new_incident_id(moment: datetime) -> str:
    """Build a sortable id: UTC timestamp with microseconds and 8 hex chars."""
    moment = to_utc(moment)
    return f"{moment:%Y%m%dT%H%M%S%f}Z-{secrets.token_hex(4)}"


def screenshot_extension(payload: bytes | None) -> str | None:
    """Return the file extension detected by magic bytes, if any."""
    if not payload or len(payload) > MAX_SCREENSHOT_BYTES:
        return None
    if payload.startswith(_PNG_MAGIC):
        return "png"
    if payload.startswith(_JPEG_MAGIC):
        return "jpg"
    if payload[:4] == b"RIFF" and payload[8:12] == _WEBP_MAGIC:
        return "webp"
    return None


def truncate_text(value: str | None, limit: int = MAX_TEXT_BYTES) -> str | None:
    """Cut a UTF-8 text to ``limit`` bytes and mark the cut."""
    if value is None:
        return None
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    marker = TRUNCATION_MARKER.encode("utf-8")
    keep = max(0, limit - len(marker))
    return raw[:keep].decode("utf-8", errors="ignore") + TRUNCATION_MARKER


def truncate_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Keep metadata JSON under 64 KiB, preserving a readable preview."""
    if not metadata:
        return {}
    serialized = json.dumps(metadata, ensure_ascii=False, default=str)
    if _encoded_length(serialized) <= MAX_TEXT_BYTES:
        parsed = json.loads(serialized)
        return parsed if isinstance(parsed, dict) else {}
    preview = serialized
    while preview:
        candidate = {"truncated": f"{preview}{TRUNCATION_MARKER}"}
        if _encoded_length(json.dumps(candidate, ensure_ascii=False)) <= MAX_TEXT_BYTES:
            return candidate
        preview = preview[: len(preview) // 2]
    return {"truncated": TRUNCATION_MARKER}


def save_incident(
    root: Path,
    *,
    created_at: datetime,
    error_class: str,
    error_message: str,
    traceback_text: str | None,
    profile_id: str | None,
    url: str | None,
    title: str | None,
    metadata: dict[str, Any] | None,
    probe: dict[str, Any] | None,
    screenshot: bytes | None,
    query_id: str | None = None,
    cycle_id: int | None = None,
) -> str:
    """Create one incident directory and return the generated id.

    The id is retried up to three times on a directory collision. Metadata
    is replaced into place only after a complete temporary file is written,
    so a concurrent reader never sees a half-written ``meta.json``.

    Raises:
        OSError: The directory tree or a file cannot be written.
        RuntimeError: Three generated ids all collided.
    """
    moment = to_utc(created_at)
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    date_dir = root / f"{moment:%Y-%m-%d}"
    incident_id, target = _create_directory(date_dir, moment)
    try:
        screenshot_name = _write_screenshot(target, screenshot)
        meta = IncidentMeta(
            id=incident_id,
            project=PROJECT,
            created_at=moment,
            error_class=error_class,
            error_message=error_message,
            traceback=traceback_text,
            profile_id=profile_id,
            url=url,
            title=title,
            query_id=query_id,
            cycle_id=cycle_id,
            metadata=truncate_metadata(metadata),
            probe=None if probe is None else truncate_metadata(probe),
            screenshot=screenshot_name,
        )
        _write_meta(target, meta)
    except Exception:
        _remove_own_directory(target)
        raise
    return incident_id


def _create_directory(date_dir: Path, moment: datetime) -> tuple[str, Path]:
    """Create one fresh incident directory; retry up to three collisions."""
    for _ in range(3):
        incident_id = new_incident_id(moment)
        date_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = date_dir / incident_id
        try:
            target.mkdir(mode=0o700)
        except FileExistsError:
            logger.bind(incident_id=incident_id).debug("Коллизия id инцидента, повтор")
            continue
        except FileNotFoundError:
            # A concurrent prune may remove the empty date directory between
            # the two mkdir calls; the next attempt recreates it.
            logger.bind(date_dir=str(date_dir)).debug("Дата-каталог исчез, повтор")
            continue
        _chmod(target, 0o700)
        return incident_id, target
    raise RuntimeError("не удалось создать уникальный каталог инцидента")


def _write_screenshot(target: Path, payload: bytes | None) -> str | None:
    """Write a supported screenshot and return its file name."""
    extension = screenshot_extension(payload)
    if extension is None or payload is None:
        return None
    name = f"{SCREENSHOT_PREFIX}{extension}"
    _write_bytes(target / name, payload)
    return name


def _write_meta(target: Path, meta: IncidentMeta) -> None:
    """Atomically replace ``meta.json`` with this incident metadata."""
    payload = json.dumps(meta.model_dump(mode="json"), ensure_ascii=False, indent=2)
    tmp_path = target / TMP_META_FILENAME
    _write_bytes(tmp_path, payload.encode("utf-8"))
    os.replace(tmp_path, target / META_FILENAME)  # noqa: PTH105 - контракт: os.replace


def _write_bytes(path: Path, payload: bytes) -> None:
    """Write a file that only the service user can read or write."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
    finally:
        _chmod(path, 0o600)


def _chmod(path: Path, mode: int) -> None:
    """Apply an exact mode even when the process umask is narrow."""
    try:
        path.chmod(mode)
    except FileNotFoundError:
        return


def _remove_own_directory(target: Path) -> None:
    """Drop a just-created directory after a failed write; best effort."""
    try:
        for child in target.iterdir():
            if child.is_file() and not child.is_symlink():
                child.unlink()
        target.rmdir()
    except OSError:
        return


def _encoded_length(value: str) -> int:
    """Return the UTF-8 byte length of a string."""
    return len(value.encode("utf-8"))


__all__ = [
    "MAX_SCREENSHOT_BYTES",
    "MAX_TEXT_BYTES",
    "META_FILENAME",
    "SCREENSHOT_PREFIX",
    "TMP_META_FILENAME",
    "TRUNCATION_MARKER",
    "incidents_root",
    "new_incident_id",
    "save_incident",
    "screenshot_extension",
    "to_utc",
    "truncate_metadata",
    "truncate_text",
]
