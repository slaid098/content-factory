"""Read-only cursor paths and pointer normalization of profile rotation.

The generator updates the cursors under the per-profile output directory:
``rotation.json`` keeps the last generated appearance card and
``text_rotation.json`` keeps the next text card. This module owns the file
names, path layout, tolerant JSON reads and round-robin pointer rules so the
profile prompt API and the generator read the same state without importing
each other's capsule internals.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from loguru import logger

ROTATION_FILENAME = "rotation.json"
TEXT_ROTATION_FILENAME = "text_rotation.json"


def cursor_path(output_dir: Path, language: str, slug: str) -> Path:
    """Return the rotation cursor path of one ``language + profile`` pair."""
    return output_dir / language / slug / ROTATION_FILENAME


def text_cursor_path(output_dir: Path, language: str, slug: str) -> Path:
    """Return the text rotation cursor path of one ``language + profile`` pair."""
    return output_dir / language / slug / TEXT_ROTATION_FILENAME


def read_cursor(path: Path) -> str | None:
    """Read the id of the last successfully generated appearance card.

    A missing file is the normal first-run state and is not logged. A broken
    file is logged as a warning and treated as absent, so the next batch
    starts from the first card and rewrites the cursor on its first success.

    Args:
        path: Path of ``rotation.json``.

    Returns:
        ``last_look_id`` from the file or ``None`` when it cannot be used.
    """
    payload = _read_payload(path)
    if payload is None:
        return None
    look_id = payload.get("last_look_id")
    if not isinstance(look_id, str):
        _warn(path, f"поле last_look_id должно быть строкой, получено {type(look_id).__name__}")
        return None
    return look_id


def read_cursor_state(path: Path) -> tuple[str, str | None] | None:
    """Read the card id and the run that moved the cursor.

    Args:
        path: Path of ``rotation.json``.

    Returns:
        ``(last_look_id, run_id)``, or ``None`` when the cursor is missing or
        unusable. ``run_id`` is ``None`` for older cursor files without it.
    """
    payload = _read_payload(path)
    if payload is None:
        return None
    look_id = payload.get("last_look_id")
    if not isinstance(look_id, str):
        _warn(path, f"поле last_look_id должно быть строкой, получено {type(look_id).__name__}")
        return None
    run_id = payload.get("run_id")
    return look_id, run_id if isinstance(run_id, str) else None


def read_text_cursor_state(path: Path) -> tuple[str | None, str | None] | None:
    """Read the next and last text card ids of one profile.

    A missing file is a normal first-run state. A broken file or invalid
    fields are logged and treated as absent, so the next card falls back to
    the first card of the current role.

    Args:
        path: Path of ``text_rotation.json``.

    Returns:
        ``(next_card_id, last_card_id)``, or ``None`` when the cursor cannot
        be used.
    """
    payload = _read_payload(path)
    if payload is None:
        return None
    next_id = payload.get("next_card_id")
    last_id = payload.get("last_card_id")
    if next_id is not None and not isinstance(next_id, str):
        _warn(path, f"поле next_card_id должно быть строкой, получено {type(next_id).__name__}")
        return None
    if last_id is not None and not isinstance(last_id, str):
        _warn(path, f"поле last_card_id должно быть строкой, получено {type(last_id).__name__}")
        return None
    if next_id is None and last_id is None:
        return None
    return next_id, last_id


def next_card_id(card_ids: Sequence[str], last_card_id: str | None) -> str | None:
    """Return the card after *last_card_id*, wrapping around the list."""
    if not card_ids:
        return None
    if last_card_id is not None and last_card_id in card_ids:
        index = list(card_ids).index(last_card_id)
        return card_ids[(index + 1) % len(card_ids)]
    return card_ids[0]


def resolve_text_card_id(
    card_ids: Sequence[str],
    state: tuple[str | None, str | None] | None,
) -> str | None:
    """Resolve the next text card, normalizing a stale cursor.

    A valid ``next_card_id`` wins. When cards were added or removed and the
    stored pointer vanished, the card after ``last_card_id`` is used; if both
    ids are gone, rotation restarts from the first card.
    """
    if not card_ids:
        return None
    if state is not None:
        next_id, last_id = state
        if next_id in card_ids:
            return next_id
        if last_id in card_ids:
            return next_card_id(card_ids, last_id)
    return card_ids[0]


def _read_payload(path: Path) -> dict[str, Any] | None:
    """Read the cursor JSON object, logging a missing or broken file once."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as ex:
        _warn(path, f"не удалось прочитать файл: {ex}", ex)
        return None
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as ex:
        _warn(path, f"битый JSON: {ex}", ex)
        return None
    if not isinstance(payload, dict):
        _warn(path, f"ожидался JSON-объект, получено {type(payload).__name__}")
        return None
    return payload


def _warn(path: Path, reason: str, error: Exception | None = None) -> None:
    """Log an unusable cursor with its path and reason."""
    context = logger.bind(path=str(path), reason=reason)
    if error is None:
        context.warning("Курсор карточек не прочитан")
    else:
        context.bind(error=str(error), error_type=type(error).__name__).warning(
            "Курсор карточек не прочитан"
        )


__all__ = [
    "ROTATION_FILENAME",
    "TEXT_ROTATION_FILENAME",
    "cursor_path",
    "next_card_id",
    "read_cursor",
    "read_cursor_state",
    "read_text_cursor_state",
    "resolve_text_card_id",
    "text_cursor_path",
]
