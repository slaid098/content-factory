"""Build and validate the posts profile of a combined video+photo split."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions import ProfileError, ProfileSplitError
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.schemas.profiles.split import POSTS_PRODUCTION, SplitMapping
from content_factory.services.production import read_recipe
from content_factory.services.profile_split.constants import (
    _FONTS_DIR,
    _SHARED_DIR,
    _SPLIT_COPY_KEYS,
    _TEXT_PROMPT,
)
from content_factory.utils.profiles import (
    read_profile_engine_profile,
    read_profile_identity,
    read_profile_language,
    read_profile_positive_int,
    read_profile_theme,
    reject_uniq_generator_keys,
)
from content_factory.utils.prompts import read_text_prompt_file


def _build_posts_data(
    source: dict[str, Any],
    split: SplitMapping,
) -> dict[str, Any]:
    """Build the YAML of the new posts profile from the combined source.

    The text prompt, font and overlay style are preserved, while video
    geometry, rental and audio settings stay with the source. The photo recipe
    is the only valid production block of ``posts/programmatic``.
    """
    data = {key: copy.deepcopy(source[key]) for key in _SPLIT_COPY_KEYS if key in source}
    if "theme" in data:
        # The canonical theme wins over the legacy niche; keep one explicit key.
        data.pop("niche", None)
    data.update(
        {
            "profile_type": split.profile_type.value,
            "method": split.method.value,
            "pipeline": [block.value for block in split.pipeline],
            "production": copy.deepcopy(POSTS_PRODUCTION),
        }
    )
    return data


def _split_asset_copies(
    source_dir: Path,
    target_dir: Path,
    profiles_root: Path,
    source: dict[str, Any],
) -> list[tuple[Path, Path]]:
    """Return text assets the posts profile needs from its video source.

    The text prompt is mandatory because the posts pipeline always has a text
    block. A local font is copied; a shared font is resolved in place without
    duplication. A Jade rubric file moves with its profile.

    Raises:
        ProfileSplitError: A required prompt, font or rubric is missing.
    """
    prompt = source_dir / _TEXT_PROMPT
    if not prompt.is_file():
        raise ProfileSplitError(f"у combined-профиля нет {_TEXT_PROMPT}: {prompt}")
    copies: list[tuple[Path, Path]] = []
    _add_asset(copies, prompt, target_dir / prompt.name)
    _add_font(copies, source_dir, target_dir, profiles_root, source, "font")
    _add_font(copies, source_dir, target_dir, profiles_root, source, "footer_font")
    _add_rubric(copies, source_dir, target_dir, source)
    return copies


def _add_asset(
    copies: list[tuple[Path, Path]],
    source: Path,
    destination: Path,
) -> None:
    """Add a file copy unless the destination already has the file."""
    if not destination.exists():
        copies.append((source, destination))


def _add_font(
    copies: list[tuple[Path, Path]],
    source_dir: Path,
    target_dir: Path,
    profiles_root: Path,
    data: dict[str, Any],
    key: str,
) -> None:
    """Add a local font copy; a shared font stays shared."""
    raw = data.get(key)
    if raw is None:
        return
    name = str(raw).strip()
    if not name:
        raise ProfileSplitError(f"у combined-профиля пустой {key}")
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ProfileSplitError(f"{key} должен быть относительным именем файла: {name}")
    local = source_dir / _FONTS_DIR / relative
    shared = profiles_root / _SHARED_DIR / _FONTS_DIR / relative
    if local.is_file():
        _add_asset(copies, local, target_dir / _FONTS_DIR / relative)
    elif not shared.is_file():
        raise ProfileSplitError(f"шрифт {name!r} не найден ни в профиле, ни в _shared/fonts")


def _add_rubric(
    copies: list[tuple[Path, Path]],
    source_dir: Path,
    target_dir: Path,
    data: dict[str, Any],
) -> None:
    """Copy the Jade rubric file referenced by the source profile."""
    jade = data.get("jade")
    if not isinstance(jade, dict):
        return
    raw = jade.get("rubric")
    if raw is None:
        return
    name = str(raw).strip()
    relative = Path(name)
    if not name or relative.is_absolute() or ".." in relative.parts:
        raise ProfileSplitError(f"jade.rubric должен быть относительным файлом: {name!r}")
    source = source_dir / relative
    if not source.is_file():
        raise ProfileSplitError(f"нет файла рубрики Jade: {source}")
    _add_asset(copies, source, target_dir / relative)


def _validate_active(
    data: dict[str, Any],
    profile_id: str,
    directory: Path,
    data_dir: Path,
    blockers: list[str],
) -> bool:
    """Validate one active profile before apply."""
    try:
        identity = read_profile_identity(data, profile_id)
        read_profile_theme(data, profile_id)
        read_profile_language(data, profile_id)
        read_recipe(data, profile_id, directory=directory)
        read_profile_positive_int(data, "width", profile_id)
        read_profile_positive_int(data, "height", profile_id)
    except ProfileError as ex:
        blockers.append(f"профиль {profile_id} не станет валидным: {ex}")
        return False
    if PipelineBlock.TEXT in identity.pipeline:
        return _check_text_assets(data, profile_id, directory, data_dir / PROFILES_DIR, blockers)
    return True


def _validate_uniq(
    data: dict[str, Any],
    profile_id: str,
    directory: Path,
    data_dir: Path,
    blockers: list[str],
) -> bool:
    """Validate a uniq profile before apply."""
    try:
        identity = read_profile_identity(data, profile_id)
        reject_uniq_generator_keys(data, profile_id)
        read_profile_engine_profile(data, profile_id)
        read_profile_language(data, profile_id)
        read_profile_theme(data, profile_id)
        read_recipe(data, profile_id, directory=directory)
    except ProfileError as ex:
        blockers.append(f"uniq-профиль {profile_id} не станет валидным: {ex}")
        return False
    if PipelineBlock.TEXT in identity.pipeline:
        return _check_text_assets(data, profile_id, directory, data_dir / PROFILES_DIR, blockers)
    return True


def _validate_split(
    data: dict[str, Any],
    profile_id: str,
    directory: Path,
    blockers: list[str],
) -> bool:
    """Validate a posts profile before apply."""
    try:
        read_profile_identity(data, profile_id)
        read_profile_theme(data, profile_id)
        read_profile_language(data, profile_id)
        read_recipe(data, profile_id, directory=directory)
        read_profile_positive_int(data, "width", profile_id)
        read_profile_positive_int(data, "height", profile_id)
    except ProfileError as ex:
        blockers.append(f"split-профиль {profile_id} не станет валидным: {ex}")
        return False
    return True


def _check_text_assets(
    data: dict[str, Any],
    profile_id: str,
    directory: Path,
    profiles_root: Path,
    blockers: list[str],
) -> bool:
    """Require the prompt and font of a profile whose pipeline has text."""
    try:
        read_text_prompt_file(directory)
    except ProfileError as ex:
        blockers.append(f"у профиля {profile_id} нет текстовых ассетов: {ex}")
        return False
    font = data.get("font")
    if not isinstance(font, str) or not font.strip():
        blockers.append(f"у профиля {profile_id} нет шрифта для блока text")
        return False
    if not _font_exists(directory, profiles_root, font.strip()):
        blockers.append(f"у профиля {profile_id} не найден шрифт {font.strip()!r}")
        return False
    return True


def _font_exists(directory: Path, profiles_root: Path, name: str) -> bool:
    """Return whether a font is in the profile folder or shared fonts."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        return False
    return (directory / _FONTS_DIR / relative).is_file() or (
        profiles_root / _SHARED_DIR / _FONTS_DIR / relative
    ).is_file()
