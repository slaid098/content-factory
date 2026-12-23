"""Validation of profile fields shared by the registry and the generator."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.constants import LANGUAGE_CODE_RE, NICHE_CODE_RE
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.delivery import (
    MAX_TITLE_LENGTH,
    MAX_TITLE_RULES_LENGTH,
    DeliveryInfo,
    TitleConfig,
    TitleMode,
)
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileIdentity,
    ProfileType,
)
from content_factory.utils.filesystem import read_yaml_mapping
from content_factory.utils.profile_checks import read_profile_checks

_PIPELINES: Mapping[tuple[ProfileType, ProductionMethod], tuple[tuple[PipelineBlock, ...], ...]] = {
    (ProfileType.SHORTS, ProductionMethod.GENERATION): (
        (PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
        (PipelineBlock.GENERATION, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY),
    ),
    (ProfileType.SHORTS, ProductionMethod.PROGRAMMATIC): (
        (PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
        (PipelineBlock.GENERATION, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY),
    ),
    (ProfileType.POSTS, ProductionMethod.PROGRAMMATIC): (
        (PipelineBlock.GENERATION, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY),
    ),
    (ProfileType.SHORTS, ProductionMethod.UNIQUEIZATION): (
        (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.ASSEMBLY),
        (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY),
    ),
}

_UNIQ_FORBIDDEN_KEYS = frozenset(
    {
        "audio",
        "disk_space",
        "fps",
        "frames",
        "gpu",
        "gpu_ram",
        "height",
        "image",
        "inet_down",
        "inet_down_cost",
        "inet_up_cost",
        "looks",
        "max_cost",
        "production",
        "rent",
        "width",
        "workflow",
    }
)
"""Keys that belong to a generation profile and never to a uniq one."""

_LEGACY_RECIPE_KEYS = frozenset({"content_id", "engine_profile", "generator", "production"})
"""Legacy-only keys that a recipe profile never declares alongside its variants."""

_HASHTAG_RE = re.compile(r"[\w][\w-]*")
_TITLE_KEYS = frozenset({"mode", "value", "model", "rules"})
_MAX_HASHTAGS = 10
_MISSING = object()
_DESCRIPTION_TITLE_MIN = 3
_DESCRIPTION_TITLE_MAX = 80
_DESCRIPTION_SUMMARY_MIN = 20
_DESCRIPTION_SUMMARY_MAX = 300
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})


def read_profile_language(data: Mapping[str, Any], label: str) -> str:
    """Return a validated language code; ``ru`` is the default."""
    value = str(data.get("language") or "ru").strip()
    if LANGUAGE_CODE_RE.fullmatch(value) is None:
        raise ProfileError(f"в профиле {label} недопустимый язык: {value!r}")
    return value


def read_profile_niche(data: Mapping[str, Any], label: str, default: str) -> str:
    """Return a validated niche; an empty value falls back to *default*."""
    value = str(data.get("niche") or "").strip() or default
    if NICHE_CODE_RE.fullmatch(value) is None:
        raise ProfileError(f"в профиле {label} недопустимая ниша: {value!r}")
    return value


def read_profile_theme(data: Mapping[str, Any], label: str) -> str:
    """Return the explicit theme of a profile.

    ``theme`` wins over the legacy ``niche`` key. The category or the
    directory of the profile is never used as a fallback.

    Raises:
        ProfileError: Both keys are missing, blank or malformed.
    """
    raw = data.get("theme")
    if raw is None:
        raw = data.get("niche")
    if not isinstance(raw, str) or not raw.strip():
        raise ProfileError(f"в профиле {label} нет явной темы: укажите theme или niche")
    value = raw.strip()
    if NICHE_CODE_RE.fullmatch(value) is None:
        raise ProfileError(f"в профиле {label} недопустимая тема: {value!r}")
    return value


def read_profile_positive_int(data: Mapping[str, Any], key: str, label: str) -> int:
    """Return a required positive integer field."""
    try:
        value = int(data.get(key, 0))
    except (TypeError, ValueError) as ex:
        raise ProfileError(f"в профиле {label} {key} должен быть числом") from ex
    if value <= 0:
        raise ProfileError(f"в профиле {label} {key} должен быть больше нуля")
    return value


def read_profile_type(data: Mapping[str, Any], label: str) -> ProfileType:
    """Return the mandatory ``profile_type`` of a profile.

    Raises:
        ProfileError: The key is missing, not a string or unknown. The
            retired ``legacy`` value and composite values are unknown.
    """
    return _read_enum(data, "profile_type", label, ProfileType)


def read_profile_method(data: Mapping[str, Any], label: str) -> ProductionMethod:
    """Return the mandatory ``method`` of a profile.

    Raises:
        ProfileError: The key is missing, not a string or unknown.
    """
    return _read_enum(data, "method", label, ProductionMethod)


def read_profile_pipeline(
    data: Mapping[str, Any],
    label: str,
    profile_type: ProfileType,
    method: ProductionMethod,
) -> tuple[PipelineBlock, ...]:
    """Return the ordered pipeline blocks of a profile.

    Only the exact sequences of the allowlist are accepted: every block is
    known, no block repeats, no mandatory block is missing, no extra block is
    present and the order is preserved. ``qc`` without ``uniq``, ``text``
    without ``assembly`` and a mixed method are rejected.

    Args:
        data: Parsed ``profile.yaml``.
        label: Profile id used in error messages.
        profile_type: Declared profile type.
        method: Declared production method.

    Returns:
        Pipeline blocks in declaration order.

    Raises:
        ProfileError: The key is missing or malformed, or the sequence is not
            allowed for the type and method pair.
    """
    raw = data.get("pipeline")
    if not isinstance(raw, list) or not raw:
        raise ProfileError(f"в профиле {label} pipeline должен быть непустым списком")
    blocks: list[PipelineBlock] = []
    for value in raw:
        if not isinstance(value, str):
            raise ProfileError(f"в профиле {label} блок pipeline должен быть строкой: {value!r}")
        try:
            block = PipelineBlock(value.strip())
        except ValueError as ex:
            known = ", ".join(item.value for item in PipelineBlock)
            raise ProfileError(
                f"неизвестный блок pipeline {value!r} в профиле {label}: допустимы {known}"
            ) from ex
        if block in blocks:
            raise ProfileError(f"повтор блока pipeline {block.value!r} в профиле {label}")
        blocks.append(block)
    allowed = _allowed_pipelines(profile_type, method, label)
    if tuple(blocks) not in allowed:
        options = "; ".join(" + ".join(block.value for block in item) for item in allowed)
        raise ProfileError(
            f"недопустимый pipeline профиля {label}: {', '.join(blocks)}; "
            f"для {profile_type.value}/{method.value} допустимы {options}"
        )
    return tuple(blocks)


def read_profile_identity(data: Mapping[str, Any], label: str) -> ProfileIdentity:
    """Return the mandatory type, method and pipeline of a profile."""
    profile_type = read_profile_type(data, label)
    method = read_profile_method(data, label)
    pipeline = read_profile_pipeline(data, label, profile_type, method)
    return ProfileIdentity(profile_type=profile_type, method=method, pipeline=pipeline)


@dataclass(frozen=True, slots=True)
class ContentIdConfig:
    """Content ID thresholds of a legacy uniqueization profile.

    Both thresholds are optional in the YAML contract, but a checked copy is
    accepted only when both are declared: without them the gate is
    fail-closed and only the explicit canary flag accepts a ``not_checked``
    copy. The type lives here until the legacy loader is removed by R37.
    """

    max_similarity: float | None = None
    max_copy_similarity: float | None = None

    @property
    def configured(self) -> bool:
        """Return whether both similarity thresholds are declared."""
        return self.max_similarity is not None and self.max_copy_similarity is not None


def read_profile_engine_profile(data: Mapping[str, Any], label: str) -> str:
    """Return the external engine profile of a uniqueization profile.

    Raises:
        ProfileError: The key is missing, not a string or blank.
    """
    value = data.get("engine_profile")
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"в профиле {label} engine_profile должен быть непустой строкой")
    return value.strip()


def read_profile_content_id(data: Mapping[str, Any], label: str) -> ContentIdConfig:
    """Return the validated Content ID thresholds of a uniq profile.

    An absent block means no thresholds: the Content ID gate is fail-closed
    for a checked copy and only the explicit canary flag may accept a
    ``not_checked`` copy. Unknown keys inside the block are ignored so a newer
    engine/profile schema does not break an older reader.

    Raises:
        ProfileError: The block is not a mapping, or a threshold is not a
            finite number in ``[0, 1]``.
    """
    raw = data.get("content_id")
    if raw is None:
        return ContentIdConfig()
    if not isinstance(raw, Mapping):
        raise ProfileError(f"в профиле {label} content_id должен быть словарём")
    return ContentIdConfig(
        max_similarity=_content_id_threshold(raw, "max_similarity", label),
        max_copy_similarity=_content_id_threshold(raw, "max_copy_similarity", label),
    )


def _content_id_threshold(raw: Mapping[str, Any], key: str, label: str) -> float | None:
    """Read one optional similarity threshold in the closed range ``[0, 1]``."""
    if key not in raw or raw[key] is None:
        return None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileError(f"в профиле {label} content_id.{key} должен быть числом 0..1")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ProfileError(f"в профиле {label} content_id.{key} должен быть в диапазоне 0..1")
    return number


def reject_uniq_generator_keys(data: Mapping[str, Any], label: str) -> None:
    """Reject generator-only fields of a uniqueization profile.

    Raises:
        ProfileError: The profile declares geometry, a recipe, rental or audio
            settings that only generation profiles use.
    """
    found = sorted(_UNIQ_FORBIDDEN_KEYS.intersection(data))
    if found:
        raise ProfileError(
            f"в uniq-профиле {label} запрещены генераторные ключи: {', '.join(found)}"
        )


def reject_legacy_profile_keys(data: Mapping[str, Any], label: str) -> None:
    """Reject legacy-only keys of a recipe profile.

    A profile that declares ``recipe.variants`` is produced by cubes only: the
    legacy ``production`` recipe, the ``generator`` assets, the external engine
    identity and the Content ID thresholds belong to the legacy loaders and
    must never reach the registry or the delivery list. A legacy profile
    without ``recipe.variants`` keeps its old behaviour.

    Raises:
        ProfileError: A recipe profile declares a legacy-only key.
    """
    if not has_recipe_variants(data):
        return
    found = sorted(_LEGACY_RECIPE_KEYS.intersection(data))
    if found:
        raise ProfileError(f"в recipe-профиле {label} запрещены legacy-ключи: {', '.join(found)}")


def has_recipe_variants(data: Mapping[str, Any]) -> bool:
    """Return whether a profile declares a non-empty ``recipe.variants`` block."""
    recipe = data.get("recipe")
    if not isinstance(recipe, Mapping):
        return False
    variants = recipe.get("variants")
    return isinstance(variants, Mapping) and bool(variants)


def profile_declares_recipe(directory: Path) -> bool:
    """Return whether ``profile.yaml`` of a profile directory declares variants.

    A missing or unreadable file reports ``False``: the caller keeps the
    legacy dispatch and the loader itself reports the real error.
    """
    try:
        data = read_yaml_mapping(directory / "profile.yaml", "profile.yaml")
    except ValueError:
        return False
    return has_recipe_variants(data)


def _read_enum[E: ProfileType | ProductionMethod](
    data: Mapping[str, Any],
    key: str,
    label: str,
    enum: type[E],
) -> E:
    """Read one mandatory enum field with a precise error."""
    raw = data.get(key)
    if raw is None:
        raise ProfileError(f"в профиле {label} нет обязательного ключа {key}")
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} {key} должен быть строкой: {raw!r}")
    try:
        return enum(raw.strip())
    except ValueError as ex:
        allowed = ", ".join(item.value for item in enum)
        raise ProfileError(
            f"неизвестный {key} {raw!r} в профиле {label}: допустимы {allowed}"
        ) from ex


def _allowed_pipelines(
    profile_type: ProfileType,
    method: ProductionMethod,
    label: str,
) -> tuple[tuple[PipelineBlock, ...], ...]:
    """Return the allowed pipeline sequences of one type and method pair.

    Raises:
        ProfileError: The pair has no production path at all.
    """
    allowed = _PIPELINES.get((profile_type, method))
    if allowed is None:
        raise ProfileError(
            f"в профиле {label} сочетание {profile_type.value}/{method.value} не поддержано"
        )
    return allowed


def read_profile_title(data: Mapping[str, Any], label: str) -> str | None:
    """Return the optional human-readable profile title.

    A missing key, ``null``, a blank string and a whitespace-only string mean
    no title. The returned value is stripped and stays on one line.

    Raises:
        ProfileError: The value is not a string, holds a line break or does
            not fit 3..80 characters.
    """
    return _read_description_line(
        data.get("title"),
        "title",
        label,
        _DESCRIPTION_TITLE_MIN,
        _DESCRIPTION_TITLE_MAX,
    )


def read_profile_summary(data: Mapping[str, Any], label: str) -> str | None:
    """Return the optional one-line profile summary.

    A missing key, ``null``, a blank string and a whitespace-only string mean
    no summary. The returned value is stripped and stays on one line.

    Raises:
        ProfileError: The value is not a string, holds a line break or does
            not fit 20..300 characters.
    """
    return _read_description_line(
        data.get("summary"),
        "summary",
        label,
        _DESCRIPTION_SUMMARY_MIN,
        _DESCRIPTION_SUMMARY_MAX,
    )


def read_profile_delivery(data: Mapping[str, Any], label: str) -> DeliveryInfo:
    """Return the optional delivery policy of one profile.

    A missing ``delivery`` block, ``null``, an empty mapping and a missing
    ``delivery.title`` all mean ``none``: the profile generates no titles and
    the sidecar has no hashtags. Only an explicit ``generated`` block opts the
    profile into title generation.

    Args:
        data: Parsed ``profile.yaml``.
        label: Profile id used in error messages.

    Returns:
        Validated title policy and hashtags.

    Raises:
        ProfileError: The block, its title or its hashtags are malformed.
    """
    raw = data.get("delivery")
    if raw is None:
        return DeliveryInfo()
    if not isinstance(raw, Mapping):
        raise ProfileError(f"в профиле {label} delivery должен быть словарём")
    title = raw.get("title", _MISSING)
    hashtags = raw.get("hashtags", _MISSING)
    return DeliveryInfo(
        title=TitleConfig() if title is _MISSING else _read_title_config(title, label),
        hashtags=() if hashtags is _MISSING else _read_hashtags(hashtags, label),
    )


def _read_description_line(
    raw: object,
    key: str,
    label: str,
    minimum: int,
    maximum: int,
) -> str | None:
    """Validate one optional single-line profile description field."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} {key} должен быть строкой")
    value = raw.strip()
    if not value:
        return None
    if "\n" in value or "\r" in value:
        raise ProfileError(f"в профиле {label} {key} должен быть одной строкой")
    if any(unicodedata.category(char) in _FORBIDDEN_CATEGORIES for char in value):
        raise ProfileError(f"в профиле {label} {key} содержит непечатаемые символы")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as ex:
        raise ProfileError(f"в профиле {label} {key} нельзя закодировать в UTF-8") from ex
    if not minimum <= len(value) <= maximum:
        raise ProfileError(
            f"в профиле {label} {key} должен быть длиной {minimum}..{maximum} символов"
        )
    return value


def _read_title_config(raw: object, label: str) -> TitleConfig:
    """Validate the ``delivery.title`` object.

    ``mode`` is mandatory inside an explicit block: an implicit ``generated``
    fallback would make a profile spend the global title model by accident.
    Fields of another mode and unknown fields are rejected instead of ignored.
    """
    if not isinstance(raw, Mapping):
        raise ProfileError(f"в профиле {label} delivery.title должен быть словарём")
    for key in raw:
        if not isinstance(key, str):
            raise ProfileError(
                f"в профиле {label} delivery.title содержит нестроковое поле: {key!r}"
            )
    extra = sorted(set(raw) - _TITLE_KEYS)
    if extra:
        raise ProfileError(
            f"в профиле {label} delivery.title содержит неизвестные поля: {', '.join(extra)}"
        )
    if "mode" not in raw:
        raise ProfileError(f"в профиле {label} delivery.title должен содержать mode")
    mode = _read_title_mode(raw["mode"], label)
    if mode is TitleMode.NONE:
        _reject_title_fields(raw, ("value", "model", "rules"), "none-название", label)
        return TitleConfig(mode=TitleMode.NONE)
    if mode is TitleMode.FIXED:
        _reject_title_fields(raw, ("model", "rules"), "fixed-название", label)
        return TitleConfig(mode=TitleMode.FIXED, value=_read_fixed_title(raw.get("value"), label))
    if "value" in raw:
        raise ProfileError(f"в профиле {label} generated-название не принимает value")
    return TitleConfig(
        mode=TitleMode.GENERATED,
        model=_read_title_model(raw.get("model"), label),
        rules=_read_title_rules(raw.get("rules"), label),
    )


def _reject_title_fields(
    raw: Mapping[object, object],
    keys: tuple[str, ...],
    kind: str,
    label: str,
) -> None:
    """Reject fields that belong to another title mode."""
    found = [key for key in keys if key in raw]
    if found:
        raise ProfileError(f"в профиле {label} {kind} не принимает {', '.join(found)}")


def _read_title_mode(raw: object, label: str) -> TitleMode:
    """Return a known title mode."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} неизвестный режим названия: {raw!r}")
    try:
        return TitleMode(raw)
    except ValueError as ex:
        raise ProfileError(f"в профиле {label} неизвестный режим названия: {raw!r}") from ex


def _read_fixed_title(raw: object, label: str) -> str:
    """Return the collapsed title of a ``fixed`` profile."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} fixed-название должно быть строкой")
    value = " ".join(raw.split())
    if not value or len(value) > MAX_TITLE_LENGTH:
        raise ProfileError(
            f"в профиле {label} fixed-название должно быть длиной 1..{MAX_TITLE_LENGTH} символов"
        )
    return value


def _read_title_model(raw: object, label: str) -> str:
    """Return the model of a ``generated`` profile without whitespace."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} model названия должен быть строкой")
    if not raw or any(char.isspace() for char in raw):
        raise ProfileError(
            f"в профиле {label} model названия должен быть непустой строкой без пробелов"
        )
    return raw


def _read_title_rules(raw: object, label: str) -> str:
    """Return the literal editorial rules of a ``generated`` profile."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} rules названия должны быть строкой")
    value = raw.strip()
    if not value:
        raise ProfileError(f"в профиле {label} rules названия должны быть непустым текстом")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as ex:
        raise ProfileError(f"в профиле {label} rules названия нельзя закодировать в UTF-8") from ex
    if len(value) > MAX_TITLE_RULES_LENGTH:
        raise ProfileError(
            f"в профиле {label} rules названия должны быть не длиннее "
            f"{MAX_TITLE_RULES_LENGTH} символов"
        )
    return value


def _read_hashtags(raw: object, label: str) -> tuple[str, ...]:
    """Validate hashtags, keeping ``#`` and dropping casefold duplicates."""
    if not isinstance(raw, list):
        raise ProfileError(f"в профиле {label} hashtags должен быть списком")
    if len(raw) > _MAX_HASHTAGS:
        raise ProfileError(f"в профиле {label} hashtags должен содержать не больше {_MAX_HASHTAGS}")
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = _read_hashtag(item, label)
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tuple(tags)


def _read_hashtag(raw: object, label: str) -> str:
    """Return one hashtag in its stored ``#tag`` form."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {label} hashtag должен быть строкой")
    value = raw.strip()
    body = value[1:] if value.startswith("#") else value
    if _HASHTAG_RE.fullmatch(body) is None:
        raise ProfileError(f"в профиле {label} недопустимый hashtag: {raw!r}")
    return f"#{body}"


__all__ = [
    "ContentIdConfig",
    "has_recipe_variants",
    "profile_declares_recipe",
    "read_profile_checks",
    "read_profile_content_id",
    "read_profile_delivery",
    "read_profile_engine_profile",
    "read_profile_identity",
    "read_profile_language",
    "read_profile_method",
    "read_profile_niche",
    "read_profile_pipeline",
    "read_profile_positive_int",
    "read_profile_summary",
    "read_profile_theme",
    "read_profile_title",
    "read_profile_type",
    "reject_legacy_profile_keys",
    "reject_uniq_generator_keys",
]
