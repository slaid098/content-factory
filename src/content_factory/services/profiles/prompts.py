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
from content_factory.services.profiles.registry import get_profile
from content_factory.utils.prompt_library import (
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
    def criteria(self) -> Sequence[str]:
        """Criterion ids."""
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
        roles=_decorate_roles(
            profile,
            _roles(
                profile,
                video_cards,
                _text_cards(text_records),
                _qa_cards(check_records),
                output_dir,
                uniq_output_dir,
            ),
            check_records,
        ),
        modifiers=_modifiers(profile),
        checks=tuple(_check_prompt(record) for record in check_records),
        role_order=_role_order(profile),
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
    criteria_link = _check_link(record.check_id, "criteria") if record.criteria else None
    if criteria_link is not None:
        links.append(criteria_link)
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
        questions={},
        rubric=None,
        criteria=tuple(record.criteria),
        criteria_link=criteria_link,
        criteria_prompts={},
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


def _qa_cards(records: Sequence[_CheckRecord]) -> tuple[LibraryCard, ...]:
    """Return the stored Jade check as the single QA card, if it is enabled."""
    record = next(
        (
            item
            for item in records
            if item.check_id == "jade" and getattr(item, "enabled", True) is not False
        ),
        None,
    )
    if record is None:
        return ()
    return (
        LibraryCard(
            id="jade",
            title=record.name or "Jade",
            description=record.description or "Проверка текста Jade",
            body=record.prompt or "",
        ),
    )


_ROLE_TITLES = {"text": "Текст", "video": "Видео", "image": "Изображение", "qa": "QA"}


def _role_order(profile: _PromptProfile) -> tuple[str, ...]:
    """Return the visible prompt roles in the order of the profile type."""
    if profile.profile_type is ProfileType.POSTS:
        return ("text", "image", "qa")
    return ("text", "video", "qa")


def _role_card_number(role: PromptLibraryRole, card_id: str | None) -> str:
    """Return a two-digit next-card pointer for rotation notes."""
    if card_id is None:
        return ""
    for index, card in enumerate(role.cards, start=1):
        if card.id == card_id:
            return f"{index:02d}"
    return card_id[-2:] if card_id[-2:].isdigit() else card_id


_CHECK_STAGE_BLOCKS = {
    "generation": PipelineBlock.GENERATION,
    "source": PipelineBlock.GENERATION,
    "text": PipelineBlock.TEXT,
    "assembly": PipelineBlock.ASSEMBLY,
    "final": PipelineBlock.ASSEMBLY,
    "delivery": PipelineBlock.ASSEMBLY,
    "uniq": PipelineBlock.UNIQ,
    "qc": PipelineBlock.QC,
}


def _active_checks(
    checks: Sequence[_CheckRecord],
    pipeline: Sequence[PipelineBlock],
) -> tuple[_CheckRecord, ...]:
    """Return enabled stored checks that belong to a declared pipeline stage."""
    blocks = set(pipeline)
    active: list[_CheckRecord] = []
    for check in checks:
        if getattr(check, "enabled", True) is False:
            continue
        block = _CHECK_STAGE_BLOCKS.get(str(check.stage))
        if block is not None and block not in blocks:
            continue
        active.append(check)
    return tuple(active)


def _recipe_qa_names(profile: _PromptProfile) -> tuple[str, ...]:
    """Return QA names declared by the raw production recipe layers."""
    path = profile.dir / "profile.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return ()
    if not isinstance(raw, Mapping):
        return ()
    production = raw.get("production")
    if not isinstance(production, list):
        return ()
    names: list[str] = []
    for layer in production:
        if not isinstance(layer, Mapping):
            continue
        qa = layer.get("qa")
        if not isinstance(qa, list):
            continue
        for name in qa:
            if isinstance(name, str) and name.strip():
                names.append(name.strip().lower())
    return tuple(names)


def _join_qa_labels(labels: Sequence[str]) -> str:
    """Join QA labels with Russian conjunction punctuation."""
    if len(labels) <= 1:
        return labels[0] if labels else ""
    return f"{', '.join(labels[:-1])} и {labels[-1]}"


def _qa_note(profile: _PromptProfile, checks: Sequence[_CheckRecord]) -> str:
    """Describe the real QA work of a profile from stages and enabled checks."""
    active = _active_checks(checks, profile.pipeline)
    recipe_names = _recipe_qa_names(profile)
    has_qc = PipelineBlock.QC in profile.pipeline
    has_jade = PipelineBlock.TEXT in profile.pipeline
    has_clef = any(check.kind == "clef" for check in active) or (
        "clef" in recipe_names and PipelineBlock.GENERATION in profile.pipeline
    )
    labels: list[str] = []
    if has_qc:
        labels.append("QC копии")
    if has_jade:
        labels.append("рубрика Jade")
    if has_clef:
        labels.append("Clef FrameChecker")
    if labels:
        return _join_qa_labels(labels)
    if any(check.kind == "llm" for check in active):
        return "проверки QA"
    return "проверки QA не заданы"


def _decorate_roles(
    profile: _PromptProfile,
    roles: Mapping[str, PromptLibraryRole],
    checks: Sequence[_CheckRecord] = (),
) -> dict[str, PromptLibraryRole]:
    """Add additive labels, notes, zero-card copy and readonly flag."""
    result: dict[str, PromptLibraryRole] = {}
    for name, role in roles.items():
        count = role.count
        label = f"{_ROLE_TITLES.get(name, name)} ({count})"
        next_number = _role_card_number(role, role.next)
        empty_card: PromptLibraryCard | None = None
        if role.rotation == "round_robin" and next_number:
            rotation_note = f"ротация по кругу · следующая {next_number}"
        else:
            rotation_note = ""
        if name == "qa":
            note = _qa_note(profile, checks)
        elif name == "video":
            note = (
                f"look-карточки · {rotation_note}" if count > 0 else "источник берётся из sources"
            )
        elif name == "image":
            note = rotation_note if count > 0 else "обложку собирает card/photo из текста"
        else:
            note = rotation_note
        if count == 0:
            empty_card = _empty_card(name, profile, role.message)
        result[name] = role.model_copy(
            update={
                "label": label,
                "note": note,
                "readonly": True,
                "zero": count == 0,
                "empty_card": empty_card,
            }
        )
    return result


def _empty_card(
    name: str,
    profile: _PromptProfile,
    message: str | None,
) -> PromptLibraryCard:
    """Build the explanatory card shown for a role with zero cards."""
    if name == "video":
        return PromptLibraryCard(
            id="empty",
            title="Видео-промпты не используются",
            description="Видео приходит из очереди исходников",
            body=(
                "Для уникализации видео-промпты не задаются: видео берётся из очереди "
                "исходников и обрабатывается внешним движком."
            ),
        )
    if name == "image":
        return PromptLibraryCard(
            id="empty",
            title="Изображение не задаётся",
            description="card/photo рисует обложку из текста",
            body=(
                "Для программных постов изображение собирает producer card/photo: фон "
                "text_bg_color, обложка с текстом, JPEG q90. Отдельные image-промпты не "
                "используются."
            ),
        )
    return PromptLibraryCard(
        id="empty",
        title=message or f"Роль {name} пуста",
        description="",
        body=message or "",
    )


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
    "read_profile_prompts",
    "write_card_prompt",
    "write_prompt_template",
    "write_text_prompt",
]
