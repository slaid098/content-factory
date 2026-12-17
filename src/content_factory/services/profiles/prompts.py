"""Prompt API bodies of a profile: legacy view and unified role library.

The file primitives and the role-card read model live in
:mod:`content_factory.utils.prompt_library` because the generator uses them
too. This module adds the profile API view: load the validated profile, build
all prompt roles and keep the legacy GET/PUT endpoints compatible for agents.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import yaml

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.api import (
    ProfileCheckPrompt,
    ProfilePrompts,
    PromptCard,
    PromptCardResponse,
    PromptFile,
    PromptLibraryCard,
    PromptLibraryRole,
    PromptModifier,
    PromptTextSettings,
    PromptTopic,
)
from content_factory.schemas.profiles.prompt_library import LibraryCard
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.services.generator import (
    load_profile,
    load_uniq_profile,
    profile_identity,
)
from content_factory.services.profiles.prompt_store import load_prompt_rows, store_text_prompt
from content_factory.services.profiles.prompt_view import decorate_roles, role_order
from content_factory.services.profiles.registry import get_profile
from content_factory.utils.prompt_library import (
    qa_role_parts,
    read_image_cards,
    read_modifiers,
    video_cards_from_looks,
)
from content_factory.utils.prompt_rotation import (
    cursor_path,
    next_card_id,
    read_cursor_state,
    read_text_cursor_state,
    resolve_text_card_id,
    text_cursor_path,
)
from content_factory.utils.prompts import (
    card_prompt,
    read_look_overrides,
    read_template_file,
    template_path,
    validate_prompt_text,
    write_look_overrides,
    write_text_file,
)
from content_factory.utils.run_id import profile_slug

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection
    from content_factory.schemas.profiles.registry import ProfileInfo

_PromptRoleName = Literal["text", "video", "image", "qa"]
_IMAGE_EMPTY_MESSAGE = (
    "Роль image пуста: карточки изображений не заданы; для card/photo image-промпты не требуются."
)


class _PromptLook(Protocol):
    """Card fields prompt rendering reads."""

    @property
    def id(self) -> str:
        """Card id used by an override."""
        ...

    @property
    def values(self) -> Mapping[str, object]:
        """Appearance values of the card."""
        ...

    @property
    def prompt(self) -> str | None:
        """Override text, or ``None`` when the card uses the template."""
        ...


@dataclass(frozen=True, slots=True)
class _PromptLookCard:
    """One appearance card read from ``looks.yaml`` and its override."""

    id: str
    values: Mapping[str, object]
    prompt: str | None = None


@dataclass(frozen=True, slots=True)
class _PromptTarget:
    """Profile fields the read-only prompt view needs without loading text assets."""

    name: str
    dir: Path
    language: str
    method: ProductionMethod
    profile_type: ProfileType
    pipeline: tuple[PipelineBlock, ...]
    looks: tuple[_PromptLook, ...] = ()


class _PromptRecord(Protocol):
    """Stored text prompt fields read by the prompt view."""

    @property
    def card_id(self) -> str:
        """Stable card identifier."""
        ...

    @property
    def title(self) -> str:
        """Card title."""
        ...

    @property
    def description(self) -> str:
        """Card description."""
        ...

    @property
    def body(self) -> str:
        """Prompt body."""
        ...


class _CheckRecord(Protocol):
    """Stored declarative check fields read by the prompt view."""

    @property
    def check_id(self) -> str:
        """Check identifier."""
        ...

    @property
    def kind(self) -> str:
        """Check kind (llm, clef, deterministic, ...)."""
        ...

    @property
    def stage(self) -> str:
        """Pipeline stage of the check."""
        ...

    @property
    def enabled(self) -> bool:
        """Whether the check is enabled."""
        ...

    @property
    def name(self) -> str | None:
        """Human-readable check name."""
        ...

    @property
    def description(self) -> str | None:
        """Check description."""
        ...

    @property
    def model(self) -> str | None:
        """Judge model, if any."""
        ...

    @property
    def reasoning_effort(self) -> str | None:
        """Stored reasoning effort, if any."""
        ...

    @property
    def prompt(self) -> str | None:
        """Judge prompt or rubric text."""
        ...

    @property
    def questions(self) -> Mapping[str, str]:
        """Clef questions by key."""
        ...

    @property
    def rubric(self) -> str | None:
        """Rubric text of an LLM check, if any."""
        ...

    @property
    def criteria(self) -> Sequence[str]:
        """Criterion ids."""
        ...

    @property
    def criteria_prompts(self) -> Mapping[str, str]:
        """Full criterion prompt texts by criterion id."""
        ...

    @property
    def floors(self) -> Mapping[str, int]:
        """Per-criterion minimum scores."""
        ...

    @property
    def pass_score(self) -> int | None:
        """Passing total score."""
        ...

    @property
    def thresholds(self) -> Mapping[str, float]:
        """Threshold values."""
        ...

    @property
    def params(self) -> Mapping[str, object]:
        """Opaque deterministic check parameters."""
        ...

    @property
    def artifact(self) -> str | None:
        """Checked artifact kind."""
        ...

    @property
    def frames(self) -> int | None:
        """Frame sample count."""
        ...

    @property
    def attempts(self) -> int | None:
        """Attempt limit."""
        ...

    @property
    def timeout_seconds(self) -> float | None:
        """Timeout in seconds."""
        ...


class _TopicRecord(Protocol):
    """Stored topic fields read by the prompt view."""

    @property
    def id(self) -> int:
        """Topic identifier."""
        ...

    @property
    def text(self) -> str:
        """Topic text."""
        ...

    @property
    def active(self) -> bool:
        """Whether the topic can be picked."""
        ...

    @property
    def use_count(self) -> int:
        """How many times the topic was used."""
        ...

    @property
    def last_used_at(self) -> str | None:
        """Timestamp of the last use."""
        ...


class _TextSettings(Protocol):
    """Stored writer settings read by the prompt view."""

    @property
    def writer_model(self) -> str | None:
        """Writer model override."""
        ...

    @property
    def writer_reasoning_effort(self) -> str | None:
        """Writer reasoning effort override."""
        ...

    @property
    def topic_window(self) -> int:
        """Recent topics to avoid."""
        ...

    @property
    def title_window(self) -> int:
        """Recent titles to avoid."""
        ...


class _PromptProfile(Protocol):
    """Profile fields prompt rendering and the prompt view read."""

    @property
    def name(self) -> str:
        """Profile name for error messages and output paths."""
        ...

    @property
    def dir(self) -> Path:
        """Profile directory that holds the prompt files."""
        ...

    @property
    def language(self) -> str:
        """Content language used by the per-profile output directory."""
        ...

    @property
    def method(self) -> ProductionMethod:
        """Production method of the profile."""
        ...

    @property
    def profile_type(self) -> ProfileType:
        """Content type of the profile."""
        ...

    @property
    def looks(self) -> tuple[_PromptLook, ...]:
        """Appearance cards in ``looks.yaml`` order."""
        ...

    @property
    def pipeline(self) -> tuple[PipelineBlock, ...]:
        """Declared pipeline blocks of the profile."""
        ...


def read_profile_prompts(
    data_dir: Path,
    profile_id: str,
    *,
    output_dir: Path | None = None,
    uniq_output_dir: Path | None = None,
    connection: Connection | None = None,
) -> ProfilePrompts:
    """Build the prompt view of one profile with all four roles.

    Text cards, QA, checks, topics and text settings come from the database;
    template, appearance cards, modifiers and the video/image roles keep their
    file sources. A cursor from ``generated/<lang>/<slug>/rotation.json`` or
    ``text_rotation.json`` is reflected in the role's next pointer without
    writing anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        output_dir: Root of generated runs for the video rotation cursor.
        uniq_output_dir: Root of uniq runs for a uniq profile cursor.
        connection: Existing database connection; opened and closed when omitted.

    Returns:
        Legacy prompt files/cards, all role cards, checks, topics and settings.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    info = get_profile(data_dir, profile_id)
    profile = _prompt_target(info)
    text_records, check_records, topic_records, settings = load_prompt_rows(
        data_dir,
        info.canonical_id or info.id,
        connection=connection,
    )
    template, video_cards, cards = _legacy_prompt_parts(profile)
    return ProfilePrompts(
        template=template,
        cards=cards,
        photo=_photo_prompt(profile, text_records),
        roles=decorate_roles(
            profile,
            _roles(
                profile,
                video_cards,
                _text_cards(text_records),
                _qa_cards(profile, check_records),
                output_dir,
                uniq_output_dir,
            ),
            check_records,
        ),
        modifiers=_modifiers(profile),
        checks=tuple(_check_prompt(record) for record in check_records),
        role_order=role_order(profile),
        readonly=True,
        topics=tuple(_topic(topic) for topic in topic_records),
        text_settings=_text_settings(settings),
    )


def _legacy_prompt_parts(
    profile: _PromptProfile,
) -> tuple[PromptFile | None, tuple[LibraryCard, ...], tuple[PromptCard, ...]]:
    """Read the file-based template, video cards and appearance cards."""
    template, template_text = _read_template(profile)
    video_cards = video_cards_from_looks(profile.looks, template_text) if profile.looks else ()
    video_by_id = {card.id: card for card in video_cards}
    cards = tuple(
        PromptCard(
            id=look.id,
            values=dict(look.values),
            prompt=(
                video_by_id[look.id].body if look.id in video_by_id else _card_prompt(profile, look)
            ),
            overridden=look.prompt is not None,
        )
        for look in profile.looks
    )
    return template, video_cards, cards


def _modifiers(profile: _PromptProfile) -> tuple[PromptModifier, ...]:
    """Read the file-based modifier prompts of one profile."""
    return tuple(
        PromptModifier(
            id=item.id,
            title=item.title,
            description=item.description,
            body=item.body,
        )
        for item in read_modifiers(profile.dir)
    )


def _text_settings(settings: _TextSettings) -> PromptTextSettings:
    """Project stored writer settings into the API model."""
    return PromptTextSettings(
        writer_model=settings.writer_model,
        writer_reasoning_effort=settings.writer_reasoning_effort,
        topic_window=settings.topic_window,
        title_window=settings.title_window,
    )


def _text_cards(records: Sequence[_PromptRecord]) -> tuple[LibraryCard, ...]:
    """Convert stored text prompt cards into role cards in database order."""
    return tuple(
        LibraryCard(
            id=record.card_id,
            title=record.title or record.card_id,
            description=record.description,
            body=record.body,
        )
        for record in records
    )


def _check_prompt(record: _CheckRecord) -> ProfileCheckPrompt:
    """Project one database check row into the read-only API prompt model."""
    links: list[str] = []
    prompt_link = _check_link(record.check_id, "prompt") if record.prompt else None
    if prompt_link is not None:
        links.append(prompt_link)
    questions_link = _check_link(record.check_id, "questions") if record.questions else None
    if questions_link is not None:
        links.append(questions_link)
    has_criteria = bool(record.criteria or record.criteria_prompts)
    criteria_link = _check_link(record.check_id, "criteria") if has_criteria else None
    if criteria_link is not None:
        links.append(criteria_link)
    rubric_link = _check_link(record.check_id, "rubric") if record.rubric else None
    if rubric_link is not None:
        links.append(rubric_link)
    return ProfileCheckPrompt(
        id=record.check_id,
        kind=record.kind,
        stage=record.stage,
        enabled=record.enabled,
        name=record.name,
        description=record.description,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        prompt=record.prompt,
        questions=dict(record.questions),
        rubric=record.rubric,
        criteria=tuple(record.criteria),
        criteria_link=criteria_link,
        criteria_prompts=dict(record.criteria_prompts),
        floors=dict(record.floors),
        pass_score=record.pass_score,
        thresholds=dict(record.thresholds),
        params=dict(record.params),
        artifact=record.artifact,
        frames=record.frames,
        attempts=record.attempts,
        timeout_seconds=record.timeout_seconds,
        prompt_links=tuple(links),
    )


def _check_link(check_id: str, field: str) -> str:
    """Return the stable contract anchor of one stored check field."""
    return f"profile.yaml#checks.{check_id}.{field}"


def _topic(record: _TopicRecord) -> PromptTopic:
    """Project one database topic row into the API topic model."""
    return PromptTopic(
        id=record.id,
        text=record.text,
        active=record.active,
        use_count=record.use_count,
        last_used_at=record.last_used_at,
    )


def write_prompt_template(data_dir: Path, profile_id: str, text: str) -> PromptFile:
    """Replace the scene template used by one profile.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        text: New template text.

    Returns:
        The written file name and text.

    Raises:
        ProfileError: The profile is missing, malformed or has no template.
        ProfileValidationError: The text is blank or too long.
        ProfileStorageError: The file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    validate_prompt_text(text)
    path = template_path(profile.dir)
    write_text_file(path, text)
    return PromptFile(filename=path.name, text=text)


def write_card_prompt(
    data_dir: Path,
    profile_id: str,
    look_id: str,
    text: str,
) -> PromptCardResponse:
    """Store or clear one card prompt override.

    An empty or whitespace-only text removes the override, so the prompt is
    built from the template again. A non-empty text is stored in
    ``look_overrides.yaml`` and wins over the template.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        look_id: Appearance card id from ``looks.yaml``.
        text: Override text or a blank value to clear it.

    Returns:
        The card id, the rebuilt prompt and whether an override is stored.

    Raises:
        ProfileError: The profile or the card is missing or malformed.
        ProfileValidationError: The text is too long.
        ProfileStorageError: The override file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    _find_look(profile, look_id)
    overrides = read_look_overrides(profile.dir)
    if text.strip():
        validate_prompt_text(text)
        overrides[look_id] = text
    else:
        overrides.pop(look_id, None)
    write_look_overrides(profile.dir, overrides)
    updated = _load_profile(data_dir, profile_id)
    updated_look = _find_look(updated, look_id)
    return PromptCardResponse(
        id=updated_look.id,
        prompt=_card_prompt(updated, updated_look),
        overridden=updated_look.prompt is not None,
    )


def write_text_prompt(
    data_dir: Path,
    profile_id: str,
    text: str,
    *,
    connection: Connection | None = None,
) -> PromptFile:
    """Store the primary text card of a profile in the database.

    The card ``main`` is created with ``position=0`` when missing; an existing
    card keeps its title, description, position and enabled flag. The file
    assets of the profile stay untouched.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        text: New text prompt.
        connection: Existing database connection; opened and closed when omitted.

    Returns:
        The stored card source name and text.

    Raises:
        ProfileError: The profile is missing or malformed.
        ProfileValidationError: The text is blank or too long.
        ProfileStorageError: The database cannot be written.
    """
    info = get_profile(data_dir, profile_id)
    validate_prompt_text(text)
    card_id = store_text_prompt(
        data_dir,
        info.canonical_id or info.id,
        text,
        connection=connection,
    )
    return PromptFile(filename=f"profile_prompts:{card_id}", text=text)


def _roles(
    profile: _PromptProfile,
    video_cards: tuple[LibraryCard, ...],
    text_cards: tuple[LibraryCard, ...],
    qa_cards: tuple[LibraryCard, ...],
    output_dir: Path | None,
    uniq_output_dir: Path | None,
) -> dict[str, PromptLibraryRole]:
    """Build the four prompt roles with count, rotation and next pointer."""
    image_cards = _image_cards(profile.dir)
    root = _cursor_root(profile, output_dir, uniq_output_dir)
    text_next = _text_next(text_cards, profile, root)
    video_last = _video_last(profile, root)
    video_next = next_card_id(tuple(card.id for card in video_cards), video_last)
    return {
        "text": _role(
            "text",
            text_cards,
            text_next,
            _text_empty_message(profile),
        ),
        "video": _role(
            "video",
            video_cards,
            video_next,
            _video_empty_message(profile),
        ),
        "image": _role(
            "image",
            image_cards,
            image_cards[0].id if image_cards else None,
            _IMAGE_EMPTY_MESSAGE,
        ),
        "qa": _role(
            "qa",
            qa_cards,
            qa_cards[0].id if qa_cards else None,
            "Роль qa пуста: проверка Jade не задана.",
        ),
    }


def _role(
    role: _PromptRoleName,
    cards: Sequence[LibraryCard],
    next_id: str | None,
    empty_message: str,
) -> PromptLibraryRole:
    """Build one role view, returning an explicit explanation when empty."""
    if not cards:
        return PromptLibraryRole(
            role=role,
            count=0,
            rotation="none",
            next=None,
            cards=(),
            message=empty_message,
        )
    rotation_name: Literal["round_robin", "fixed"] = "fixed" if role == "qa" else "round_robin"
    return PromptLibraryRole(
        role=role,
        count=len(cards),
        rotation=rotation_name,
        next=next_id if next_id is not None else cards[0].id,
        cards=tuple(
            PromptLibraryCard(
                id=card.id,
                title=card.title,
                description=card.description,
                body=card.body,
            )
            for card in cards
        ),
        message=None,
    )


def _qa_cards(
    profile: _PromptProfile,
    records: Sequence[_CheckRecord],
) -> tuple[LibraryCard, ...]:
    """Return QA cards: explicit library cards or DB Jade, plus custom checks."""
    library, custom_checks = qa_role_parts(profile.dir, records)
    if library:
        cards = list(library)
    else:
        jade = next(
            (
                item
                for item in records
                if item.check_id == "jade" and getattr(item, "enabled", True) is not False
            ),
            None,
        )
        cards = (
            [
                LibraryCard(
                    id="jade",
                    title=jade.name or "Jade",
                    description=jade.description or "Проверка текста Jade",
                    body=jade.prompt or jade.rubric or "",
                )
            ]
            if jade is not None
            else []
        )
    for check in custom_checks:
        cards.append(_check_card(check))
    return tuple(cards)


def _check_card(check: Any) -> LibraryCard:
    """Build one read-only QA prompt card from a declarative check."""
    check_id = str(getattr(check, "id", None) or getattr(check, "check_id", "check"))
    title = str(getattr(check, "name", None) or check_id)
    description = str(getattr(check, "description", None) or "")
    parts: list[str] = []
    for value in (
        getattr(check, "prompt", None),
        getattr(check, "rubric", None),
    ):
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    questions = getattr(check, "questions", None) or {}
    if isinstance(questions, Mapping) and questions:
        parts.append("Вопросы: " + ", ".join(f"{key}: {q}" for key, q in questions.items()))
    criteria = getattr(check, "criteria", None) or ()
    criteria_prompts = getattr(check, "criteria_prompts", None) or {}
    if criteria:
        if isinstance(criteria_prompts, Mapping) and criteria_prompts:
            labels: list[str] = []
            seen: set[str] = set()
            for item in criteria:
                name = str(item)
                seen.add(name)
                criterion_prompt = criteria_prompts.get(name)
                labels.append(f"{name}: {criterion_prompt}" if criterion_prompt else name)
            for name, criterion_prompt in criteria_prompts.items():
                if str(name) not in seen:
                    labels.append(f"{name}: {criterion_prompt}")
            parts.append("Критерии: " + "; ".join(labels))
        else:
            parts.append("Критерии: " + ", ".join(str(item) for item in criteria))
    elif isinstance(criteria_prompts, Mapping) and criteria_prompts:
        parts.append(
            "Критерии: "
            + "; ".join(
                f"{name}: {criterion_prompt}" for name, criterion_prompt in criteria_prompts.items()
            )
        )
    pass_score = getattr(check, "pass_score", None)
    if pass_score is not None:
        parts.append(f"Порог прохождения: {pass_score}")
    floors = getattr(check, "floors", None) or {}
    if floors:
        parts.append("floors: " + ", ".join(f"{key} {value}" for key, value in floors.items()))
    thresholds = getattr(check, "thresholds", None) or {}
    if thresholds:
        parts.append("Порог: " + ", ".join(f"{key} {value}" for key, value in thresholds.items()))
    body = "\n".join(parts) or description
    return LibraryCard(
        id=check_id,
        title=title,
        description=description,
        body=body,
    )


def profile_prompt_counts(
    data_dir: Path,
    profile_id: str,
    *,
    connection: Connection | None = None,
) -> dict[str, int]:
    """Count role cards from the same database data as :func:`read_profile_prompts`."""
    info = get_profile(data_dir, profile_id)
    profile = _prompt_target(info)
    text_records, check_records, _topics, _settings = load_prompt_rows(
        data_dir,
        info.canonical_id or info.id,
        connection=connection,
    )
    template, video_cards, _cards = _legacy_prompt_parts(profile)
    del template
    return {
        "text": len(_text_cards(text_records)),
        "video": len(video_cards),
        "image": len(_image_cards(profile.dir)),
        "qa": len(_qa_cards(profile, check_records)),
    }


def _cursor_root(
    profile: _PromptProfile,
    output_dir: Path | None,
    uniq_output_dir: Path | None,
) -> Path | None:
    """Return the output root that owns the rotation cursor of a profile."""
    if profile.method is ProductionMethod.UNIQUEIZATION and uniq_output_dir is not None:
        return uniq_output_dir
    return output_dir


def _text_next(
    cards: Sequence[LibraryCard],
    profile: _PromptProfile,
    root: Path | None,
) -> str | None:
    """Resolve the next text card pointer, normalizing a stale cursor."""
    if not cards:
        return None
    ids = tuple(card.id for card in cards)
    if root is None:
        return resolve_text_card_id(ids, None)
    path = text_cursor_path(root, profile.language, profile_slug(profile))
    return resolve_text_card_id(ids, read_text_cursor_state(path))


def _video_last(profile: _PromptProfile, root: Path | None) -> str | None:
    """Read the last generated video look from the existing rotation cursor."""
    if root is None:
        return None
    state = read_cursor_state(cursor_path(root, profile.language, profile_slug(profile)))
    return None if state is None else state[0]


def _text_empty_message(profile: _PromptProfile) -> str:
    """Explain why the text role has no cards."""
    if not _has_text_block(profile.pipeline):
        return "Роль text не используется: в pipeline профиля нет блока text."
    return "Роль text пуста: у профиля нет карточек текста."


def _video_empty_message(profile: _PromptProfile) -> str:
    """Explain why the video role has no cards."""
    if profile.profile_type is ProfileType.POSTS:
        return "Роль video пуста: профиль posts не содержит видео-карточек."
    if profile.method is ProductionMethod.UNIQUEIZATION:
        return "Роль video не используется: uniq-профиль не содержит видео-карточек."
    return "Роль video пуста: у профиля нет looks.yaml или шаблона видео."


def _read_template(profile: _PromptProfile) -> tuple[PromptFile | None, str | None]:
    """Read the optional scene template; unused profiles may omit it."""
    try:
        filename, text = read_template_file(profile.dir)
    except ProfileError:
        return None, None
    return PromptFile(filename=filename, text=text), text


def _photo_prompt(
    profile: _PromptProfile,
    records: Sequence[_PromptRecord],
) -> PromptFile | None:
    """Keep the legacy photo/text prompt field compatible with old clients."""
    if not _has_text_block(profile.pipeline) or not records:
        return None
    first = records[0]
    return PromptFile(filename=f"profile_prompts:{first.card_id}", text=first.body)


def _prompt_target(info: ProfileInfo) -> _PromptTarget:
    """Build the read-only prompt view target without reading text or checks."""
    has_video_looks = (
        info.profile_type is ProfileType.SHORTS
        and info.method is not ProductionMethod.UNIQUEIZATION
    )
    return _PromptTarget(
        name=info.id,
        dir=info.dir,
        language=info.language,
        method=info.method,
        profile_type=info.profile_type,
        pipeline=info.pipeline,
        looks=_read_prompt_looks(info.dir) if has_video_looks else (),
    )


def _read_prompt_looks(directory: Path) -> tuple[_PromptLookCard, ...]:
    """Read appearance cards from ``looks.yaml`` without touching text assets."""
    path = directory / "looks.yaml"
    if not path.is_file():
        return ()
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    items = payload.get("looks") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        raise ProfileError(f"looks.yaml не содержит карточек: {path}")
    overrides = read_look_overrides(directory)
    looks: list[_PromptLookCard] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ProfileError(f"карточка в {path} должна быть словарём")
        look_id = str(item.get("id") or "").strip()
        if not look_id:
            raise ProfileError(f"у карточки в {path} нет id")
        if look_id in seen:
            raise ProfileError(f"повтор id карточки {look_id} в {path}")
        seen.add(look_id)
        looks.append(
            _PromptLookCard(
                id=look_id,
                values=dict(item),
                prompt=overrides.pop(look_id, None),
            )
        )
    if overrides:
        unknown = ", ".join(sorted(overrides))
        raise ProfileError(f"override неизвестной карточки в {path}: {unknown}")
    return tuple(looks)


def _image_cards(directory: Path) -> tuple[LibraryCard, ...]:
    """Read file-based image cards and let malformed file assets surface."""
    return read_image_cards(directory)


def _load_profile(data_dir: Path, profile_id: str) -> _PromptProfile:
    """Resolve a canonical or legacy id and load the profile of its method."""
    storage_id = get_profile(data_dir, profile_id).id
    root = data_dir / PROFILES_DIR
    identity = profile_identity(storage_id, root)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        return load_uniq_profile(storage_id, root)
    return load_profile(storage_id, root)


def _card_prompt(profile: _PromptProfile, look: _PromptLook) -> str:
    """Build one card prompt with a fixed seed for a stable API view."""
    _, template = read_template_file(profile.dir)
    return card_prompt(template, look.values, look.prompt, random.Random(0))


def _find_look(profile: _PromptProfile, look_id: str) -> _PromptLook:
    """Return one card of a loaded profile."""
    for look in profile.looks:
        if look.id == look_id:
            return look
    raise ProfileError(f"у профиля {profile.name} нет карточки {look_id!r}")


def _has_text_block(pipeline: Sequence[PipelineBlock]) -> bool:
    """Return whether the pipeline declares the text block."""
    return PipelineBlock.TEXT in pipeline


__all__ = [
    "profile_prompt_counts",
    "read_profile_prompts",
    "write_card_prompt",
    "write_prompt_template",
    "write_text_prompt",
]
