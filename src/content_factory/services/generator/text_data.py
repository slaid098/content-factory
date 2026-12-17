"""Database adapter of the generator text step."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.db.profile_text_records import CheckRecord, PromptRecord, TextSettings
    from content_factory.schemas.database.port import Connection
    from content_factory.services.generator.profiles import _Profile

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.generator_texts import load_text
from content_factory.db.profile_text import (
    get_text_settings,
    list_checks,
    list_prompt_versions,
    list_prompts,
    pick_topic,
    recent_titles,
    record_title,
    title_key,
)
from content_factory.db.profiles import get_registry_profile
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.checks import ProfileCheck


@dataclass(frozen=True, slots=True)
class _TextCard:
    """Selected prompt card fields needed by the text step."""

    id: int
    card_id: str
    body: str


@dataclass(frozen=True, slots=True)
class _TextTopic:
    """Pick of the profile topic pool."""

    id: int
    text: str


@dataclass(frozen=True, slots=True)
class _TextOptions:
    """Writer settings and recency windows of one profile."""

    writer_model: str | None
    writer_reasoning_effort: str | None
    topic_window: int
    title_window: int


def open_connection(profile: _Profile) -> Connection:
    """Open the operational database next to the profile directory."""
    directory = getattr(profile, "dir", None)
    if not isinstance(directory, Path):
        raise ProfileError(f"у профиля {profile.name} неизвестен каталог данных")
    data_dir = directory.parents[2] if len(directory.parents) >= 3 else directory.parent
    return connect(data_dir / DB_DIR / DB_FILENAME)


def resolve_profile_id(connection: Connection, profile: _Profile) -> str:
    """Resolve the canonical database profile id used by profile text tables."""
    registry = get_registry_profile(connection, profile.name)
    if registry is None:
        return profile.name
    canonical = registry.canonical_id or registry.profile_id
    if canonical == profile.name:
        return canonical
    if not list_prompts(connection, canonical, role="text", enabled_only=True) and list_prompts(
        connection, profile.name, role="text", enabled_only=True
    ):
        return profile.name
    return canonical


def load_options(connection: Connection, profile_id: str) -> _TextOptions:
    """Read writer model, effort and recency windows from the database."""
    stored: TextSettings = get_text_settings(connection, profile_id)
    return _TextOptions(
        writer_model=stored.writer_model,
        writer_reasoning_effort=stored.writer_reasoning_effort,
        topic_window=stored.topic_window,
        title_window=stored.title_window,
    )


def load_cards(connection: Connection, profile_id: str) -> tuple[_TextCard, ...]:
    """Load enabled text prompt cards in their database order."""
    records: list[PromptRecord] = list_prompts(
        connection,
        profile_id,
        role="text",
        enabled_only=True,
    )
    return tuple(
        _TextCard(id=record.id, card_id=record.card_id, body=record.body) for record in records
    )


def load_checks(connection: Connection, profile_id: str) -> tuple[ProfileCheck, ...]:
    """Load enabled text checks in ``position, check_id`` order."""
    records: list[CheckRecord] = list_checks(
        connection,
        profile_id,
        stage="text",
        enabled_only=True,
    )
    return tuple(_to_profile_check(record) for record in records)


def _to_profile_check(record: CheckRecord) -> ProfileCheck:
    """Convert a stored check row into the engine check descriptor."""
    return ProfileCheck(
        id=record.check_id,
        kind=record.kind,
        enabled=record.enabled,
        stage=record.stage,
        params=dict(record.params),
        artifact=record.artifact,
        thresholds=dict(record.thresholds),
        prompt=record.prompt,
        questions=dict(record.questions),
        rubric=record.rubric,
        criteria=tuple(record.criteria),
        criteria_prompts=dict(record.criteria_prompts),
        floors=dict(record.floors),
        pass_score=record.pass_score,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        frames=record.frames,
        attempts=record.attempts,
        timeout_seconds=record.timeout_seconds,
        name=record.name,
        description=record.description,
    )


def pick_profile_topic(connection: Connection, profile_id: str) -> _TextTopic | None:
    """Pick and mark the next active topic of the profile."""
    picked = pick_topic(connection, profile_id)
    return None if picked is None else _TextTopic(id=picked.id, text=picked.text)


def load_recent_titles(connection: Connection, profile_id: str) -> tuple[str, ...]:
    """Return the recent titles of the profile inside its title window."""
    return tuple(recent_titles(connection, profile_id))


def record_text_title(
    connection: Connection,
    profile_id: str,
    title: str,
    *,
    run_id: str | None,
    file: str | None,
) -> None:
    """Record an accepted text title in the profile title history."""
    record_title(connection, profile_id, title, source="text", run_id=run_id, file=file)


def has_provenance(connection: Connection, run_id: str, profile: str, file: str) -> bool:
    """Return whether the accepted item already has a stored provenance row."""
    return load_text(connection, run_id, profile, file) is not None


def prompt_version(connection: Connection, prompt_id: int) -> int | None:
    """Return the latest stored version number of the selected prompt card."""
    versions = list_prompt_versions(connection, prompt_id)
    return versions[-1].version if versions else None


def safe_title_key(title: str) -> str | None:
    """Normalize a title key, returning ``None`` when it has no letters."""
    try:
        return title_key(title)
    except ValueError:
        return None


def title_key_set(titles: tuple[str, ...]) -> set[str]:
    """Normalize recent titles into the set used by anti-repeat checks."""
    keys: set[str] = set()
    for title in titles:
        key = safe_title_key(title)
        if key is not None:
            keys.add(key)
    return keys
