"""Read the explicit operator mapping of the production profile split."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from content_factory.exceptions import ProfileError, ProfileSplitError
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.schemas.profiles.split import (
    ACTIVE_PIPELINE,
    REQUIRED_UNIQ_PROFILE,
    UNIQ_PIPELINE,
    ActiveMapping,
    MappingConfig,
    SplitMapping,
    UniqMapping,
)
from content_factory.services.profile_split.constants import _ACTIVE_COUNT, _SHARED_DIR
from content_factory.services.profiles import is_storage_profile_id
from content_factory.utils.profiles import (
    read_profile_engine_profile,
    read_profile_identity,
    read_profile_language,
)


def load_mapping(path: Path) -> MappingConfig:
    """Read and validate the explicit migration mapping.

    Args:
        path: YAML file with ``profiles`` and ``uniq`` sections.

    Returns:
        Validated mapping.

    Raises:
        ProfileSplitError: The file is unreadable, malformed or ambiguous.
    """
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as ex:
        raise ProfileSplitError(f"не удалось прочитать mapping {path}: {ex}") from ex
    except UnicodeError as ex:
        raise ProfileSplitError(f"mapping {path} не в UTF-8: {ex}") from ex
    except yaml.YAMLError as ex:
        raise ProfileSplitError(f"не удалось разобрать mapping {path}: {ex}") from ex
    if not isinstance(payload, dict):
        raise ProfileSplitError(f"mapping {path} должен быть словарём")
    active = _read_active(payload.get("profiles"))
    uniq = _read_uniq(payload.get("uniq"))
    _check_unique(active, uniq)
    if not any(item.profile_id == REQUIRED_UNIQ_PROFILE for item in uniq):
        raise ProfileSplitError(f"в mapping нет обязательного профиля {REQUIRED_UNIQ_PROFILE}")
    return MappingConfig(profiles=active, uniq=uniq)


def _read_active(raw: object) -> tuple[ActiveMapping, ...]:
    """Read exactly three explicit active profiles."""
    if not isinstance(raw, list) or len(raw) != _ACTIVE_COUNT:
        raise ProfileSplitError(f"в mapping должно быть ровно {_ACTIVE_COUNT} активных профиля")
    active: list[ActiveMapping] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ProfileSplitError(f"запись profiles[{index}] должна быть словарём")
        profile_id = _profile_id(item, f"profiles[{index}]")
        profile_type, method, pipeline = _identity(item, profile_id)
        if method is ProductionMethod.UNIQUEIZATION:
            raise ProfileSplitError(f"активный профиль {profile_id} не может быть uniqueization")
        if pipeline != ACTIVE_PIPELINE:
            raise ProfileSplitError(
                f"у активного профиля {profile_id} pipeline должен быть "
                f"{_blocks(ACTIVE_PIPELINE)}: {_blocks(pipeline)}"
            )
        split = _read_split(item["split"], profile_id) if "split" in item else None
        if split is not None and profile_type is not ProfileType.SHORTS:
            raise ProfileSplitError(f"photo split допустим только для shorts-профиля {profile_id}")
        active.append(
            ActiveMapping(
                profile_id=profile_id,
                profile_type=profile_type,
                method=method,
                pipeline=pipeline,
                split=split,
            )
        )
    return tuple(active)


def _read_uniq(raw: object) -> tuple[UniqMapping, ...]:
    """Read the explicit uniq profiles, including the required one."""
    if not isinstance(raw, list) or not raw:
        raise ProfileSplitError("в mapping должна быть непустая секция uniq")
    uniq: list[UniqMapping] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ProfileSplitError(f"запись uniq[{index}] должна быть словарём")
        profile_id = _profile_id(item, f"uniq[{index}]")
        profile_type, method, pipeline = _identity(item, profile_id)
        if profile_type is not ProfileType.SHORTS or method is not ProductionMethod.UNIQUEIZATION:
            raise ProfileSplitError(f"uniq-профиль {profile_id} должен быть shorts/uniqueization")
        if pipeline != UNIQ_PIPELINE:
            raise ProfileSplitError(
                f"у uniq-профиля {profile_id} pipeline должен быть {_blocks(UNIQ_PIPELINE)}: "
                f"{_blocks(pipeline)}"
            )
        if not isinstance(item.get("language"), str) or not str(item["language"]).strip():
            raise ProfileSplitError(f"у uniq-профиля {profile_id} нет явного language")
        uniq.append(
            UniqMapping(
                profile_id=profile_id,
                profile_type=profile_type,
                method=method,
                language=_language(item, profile_id),
                engine_profile=_engine_profile(item, profile_id),
                pipeline=pipeline,
                theme=_theme(item, profile_id),
            )
        )
    return tuple(uniq)


def _theme(item: dict[str, Any], profile_id: str) -> str:
    """Read the explicit theme of a uniq profile, defaulting to service."""
    raw = item.get("theme", item.get("niche", "uniq"))
    if not isinstance(raw, str) or not raw.strip():
        raise ProfileSplitError(f"у uniq-профиля {profile_id} пустая theme")
    return raw.strip()


def _read_split(raw: object, source_profile_id: str) -> SplitMapping:
    """Read the explicit posts profile of a combined video+photo profile."""
    if not isinstance(raw, dict):
        raise ProfileSplitError(f"split профиля {source_profile_id} должен быть словарём")
    profile_id = _profile_id(raw, f"split профиля {source_profile_id}")
    profile_type, method, pipeline = _identity(raw, profile_id)
    if profile_type is not ProfileType.POSTS or method is not ProductionMethod.PROGRAMMATIC:
        raise ProfileSplitError(f"split-профиль {profile_id} должен быть posts/programmatic")
    if pipeline != ACTIVE_PIPELINE:
        raise ProfileSplitError(
            f"у split-профиля {profile_id} pipeline должен быть {_blocks(ACTIVE_PIPELINE)}: "
            f"{_blocks(pipeline)}"
        )
    return SplitMapping(
        profile_id=profile_id,
        profile_type=profile_type,
        method=method,
        pipeline=pipeline,
    )


def _identity(
    item: dict[str, Any],
    profile_id: str,
) -> tuple[ProfileType, ProductionMethod, tuple[PipelineBlock, ...]]:
    """Validate the mandatory identity of one mapping entry."""
    try:
        identity = read_profile_identity(item, profile_id)
    except ProfileError as ex:
        raise ProfileSplitError(str(ex)) from ex
    return identity.profile_type, identity.method, identity.pipeline


def _profile_id(item: dict[str, Any], label: str) -> str:
    """Read one safe ``<category>/<name>`` profile id."""
    raw = item.get("profile_id")
    if not isinstance(raw, str) or not raw.strip():
        raise ProfileSplitError(f"у {label} нет profile_id")
    profile_id = raw.strip()
    if not is_storage_profile_id(profile_id) or profile_id.split("/", 1)[0] == _SHARED_DIR:
        raise ProfileSplitError(f"недопустимый profile_id в {label}: {profile_id!r}")
    return profile_id


def _language(item: dict[str, Any], profile_id: str) -> str:
    """Read the explicit language of a uniq profile."""
    try:
        return read_profile_language(item, profile_id)
    except ProfileError as ex:
        raise ProfileSplitError(str(ex)) from ex


def _engine_profile(item: dict[str, Any], profile_id: str) -> str:
    """Read the external engine profile of a uniq profile."""
    try:
        return read_profile_engine_profile(item, profile_id)
    except ProfileError as ex:
        raise ProfileSplitError(str(ex)) from ex


def _check_unique(
    active: tuple[ActiveMapping, ...],
    uniq: tuple[UniqMapping, ...],
) -> None:
    """Reject an id claimed by two mapping entries, including a split target."""
    ids = [item.profile_id for item in active]
    ids.extend(item.profile_id for item in uniq)
    ids.extend(item.split.profile_id for item in active if item.split is not None)
    duplicates = sorted({profile_id for profile_id in ids if ids.count(profile_id) > 1})
    if duplicates:
        raise ProfileSplitError(f"повтор profile_id в mapping: {', '.join(duplicates)}")


def _check_slug_collisions(mapping: MappingConfig, blockers: list[str]) -> None:
    """Reject two mapping ids whose stock prefixes are the same slug."""
    ids = [item.profile_id for item in mapping.profiles]
    ids.extend(item.profile_id for item in mapping.uniq)
    ids.extend(item.split.profile_id for item in mapping.profiles if item.split is not None)
    by_slug: dict[str, list[str]] = {}
    for profile_id in ids:
        by_slug.setdefault(profile_id.replace("/", "_"), []).append(profile_id)
    for slug, owners in sorted(by_slug.items()):
        if len(owners) > 1:
            blockers.append(f"коллизия slug {slug}: {', '.join(owners)}")


def _blocks(pipeline: tuple[PipelineBlock, ...]) -> str:
    """Render a pipeline as a compact comma-separated value."""
    return ", ".join(block.value for block in pipeline)


__all__ = ["load_mapping"]
