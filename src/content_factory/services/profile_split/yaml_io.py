"""Round-trip YAML access and identity helpers of the profile split."""

from __future__ import annotations

import copy
import io
import os
import shutil
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from content_factory.exceptions import ProfileError, ProfileSplitError
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.schemas.profiles.split import (
    DEFAULT_PRODUCTION,
    SplitMapping,
    UniqMapping,
)
from content_factory.services.production import VAST_PRODUCER
from content_factory.utils.profiles import read_profile_identity


def _set_identity(
    data: dict[str, Any],
    profile_type: ProfileType,
    method: ProductionMethod,
    pipeline: tuple[PipelineBlock, ...],
) -> None:
    """Write the explicit type, method and pipeline into a profile mapping."""
    data["profile_type"] = profile_type.value
    data["method"] = method.value
    data["pipeline"] = [block.value for block in pipeline]


def _ensure_production(
    data: dict[str, Any],
    profile_id: str,
    method: ProductionMethod,
    blockers: list[str],
) -> bool:
    """Materialize the old default recipe only for a generation profile."""
    if "production" in data:
        return True
    if method is ProductionMethod.GENERATION:
        data["production"] = copy.deepcopy(DEFAULT_PRODUCTION)
        return True
    blockers.append(
        f"у профиля {profile_id} нет production: старый DEFAULT_RECIPE "
        f"не подходит для {method.value}"
    )
    return False


def _keep_video_production(
    data: dict[str, Any],
    profile_id: str,
    blockers: list[str],
) -> bool:
    """Drop the photo layers of a combined source before its posts split.

    A combined video+photo profile can carry ``vast`` and ``card`` in one
    ``production`` list. After the split the source keeps only the video layer,
    because ``shorts/generation`` allows ``vast`` alone. The video step and its
    QA stay untouched; the photo recipe is created on the posts profile.

    Args:
        data: Parsed source ``profile.yaml``.
        profile_id: Source id used in the blocker.
        blockers: Blockers of the current plan.

    Returns:
        ``True`` when the source has a video layer, ``False`` when its
        ``production`` would be empty after the split.
    """
    raw = data.get("production")
    if not isinstance(raw, list):
        return True
    video = [
        item
        for item in raw
        if isinstance(item, dict) and str(item.get("producer") or "").strip() == VAST_PRODUCER
    ]
    if not video:
        blockers.append(
            f"у combined-профиля {profile_id} нет video-слоя {VAST_PRODUCER} "
            "в production: после split shorts-профилю нужен ровно он"
        )
        return False
    data["production"] = copy.deepcopy(video)
    return True


def _load_yaml(path: Path, blockers: list[str]) -> dict[str, Any] | None:
    """Load one profile YAML and report the reason when it is broken."""
    try:
        return _read_yaml(path)
    except ProfileSplitError as ex:
        blockers.append(str(ex))
        return None


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read one profile YAML while keeping comments and key order."""
    yaml_rt = YAML(typ="rt")
    yaml_rt.preserve_quotes = True
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = yaml_rt.load(stream)
    except OSError as ex:
        raise ProfileSplitError(f"не удалось прочитать {path}: {ex}") from ex
    except UnicodeError as ex:
        raise ProfileSplitError(f"{path} не в UTF-8: {ex}") from ex
    except YAMLError as ex:
        raise ProfileSplitError(f"не удалось разобрать {path}: {ex}") from ex
    if not isinstance(data, dict):
        raise ProfileSplitError(f"profile.yaml должен быть словарём: {path}")
    return data


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    """Write a profile YAML atomically in the round-trip style."""
    yaml_rt = YAML(typ="rt")
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096
    stream = io.StringIO()
    try:
        yaml_rt.dump(data, stream)
    except YAMLError as ex:
        raise ProfileSplitError(f"не удалось сериализовать {path}: {ex}") from ex
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(stream.getvalue(), encoding="utf-8")
        if path.exists():
            shutil.copymode(path, temporary)
        temporary.replace(path)
    except OSError as ex:
        raise ProfileSplitError(f"не удалось записать {path}: {ex}") from ex
    finally:
        temporary.unlink(missing_ok=True)


def _changed(
    current: dict[str, Any],
    desired: dict[str, Any],
    keys: tuple[str, ...],
) -> bool:
    """Return whether any managed key differs from the desired value."""
    return any(current.get(key) != desired.get(key) for key in keys)


def _renamed(stored: str, source_slug: str, target_slug: str) -> str | None:
    """Return the stored path under the new profile prefix, or ``None``."""
    path = Path(stored)
    prefix = f"{source_slug}_"
    if not path.name.startswith(prefix):
        return None
    return path.with_name(f"{target_slug}_{path.name[len(prefix) :]}").as_posix()


def _same_identity(data: dict[str, Any], split: SplitMapping) -> bool:
    """Return whether an existing YAML already has the split identity."""
    try:
        identity = read_profile_identity(data, split.profile_id)
    except ProfileError:
        return False
    return (
        identity.profile_type is split.profile_type
        and identity.method is split.method
        and identity.pipeline == split.pipeline
    )


def _new_uniq_data(mapping: UniqMapping) -> dict[str, Any]:
    """Build the minimal YAML of a uniq profile."""
    return {
        "profile_type": mapping.profile_type.value,
        "method": mapping.method.value,
        "pipeline": [block.value for block in mapping.pipeline],
        "language": mapping.language,
        "theme": mapping.theme,
        "engine_profile": mapping.engine_profile,
    }
