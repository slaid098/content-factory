"""Cursor of the last appearance card generated successfully for a profile.

The cursor lives next to the run directories of one ``language + profile``
pair, so a batch can continue with the card that follows the last successful
one across runs. It is a single capsule: when the cursor moves to a database,
only this module changes.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.db.lock import locked

ROTATION_FILENAME = "rotation.json"
TEXT_ROTATION_FILENAME = "text_rotation.json"


@dataclass(frozen=True, slots=True)
class TextCursorState:
    """Persisted pointer of the next text card of one profile."""

    next_card_id: str | None
    last_card_id: str | None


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


def cursor_path(output_dir: Path, language: str, slug: str) -> Path:
    """Return the rotation cursor path of one ``language + profile`` pair."""
    return output_dir / language / slug / ROTATION_FILENAME


def read_profile_cursor(output_dir: Path, language: str, slug: str) -> str | None:
    """Return the cursor of one ``language + profile`` output directory.

    Args:
        output_dir: Root of the run directories.
        language: Language folder of the profile.
        slug: Profile slug folder used in output paths.

    Returns:
        ``last_look_id`` from the rotation cursor, or ``None`` when it is
        missing or unusable.
    """
    return read_cursor(output_dir / language / slug / ROTATION_FILENAME)


def text_cursor_path(output_dir: Path, language: str, slug: str) -> Path:
    """Return the text rotation cursor path of one ``language + profile`` pair."""
    return output_dir / language / slug / TEXT_ROTATION_FILENAME


def read_text_cursor_state(path: Path) -> TextCursorState | None:
    """Read the next and last text card ids of one profile.

    A missing file is a normal first-run state. A broken file or invalid
    fields are logged and treated as absent, so the next card falls back to
    the first card of the current role.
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
    return TextCursorState(next_card_id=next_id, last_card_id=last_id)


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
    state: TextCursorState | None,
) -> str | None:
    """Resolve the next text card, normalizing a stale cursor.

    A valid ``next_card_id`` wins. When cards were added or removed and the
    stored pointer vanished, the card after ``last_card_id`` is used; if both
    ids are gone, rotation restarts from the first card.
    """
    if not card_ids:
        return None
    if state is not None:
        if state.next_card_id in card_ids:
            return state.next_card_id
        if state.last_card_id in card_ids:
            return next_card_id(card_ids, state.last_card_id)
    return card_ids[0]


def advance_text_cursor(
    path: Path,
    *,
    card_ids: Sequence[str],
    card_id: str,
    run_id: str,
    now: datetime | None = None,
) -> TextCursorState:
    """Move the text cursor to the card after *card_id*, atomically.

    The read-modify-write section is serialized with the shared advisory lock
    next to the cursor file, so parallel text ticks of one profile cannot lose
    an update. The JSON file is replaced atomically in the same directory.

    Args:
        path: Path of ``text_rotation.json``.
        card_ids: Current card ids of the text role in their configured order.
        card_id: Card used by the successfully generated text.
        run_id: Identifier of the run that produced the text.
        now: Moment of the update, stored as ISO-8601 UTC.

    Returns:
        The new cursor state with the next card id.
    """
    ids = tuple(card_ids)
    next_id = next_card_id(ids, card_id) if card_id in ids else (ids[0] if ids else None)
    state = TextCursorState(next_card_id=next_id, last_card_id=card_id)
    payload = {
        "next_card_id": next_id,
        "last_card_id": card_id,
        "run_id": run_id,
        "updated_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.with_name(f".{path.name}.lock")
    with locked(lock_file):
        _write_text_cursor(path, payload)
    return state


def _write_text_cursor(path: Path, payload: dict[str, Any]) -> None:
    """Replace the text cursor JSON atomically, keeping a complete file."""
    temporary: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o644)
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def advance_cursor(path: Path, last_look_id: str, run_id: str, now: datetime) -> None:
    """Move the cursor to *last_look_id*, writing the file atomically.

    The temporary file is created in the same directory as the cursor, so the
    final rename stays atomic on one filesystem and a reader never sees a
    half-written JSON. The directory is created when missing.

    Args:
        path: Path of ``rotation.json``.
        last_look_id: Id of the card generated by the finished video.
        run_id: Identifier of the run that produced the video.
        now: Moment of the update, stored as ISO-8601 UTC.
    """
    payload = {
        "last_look_id": last_look_id,
        "run_id": run_id,
        "updated_at": now.astimezone(UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def advance_profile_cursor(
    output_dir: Path,
    *,
    language: str,
    slug: str,
    looks: Sequence[str],
    look_id: str | None,
    run_id: str,
) -> None:
    """Move the cursor after a downloaded source, never backwards within a run.

    A cursor written by the same run is never moved back: when several chunks
    finish out of order, the later card keeps the cursor. A cursor left by an
    earlier run may move to any card, so a batch that wraps around the card
    list still advances.

    Args:
        output_dir: Root of the run directories.
        language: Language folder of the profile.
        slug: Profile slug folder used in output paths.
        looks: Card ids of the profile in their configured order.
        look_id: Card generated by the source, or ``None`` without a card.
        run_id: Identifier of the run that produced the source.
    """
    if look_id is None:
        return
    path = cursor_path(output_dir, language, slug)
    state = read_cursor_state(path)
    if state is not None:
        current_id, current_run = state
        if (
            current_run == run_id
            and current_id in looks
            and look_id in looks
            and looks.index(look_id) <= looks.index(current_id)
        ):
            return
    try:
        advance_cursor(path, look_id, run_id, datetime.now(UTC))
    except OSError as ex:
        logger.bind(
            language=language,
            slug=slug,
            look_id=look_id,
            error=str(ex),
            error_type=type(ex).__name__,
        ).warning("Курсор карточек не обновлён — следующий прогон может повторить карточку")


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
    "TextCursorState",
    "advance_cursor",
    "advance_profile_cursor",
    "advance_text_cursor",
    "cursor_path",
    "next_card_id",
    "read_cursor",
    "read_cursor_state",
    "read_profile_cursor",
    "read_text_cursor_state",
    "resolve_text_card_id",
    "text_cursor_path",
]
