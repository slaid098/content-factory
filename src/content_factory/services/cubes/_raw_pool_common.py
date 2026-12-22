"""Shared private helpers for the raw pool stash and claim cubes."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.services.cubes._local import InputPathError, resolve_input_path

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SAFE_VARIANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TYPES = frozenset({"video", "photo"})


def _parse_id(value: Any, label: str) -> str:
    """Validate a supplier or supplier-variant identifier template."""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise CubePermanentError(f"{label} должен соответствовать [a-z0-9][a-z0-9_-]*")
    return value


def _parse_type(value: Any, label: str) -> str:
    """Validate a content type value."""
    if not isinstance(value, str) or value not in _TYPES:
        raise CubePermanentError(f"{label} должен быть video или photo")
    return value


def _connection_and_now(context: CubeContext) -> tuple[Any, datetime]:
    """Return the DB connection and timestamp carried by the durable state port."""
    state = context.state
    connection = getattr(state, "connection", None)
    if connection is None:
        connection = getattr(state, "_connection", None)
    if connection is None:
        raise CubePermanentError("кубик требует durable state с соединением с БД")
    now = getattr(state, "now", None)
    if now is None:
        now = getattr(state, "_now", None)
    if not isinstance(now, datetime):
        now = datetime.now(UTC)
    return connection, now


def _validate_variant_id(context: CubeContext) -> str:
    """Require a safe variant id in the cube context."""
    variant_id = context.variant_id
    if not isinstance(variant_id, str) or not _SAFE_VARIANT_RE.match(variant_id):
        raise CubePermanentError("кубик требует context.variant_id безопасного вида")
    return variant_id


def _source_media_file(item: CubeItem, context: CubeContext) -> Path:
    """Validate that ``inputs.media`` points to a non-empty regular file."""
    raw = item.inputs.get("media")
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError("inputs.media обязателен")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    if candidate.is_symlink():
        raise CubePermanentError("inputs.media не должен быть symlink")
    try:
        path = resolve_input_path(raw, context)
    except InputPathError as ex:
        raise CubePermanentError(str(ex)) from ex
    if path.is_symlink() or not path.is_file():
        raise CubePermanentError("inputs.media должен быть регулярным файлом")
    try:
        if path.stat().st_size <= 0:
            raise CubePermanentError("inputs.media не должен быть пустым")
    except OSError as ex:
        raise CubePermanentError(f"inputs.media недоступен: {ex}") from ex
    return path


def _extension(source: Path) -> str:
    """Return a safe file extension of the source, or ``.bin``."""
    suffix = source.suffix
    if suffix and len(suffix) <= 16 and re.fullmatch(r"\.[A-Za-z0-9]+", suffix):
        return suffix
    return ".bin"


def _pool_path(context: CubeContext, relative: str) -> Path:
    """Resolve a stored relative raw path and ensure it stays inside ``data_dir``."""
    root = context.data_dir.resolve()
    target = (context.data_dir / relative).resolve()
    if target != root and root not in target.parents:
        raise CubePermanentError("путь сырья вне data_dir")
    return target


def _atomic_copy(source: Path, destination: Path) -> None:
    """Copy *source* to *destination* atomically via a temp file in its directory."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=str(destination.parent),
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as origin:
            shutil.copyfileobj(origin, target)
            target.flush()
            os.fsync(target.fileno())
        temp_path.replace(destination)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise


__all__ = [
    "_atomic_copy",
    "_connection_and_now",
    "_extension",
    "_parse_id",
    "_parse_type",
    "_pool_path",
    "_source_media_file",
    "_validate_variant_id",
]
