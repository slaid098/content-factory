"""Presentation of profile prompt roles: labels, notes and empty cards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

import yaml

from content_factory.schemas.profiles.api import PromptLibraryCard, PromptLibraryRole
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType


class _PromptPresentation(Protocol):
    """Profile fields the prompt role presentation reads."""

    @property
    def dir(self) -> Path:
        """Profile directory that holds ``profile.yaml``."""
        ...

    @property
    def profile_type(self) -> ProfileType:
        """Content type of the profile."""
        ...

    @property
    def method(self) -> ProductionMethod:
        """Production method of the profile."""
        ...

    @property
    def pipeline(self) -> tuple[PipelineBlock, ...]:
        """Declared pipeline blocks of the profile."""
        ...


class _CheckLike(Protocol):
    """Stored check fields used by the QA note."""

    @property
    def kind(self) -> str:
        """Check kind (llm, clef, deterministic, ...)."""
        ...

    @property
    def stage(self) -> str:
        """Pipeline stage of the check."""
        ...


_ROLE_TITLES = {"text": "Текст", "video": "Видео", "image": "Изображение", "qa": "QA"}


def role_order(profile: _PromptPresentation) -> tuple[str, ...]:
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
}


def _active_checks(
    checks: Sequence[_CheckLike],
    pipeline: Sequence[PipelineBlock],
) -> tuple[_CheckLike, ...]:
    """Return enabled stored checks that belong to a declared pipeline stage."""
    blocks = set(pipeline)
    active: list[_CheckLike] = []
    for check in checks:
        if getattr(check, "enabled", True) is False:
            continue
        block = _CHECK_STAGE_BLOCKS.get(str(check.stage))
        if block is not None and block not in blocks:
            continue
        active.append(check)
    return tuple(active)


def _recipe_qa_names(profile: _PromptPresentation) -> tuple[str, ...]:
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


def _qa_note(profile: _PromptPresentation, checks: Sequence[_CheckLike]) -> str:
    """Describe the real QA work of a profile from stages and enabled checks."""
    active = _active_checks(checks, profile.pipeline)
    recipe_names = _recipe_qa_names(profile)
    has_qc = profile.method is ProductionMethod.UNIQUEIZATION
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


def decorate_roles(
    profile: _PromptPresentation,
    roles: Mapping[str, PromptLibraryRole],
    checks: Sequence[_CheckLike] = (),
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
            empty_card = _empty_card(name, role.message)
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


__all__ = ["decorate_roles", "role_order"]
