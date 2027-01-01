"""Shared private helpers of the consumer claim cube."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeContext

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SAFE_VARIANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TYPES = frozenset({"video", "photo"})


def _parse_id(value: Any, label: str) -> str:
    """Validate a supplier or variant id."""
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        raise CubePermanentError(f"{label} должен быть безопасным id")
    return value


def _parse_type(value: Any, label: str) -> str:
    """Validate a content type."""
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


def _pool_path(context: CubeContext, relative: str) -> Path:
    """Resolve a stored relative raw path and ensure it stays inside ``data_dir``."""
    root = context.data_dir.resolve()
    target = (context.data_dir / relative).resolve()
    if target != root and root not in target.parents:
        raise CubePermanentError("путь сырья вне data_dir")
    return target


__all__ = [
    "_connection_and_now",
    "_parse_id",
    "_parse_type",
    "_pool_path",
    "_validate_variant_id",
]
