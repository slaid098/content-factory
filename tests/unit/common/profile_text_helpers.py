"""Database fixtures for profile prompts, checks, topics and text settings."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.profile_text import (
    add_topic,
    get_prompt,
    list_prompt_versions,
    upsert_check,
    upsert_prompt,
    upsert_text_settings,
    upsert_topics,
)
from content_factory.db.profile_text_records import (
    CheckRecord,
    PromptRecord,
    PromptVersionRecord,
    TextSettings,
)
from content_factory.services.profiles.registry import get_profile


def profile_db_id(data_dir: Path, profile_id: str = "dating/profile_1") -> str:
    """Return the canonical id used by profile_text tables for a fixture profile."""
    info = get_profile(data_dir, profile_id)
    return info.canonical_id or info.id


def seed_text_prompt(
    data_dir: Path,
    profile_id: str,
    body: str,
    *,
    card_id: str = "main",
    title: str = "Основной текстовый промпт",
    description: str = "",
    position: int = 0,
    enabled: bool = True,
) -> PromptRecord:
    """Store one text prompt card in the profile database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return upsert_prompt(
            connection,
            profile_id,
            "text",
            card_id,
            body,
            title=title,
            description=description,
            position=position,
            enabled=enabled,
        )
    finally:
        connection.close()


def seed_text_prompts(
    data_dir: Path,
    profile_id: str,
    cards: Sequence[dict[str, Any]],
) -> tuple[PromptRecord, ...]:
    """Store several text prompt cards in the given order."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return tuple(
            upsert_prompt(
                connection,
                profile_id,
                "text",
                str(card["id"]),
                str(card["body"]),
                title=str(card.get("title", card["id"])),
                description=str(card.get("description", "")),
                position=int(card.get("position", index)),
                enabled=bool(card.get("enabled", True)),
            )
            for index, card in enumerate(cards)
        )
    finally:
        connection.close()


def read_text_prompt(
    data_dir: Path,
    profile_id: str,
    *,
    card_id: str = "main",
) -> PromptRecord | None:
    """Return one stored text prompt card or ``None``."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return get_prompt(connection, profile_id, "text", card_id)
    finally:
        connection.close()


def prompt_versions(
    data_dir: Path,
    profile_id: str,
    *,
    card_id: str = "main",
) -> tuple[PromptVersionRecord, ...]:
    """Return stored versions of one text prompt card."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        prompt = get_prompt(connection, profile_id, "text", card_id)
        if prompt is None:
            return ()
        return tuple(list_prompt_versions(connection, prompt.id))
    finally:
        connection.close()


def seed_check(
    data_dir: Path,
    profile_id: str,
    *,
    check_id: str = "jade",
    kind: str = "llm",
    stage: str = "text",
    enabled: bool = True,
    position: int | None = None,
    name: str | None = "Jade",
    description: str | None = "Проверка карточки текста",
    model: str | None = "judge-model",
    reasoning_effort: str | None = "high",
    prompt: str | None = "Ты — Jade. Оценивай текст.",
    questions: dict[str, str] | None = None,
    rubric: str | None = None,
    criteria: Sequence[str] = (),
    criteria_prompts: dict[str, str] | None = None,
    floors: dict[str, int] | None = None,
    pass_score: int | None = 80,
    thresholds: dict[str, float] | None = None,
    params: dict[str, Any] | None = None,
    artifact: str | None = None,
    frames: int | None = None,
    attempts: int | None = None,
    timeout_seconds: float | None = None,
) -> CheckRecord:
    """Store one declarative check row."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        payload: dict[str, Any] = {
            "id": check_id,
            "kind": kind,
            "stage": stage,
            "enabled": enabled,
            "name": name,
            "description": description,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "prompt": prompt,
            "questions": dict(questions or {}),
            "rubric": rubric,
            "criteria": list(criteria),
            "criteria_prompts": dict(criteria_prompts or {}),
            "floors": dict(floors or {}),
            "pass_score": pass_score,
            "thresholds": dict(thresholds or {}),
            "params": dict(params or {}),
            "artifact": artifact,
            "frames": frames,
            "attempts": attempts,
            "timeout_seconds": timeout_seconds,
        }
        return upsert_check(connection, profile_id, payload, position=position)
    finally:
        connection.close()


def set_raw_reasoning_effort(
    data_dir: Path,
    profile_id: str,
    check_id: str,
    value: str | None,
) -> None:
    """Write a raw reasoning_effort value bypassing model validation."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.begin()
        connection.execute(
            "UPDATE profile_checks SET reasoning_effort = ? WHERE profile_id = ? AND check_id = ?",
            (value, profile_id, check_id),
        )
        connection.commit()
    finally:
        connection.close()


def seed_topics(
    data_dir: Path,
    profile_id: str,
    texts: Iterable[str],
) -> None:
    """Store active topics for one profile."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_topics(connection, profile_id, texts)
    finally:
        connection.close()


def seed_topic(
    data_dir: Path,
    profile_id: str,
    text: str,
    *,
    active: bool = True,
    use_count: int = 0,
    last_used_at: str | None = None,
) -> None:
    """Store one topic with its active state and usage counters."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        add_topic(connection, profile_id, text, active=active)
        connection.begin()
        connection.execute(
            "UPDATE profile_topics SET active = ?, use_count = ?, last_used_at = ? "
            "WHERE profile_id = ? AND text = ?",
            (int(active), use_count, last_used_at, profile_id, text),
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def set_prompt_enabled(
    data_dir: Path,
    profile_id: str,
    card_id: str,
    *,
    enabled: bool = False,
) -> None:
    """Toggle a stored prompt card without changing its body or title."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.begin()
        connection.execute(
            "UPDATE profile_prompts SET enabled = ? "
            "WHERE profile_id = ? AND role = 'text' AND card_id = ?",
            (int(enabled), profile_id, card_id),
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def seed_text_settings(
    data_dir: Path,
    profile_id: str,
    *,
    writer_model: str | None = None,
    writer_reasoning_effort: str | None = None,
    topic_window: int = 50,
    title_window: int = 50,
) -> TextSettings:
    """Store writer settings and recency windows for one profile."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return upsert_text_settings(
            connection,
            profile_id,
            writer_model=writer_model,
            writer_reasoning_effort=writer_reasoning_effort,
            topic_window=topic_window,
            title_window=title_window,
        )
    finally:
        connection.close()
