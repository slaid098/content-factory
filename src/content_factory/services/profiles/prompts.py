"""Prompt API bodies of a profile: legacy view and unified role library.

The file primitives and the role-card read model live in
:mod:`content_factory.utils.prompt_library` because the generator uses them
too. This module adds the profile API view: load the validated profile, build
all prompt roles and keep the legacy GET/PUT endpoints compatible for agents.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import JadeSettings
from content_factory.schemas.profiles.api import (
    ProfileCheckPrompt,
    ProfilePrompts,
    PromptCard,
    PromptCardResponse,
    PromptFile,
    PromptLibraryCard,
    PromptLibraryRole,
    PromptModifier,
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
from content_factory.services.profiles.registry import get_profile
from content_factory.utils.prompt_library import (
    LIBRARY_FILENAME,
    qa_card,
    qa_role_parts,
    read_image_cards,
    read_library_role,
    read_modifiers,
    read_text_cards,
    rubric_text,
    video_cards_from_looks,
    write_text_card,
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
    read_text_prompt_file,
    template_path,
    validate_prompt_text,
    write_look_overrides,
    write_text_file,
)
from content_factory.utils.run_id import profile_slug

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

    @property
    def jade(self) -> JadeSettings | None:
        """Jade gate settings of the profile, when enabled."""
        ...

    @property
    def checks(self) -> tuple[Any, ...]:
        """Declarative profile checks in declaration order."""
        ...


def read_profile_prompts(
    data_dir: Path,
    profile_id: str,
    *,
    output_dir: Path | None = None,
    uniq_output_dir: Path | None = None,
) -> ProfilePrompts:
    """Build the prompt view of one profile with all four roles.

    The legacy fields ``template``, ``cards`` and ``photo`` stay intact, while
    ``roles`` exposes the unified read-only library: text, video, image and
    QA cards with count, rotation and the next card pointer. A cursor from
    ``generated/<lang>/<slug>/rotation.json`` or ``text_rotation.json`` is
    reflected in the role's next pointer without writing anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        output_dir: Root of generated runs for the video rotation cursor.
        uniq_output_dir: Root of uniq runs for a uniq profile cursor.

    Returns:
        Legacy prompt files/cards, all role cards and preserved modifiers.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    profile = _load_profile(data_dir, profile_id)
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
    roles = _roles(profile, video_cards, output_dir, uniq_output_dir)
    modifiers = tuple(
        PromptModifier(
            id=item.id,
            title=item.title,
            description=item.description,
            body=item.body,
        )
        for item in read_modifiers(profile.dir)
    )
    return ProfilePrompts(
        template=template,
        cards=cards,
        photo=_photo_prompt(profile),
        roles=_decorate_roles(profile, roles),
        modifiers=modifiers,
        checks=_check_prompts(profile),
        role_order=_role_order(profile),
        readonly=True,
    )


def _check_prompts(profile: _PromptProfile) -> tuple[ProfileCheckPrompt, ...]:
    """Build read-only prompt descriptors of the profile declarative checks."""
    return tuple(
        ProfileCheckPrompt(
            id=check.id,
            kind=check.kind,
            stage=check.stage,
            enabled=check.enabled,
            name=check.name,
            description=check.description,
            model=check.model,
            prompt=check.prompt,
            questions=dict(check.questions),
            rubric=check.rubric,
            criteria=tuple(check.criteria),
            criteria_link=check.criteria_link,
            criteria_prompts=dict(check.criteria_prompts),
            floors=dict(check.floors),
            pass_score=check.pass_score,
            thresholds=dict(check.thresholds),
            params=dict(check.params),
            artifact=check.artifact,
            frames=check.param_frames,
            attempts=check.param_attempts,
            timeout_seconds=check.param_timeout,
            prompt_links=tuple(check.prompt_links),
        )
        for check in getattr(profile, "checks", ()) or ()
        if check.kind in {"clef", "llm"}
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


def write_text_prompt(data_dir: Path, profile_id: str, text: str) -> PromptFile:
    """Replace the primary text card of a profile with a text block.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        text: New text prompt.

    Returns:
        The written file name and text.

    Raises:
        ProfileError: The profile is missing or malformed, or its pipeline
            has no text block.
        ProfileValidationError: The text is blank or too long.
        ProfileStorageError: The file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    if not _has_text_block(profile.pipeline):
        raise ProfileError(f"у профиля {profile_id} нет блока text")
    validate_prompt_text(text)
    filename = write_text_card(profile.dir, text)
    return PromptFile(filename=filename, text=text)


def _roles(
    profile: _PromptProfile,
    video_cards: tuple[LibraryCard, ...],
    output_dir: Path | None,
    uniq_output_dir: Path | None,
) -> dict[str, PromptLibraryRole]:
    """Build the four prompt roles with count, rotation and next pointer."""
    text_cards = read_text_cards(profile.dir) if _has_text_block(profile.pipeline) else ()
    image_cards = read_image_cards(profile.dir)
    qa_cards = _qa_cards(profile)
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
            "Роль qa пуста: рубрика Jade не задана.",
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


def _qa_cards(profile: _PromptProfile) -> tuple[LibraryCard, ...]:
    """Return QA cards: explicit cards or Jade, plus declarative check prompts."""
    checks = getattr(profile, "checks", ()) or ()
    library, custom_checks = qa_role_parts(profile.dir, checks)
    if library:
        cards = list(library)
    else:
        custom = bool(profile.jade is not None and profile.jade.rubric)
        cards = [qa_card(rubric_text(profile), custom=custom)]
    for check in custom_checks:
        cards.append(_check_card(check))
    return tuple(cards)


def _check_card(check: Any) -> LibraryCard:
    """Build one read-only QA prompt card from a declarative check."""
    title = str(getattr(check, "name", None) or getattr(check, "id", "check"))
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
                description_text = criteria_prompts.get(name)
                labels.append(f"{name}: {description_text}" if description_text else name)
            for name, description_text in criteria_prompts.items():
                if str(name) not in seen:
                    labels.append(f"{name}: {description_text}")
            parts.append("Критерии: " + "; ".join(labels))
        else:
            parts.append("Критерии: " + ", ".join(str(item) for item in criteria))
    elif isinstance(criteria_prompts, Mapping) and criteria_prompts:
        parts.append(
            "Критерии: "
            + "; ".join(
                f"{name}: {description_text}" for name, description_text in criteria_prompts.items()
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
        id=str(getattr(check, "id", "check")),
        title=title,
        description=description,
        body=body,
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


def _active_checks(profile: _PromptProfile) -> tuple[Any, ...]:
    """Return enabled declarative checks that belong to a pipeline stage."""
    blocks = set(profile.pipeline)
    active: list[Any] = []
    for check in getattr(profile, "checks", ()) or ():
        if getattr(check, "enabled", True) is False:
            continue
        block = _CHECK_STAGE_BLOCKS.get(str(getattr(check, "stage", "")))
        if block is not None and block not in blocks:
            continue
        active.append(check)
    return tuple(active)


def _recipe_qa_names(profile: _PromptProfile) -> tuple[str, ...]:
    """Return QA names declared by the production recipe layers."""
    names: list[str] = []
    for layer in getattr(profile, "production", ()) or ():
        for name in getattr(layer, "checks", ()) or ():
            if isinstance(name, str) and name.strip():
                names.append(name.strip().lower())
    return tuple(names)


def _join_qa_labels(labels: Sequence[str]) -> str:
    """Join QA labels with Russian conjunction punctuation."""
    if len(labels) <= 1:
        return labels[0] if labels else ""
    return f"{', '.join(labels[:-1])} и {labels[-1]}"


def _qa_note(profile: _PromptProfile) -> str:
    """Describe the real QA work of a profile from stages and active checks."""
    checks = _active_checks(profile)
    recipe_names = _recipe_qa_names(profile)
    has_qc = PipelineBlock.QC in profile.pipeline
    has_jade = PipelineBlock.TEXT in profile.pipeline
    has_clef = any(getattr(check, "kind", "") == "clef" for check in checks) or (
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
    if any(getattr(check, "kind", "") == "llm" for check in checks):
        return "проверки QA"
    return "проверки QA не заданы"


def _decorate_roles(
    profile: _PromptProfile,
    roles: Mapping[str, PromptLibraryRole],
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
            note = _qa_note(profile)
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


def _photo_prompt(profile: _PromptProfile) -> PromptFile | None:
    """Keep the legacy photo/text prompt field compatible with old clients."""
    if not _has_text_block(profile.pipeline):
        return None
    library = read_library_role(profile.dir, "text")
    if library:
        return PromptFile(filename=LIBRARY_FILENAME, text=library[0].body)
    name, text = read_text_prompt_file(profile.dir)
    return PromptFile(filename=name, text=text)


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
