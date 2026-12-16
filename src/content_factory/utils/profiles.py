"""Validation of profile fields shared by the registry and the generator."""

from __future__ import annotations

import math
import os
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import LANGUAGE_CODE_RE, NICHE_CODE_RE
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import CRITERIA
from content_factory.schemas.profiles.checks import (
    CHECK_KINDS,
    CHECK_STAGES,
    DETERMINISTIC_IDS,
    MANDATORY_DETERMINISTIC_IDS,
    ProfileCheck,
)
from content_factory.schemas.profiles.delivery import (
    MAX_TITLE_LENGTH,
    MAX_TITLE_RULES_LENGTH,
    DeliveryInfo,
    TitleConfig,
    TitleMode,
)
from content_factory.schemas.profiles.registry import (
    ContentIdConfig,
    PipelineBlock,
    ProductionMethod,
    ProfileIdentity,
    ProfileType,
)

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


_CHECK_KEYS = frozenset(
    {
        "id",
        "kind",
        "enabled",
        "stage",
        "params",
        "thresholds",
        "prompt",
        "questions",
        "rubric",
        "criteria",
        "floors",
        "pass_score",
        "model",
        "frames",
        "attempts",
        "timeout",
        "timeout_seconds",
        "name",
        "description",
    }
)
_CHECK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_CHECK_ENGINE_KEYS = frozenset(
    {"effects", "filter_graph", "opacity", "ranges", "recipe_version", "seed"}
)
_CHECK_FILE_SUFFIXES = frozenset({".txt", ".md", ".yaml", ".yml", ".json", ".prompt", ".rubric"})
_CHECK_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S{6,}"),
)
_SECRET_ENV_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def read_profile_checks(
    data: Mapping[str, Any],
    label: str,
    *,
    directory: Path | None = None,
) -> tuple[ProfileCheck, ...]:
    """Read and validate the optional top-level ``checks`` block.

    Every entry is validated before a profile is loaded or indexed: identifiers
    are unique, kinds and stages are known, thresholds stay in ``0..1`` and
    prompt paths stay relative to the profile directory without symlinks.

    Args:
        data: Parsed ``profile.yaml``.
        label: Profile id used in error messages.
        directory: Profile directory used to resolve relative prompt files.

    Returns:
        Immutable checks in declaration order.

    Raises:
        ProfileError: The block is malformed, repeats an id, names an unknown
            kind, stage or deterministic id, disables a mandatory base check,
            has an invalid threshold, floor or pass score, or points to an
            unsafe or missing prompt file.
    """
    raw = data.get("checks")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ProfileError(f"в профиле {label} checks должен быть списком")
    seen: set[str] = set()
    checks: list[ProfileCheck] = []
    for index, item in enumerate(raw, start=1):
        checks.append(
            _read_profile_check(
                item,
                index,
                label,
                directory=directory,
                seen=seen,
            )
        )
    return tuple(checks)


def _read_profile_check(
    item: object,
    index: int,
    label: str,
    *,
    directory: Path | None,
    seen: set[str],
) -> ProfileCheck:
    """Validate one entry of the ``checks`` list."""
    if not isinstance(item, Mapping):
        raise ProfileError(f"проверка checks[{index}] в профиле {label} должна быть словарём")
    found = sorted(str(key) for key in item if str(key) not in _CHECK_KEYS)
    if found:
        raise ProfileError(f"неизвестные ключи проверки checks[{index}]: {', '.join(found)}")
    _reject_check_engine_keys(item, label, f"checks[{index}]")
    check_id = item.get("id")
    if not isinstance(check_id, str) or not _CHECK_ID_RE.fullmatch(check_id.strip()):
        raise ProfileError(
            f"некорректный id проверки checks[{index}] в профиле {label}: {item.get('id')!r}"
        )
    check_id = check_id.strip()
    if check_id in seen:
        raise ProfileError(f"повтор id проверки {check_id} в профиле {label}")
    seen.add(check_id)
    kind = item.get("kind")
    if not isinstance(kind, str) or kind.strip() not in CHECK_KINDS:
        allowed = ", ".join(CHECK_KINDS)
        raise ProfileError(
            f"неизвестный kind проверки {check_id} в профиле {label}: {kind!r}; допустимы {allowed}"
        )
    kind = kind.strip()
    stage = item.get("stage")
    if not isinstance(stage, str) or stage.strip() not in CHECK_STAGES:
        allowed = ", ".join(CHECK_STAGES)
        raise ProfileError(
            f"неизвестный этап проверки {check_id} в профиле {label}: "
            f"{stage!r}; допустимы {allowed}"
        )
    stage = stage.strip()
    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: enabled должен быть true или false"
        )
    if kind == "deterministic":
        if check_id not in DETERMINISTIC_IDS:
            known = ", ".join(sorted(DETERMINISTIC_IDS))
            raise ProfileError(
                f"неизвестная детерминированная проверка {check_id} "
                f"в профиле {label}: допустимы {known}"
            )
        if check_id in MANDATORY_DETERMINISTIC_IDS and not enabled:
            raise ProfileError(
                f"обязательную проверку {check_id} в профиле {label} нельзя отключить"
            )
    params = _check_mapping(item.get("params"), check_id, label, "params")
    _validate_check_params(params, check_id, label)
    thresholds = _check_thresholds(item.get("thresholds"), check_id, label)
    prompt, prompt_link, _ = _check_text(item.get("prompt"), check_id, label, "prompt", directory)
    rubric, rubric_link, _ = _check_text(item.get("rubric"), check_id, label, "rubric", directory)
    questions, questions_link = _check_questions(item.get("questions"), check_id, label, directory)
    criteria, criteria_prompts = _check_criteria(item.get("criteria"), check_id, label, directory)
    floors = _check_floors(item.get("floors"), check_id, label, params)
    pass_score = _check_pass_score(item.get("pass_score"), check_id, label, params)
    model = _check_model(item.get("model", params.get("model")), check_id, label)
    frames = _check_optional_int(item.get("frames"), check_id, label, "frames", 1, 48)
    attempts = _check_optional_int(item.get("attempts"), check_id, label, "attempts", 1, 10)
    timeout = _check_optional_timeout(
        item.get("timeout_seconds", item.get("timeout")),
        check_id,
        label,
    )
    effective_criteria = criteria or (CRITERIA if kind == "llm" else ())
    if ceilings := sorted(set(floors) - set(effective_criteria)):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: floors заданы для неизвестных критериев "
            f"{', '.join(ceilings)}"
        )
    return ProfileCheck(
        id=check_id,
        kind=kind,
        enabled=enabled,
        stage=stage,
        params=dict(params),
        thresholds=thresholds,
        prompt=prompt,
        prompt_link=prompt_link,
        questions=questions,
        questions_link=questions_link,
        rubric=rubric,
        rubric_link=rubric_link,
        criteria=criteria,
        criteria_prompts=criteria_prompts,
        floors=floors,
        pass_score=pass_score,
        model=model,
        frames=frames,
        attempts=attempts,
        timeout_seconds=timeout,
        name=_optional_check_text(item.get("name"), check_id, label, "name"),
        description=_optional_check_text(item.get("description"), check_id, label, "description"),
    )


def _reject_check_engine_keys(item: object, label: str, place: str) -> None:
    """Reject keys owned by the external uniq engine inside a check entry."""
    if isinstance(item, Mapping):
        found = sorted(str(key) for key in item if str(key) in _CHECK_ENGINE_KEYS)
        if found:
            raise ProfileError(
                f"в {place} профиля {label} запрещены ключи движка uniq: {', '.join(found)}"
            )
        for value in item.values():
            _reject_check_engine_keys(value, label, place)
    elif isinstance(item, list):
        for value in item:
            _reject_check_engine_keys(value, label, place)


def _check_mapping(
    value: object,
    check_id: str,
    label: str,
    field: str,
) -> Mapping[str, Any]:
    """Read an optional string-keyed mapping of a check."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ProfileError(f"проверка {check_id} в профиле {label}: {field} должен быть словарём")
    result: dict[str, Any] = {}
    for key, item in value.items():
        name = str(key).strip()
        if not name:
            raise ProfileError(f"проверка {check_id} в профиле {label}: пустой ключ в {field}")
        result[name] = item
    return result


def _validate_check_params(params: Mapping[str, object], check_id: str, label: str) -> None:
    """Validate the known typed parameters of a check."""
    if "frames" in params:
        _check_optional_int(params["frames"], check_id, label, "params.frames", 1, 48)
    if "attempts" in params:
        _check_optional_int(params["attempts"], check_id, label, "params.attempts", 1, 10)
    for key in ("timeout_seconds", "timeout"):
        if key in params:
            _check_optional_timeout(params[key], check_id, label)
    if "model" in params:
        _check_model(params["model"], check_id, label)
    if "state" in params and (not isinstance(params["state"], str) or not params["state"].strip()):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: params.state должен быть непустой строкой"
        )
    if "state" in params:
        _reject_check_secret(str(params["state"]), check_id, label, "params.state")


def _check_thresholds(value: object, check_id: str, label: str) -> Mapping[str, float]:
    """Validate a mapping of question thresholds in the closed range 0..1."""
    raw = _check_mapping(value, check_id, label, "thresholds")
    result: dict[str, float] = {}
    for name, item in raw.items():
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: порог thresholds.{name} должен быть 0..1"
            )
        number = float(item)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: порог thresholds.{name} должен быть 0..1"
            )
        result[name] = number
    return result


def _reject_check_secret(value: str, check_id: str, label: str, field: str) -> None:
    """Reject obvious credentials in check text before they reach the API or logs."""
    stripped = value.strip()
    if any(pattern.search(stripped) for pattern in _CHECK_SECRET_PATTERNS):
        raise ProfileError(f"проверка {check_id} в профиле {label}: {field} содержит секрет")
    for name, secret in os.environ.items():
        if (
            len(secret) >= 8
            and secret in stripped
            and any(part in name.upper() for part in _SECRET_ENV_PARTS)
        ):
            raise ProfileError(f"проверка {check_id} в профиле {label}: {field} содержит секрет")


def _check_text(
    value: object,
    check_id: str,
    label: str,
    field: str,
    directory: Path | None,
) -> tuple[str | None, str | None, bool]:
    """Resolve an inline text or a relative file of one check field."""
    if value is None:
        return None, None, False
    if not isinstance(value, str):
        raise ProfileError(f"проверка {check_id} в профиле {label}: {field} должен быть строкой")
    if not value.strip():
        raise ProfileError(f"проверка {check_id} в профиле {label}: {field} не может быть пустым")
    if "\x00" in value:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} содержит недопустимые символы"
        )
    if not _looks_like_check_file(value):
        _reject_check_secret(value, check_id, label, field)
        return value.strip(), f"profile.yaml#checks.{check_id}.{field}", False
    relative = _safe_relative_path(value, check_id, label, field)
    if directory is None:
        return value.strip(), relative.as_posix(), True
    path = _resolve_check_file(directory, relative, check_id, label, field)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: не удалось прочитать {field} {path.name}: {ex}"
        ) from ex
    if not text.strip():
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: пустой файл {field} {path.name}"
        )
    _reject_check_secret(text, check_id, label, f"{field} {path.name}")
    return text.strip(), relative.as_posix(), True


def _looks_like_check_file(value: str) -> bool:
    """Return whether a check string names a relative file rather than inline text."""
    if "\n" in value or "\r" in value:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    path = Path(stripped)
    if path.is_absolute() or ".." in path.parts:
        return True
    if "/" in stripped or "\\" in stripped:
        return True
    return path.suffix.lower() in _CHECK_FILE_SUFFIXES


def _safe_relative_path(value: str, check_id: str, label: str, field: str) -> Path:
    """Validate the lexical shape of a relative check prompt path."""
    name = value.strip()
    if "\x00" in name:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} содержит недопустимые символы"
        )
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} должен быть "
            f"внутри каталога профиля: {name}"
        )
    if not relative.parts:
        raise ProfileError(f"проверка {check_id} в профиле {label}: пустой путь {field}")
    return relative


def _resolve_check_file(
    directory: Path,
    relative: Path,
    check_id: str,
    label: str,
    field: str,
) -> Path:
    """Resolve a check file, rejecting missing files and any symlink inside the profile."""
    current = directory
    for part in relative.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: {field} не может быть "
                f"символической ссылкой: {relative.as_posix()}"
            )
    root = directory.resolve()
    try:
        resolved = current.resolve()
    except (OSError, RuntimeError) as ex:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: не удалось разрешить {field}: {ex}"
        ) from ex
    if not resolved.is_relative_to(root):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} выходит за каталог "
            f"профиля: {relative.as_posix()}"
        )
    if not current.is_file():
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: нет файла {field} {relative.as_posix()}"
        )
    return resolved


def _check_questions(
    value: object,
    check_id: str,
    label: str,
    directory: Path | None,
) -> tuple[Mapping[str, str], str | None]:
    """Resolve questions from an inline mapping or a relative YAML/JSON file."""
    if value is None:
        return {}, None
    link: str | None = None
    raw: object = value
    if isinstance(value, str):
        text, link, from_file = _check_text(value, check_id, label, "questions", directory)
        if from_file:
            try:
                raw = yaml.safe_load(text or "")
            except yaml.YAMLError as ex:
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: битый YAML вопросов: {ex}"
                ) from ex
        else:
            try:
                parsed = yaml.safe_load(text or "")
            except yaml.YAMLError as ex:
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: битые вопросы: {ex}"
                ) from ex
            raw = parsed if isinstance(parsed, Mapping) else None
    if not isinstance(raw, Mapping):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: questions должен быть "
            f"словарём вопрос → инструкция"
        )
    questions: dict[str, str] = {}
    for key, item in raw.items():
        name = str(key).strip()
        if not name:
            raise ProfileError(f"проверка {check_id} в профиле {label}: пустой вопрос")
        if not isinstance(item, str) or not item.strip():
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: вопрос {name} должен быть непустой строкой"
            )
        _reject_check_secret(item, check_id, label, f"questions.{name}")
        _reject_check_secret(name, check_id, label, "questions")
        questions[name] = item.strip()
    if not questions:
        raise ProfileError(f"проверка {check_id} в профиле {label}: questions пуст")
    return questions, link


def _check_criteria(
    value: object,
    check_id: str,
    label: str,
    directory: Path | None,
) -> tuple[tuple[str, ...], Mapping[str, str]]:
    """Resolve the criteria names and optional descriptions of an LLM check."""
    if value is None:
        return (), {}
    raw: object = value
    prompts: dict[str, str] = {}
    if isinstance(value, str):
        text, _, from_file = _check_text(value, check_id, label, "criteria", directory)
        if from_file:
            try:
                raw = yaml.safe_load(text or "")
            except yaml.YAMLError as ex:
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: битые criteria: {ex}"
                ) from ex
        else:
            lines = [part.strip() for part in re.split(r"[,;\n]", text or "") if part.strip()]
            parsed: dict[str, str] = {}
            for line in lines:
                name, sep, description = line.partition(":")
                clean = name.strip()
                if not clean:
                    continue
                parsed[clean] = description.strip() if sep else ""
            raw = parsed
    names: list[str] = []
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            name = str(key).strip()
            if not name:
                raise ProfileError(f"проверка {check_id} в профиле {label}: пустой критерий")
            if not isinstance(item, str):
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: критерий {name} должен быть строкой"
                )
            _reject_check_secret(name, check_id, label, "criteria")
            if item.strip():
                _reject_check_secret(item, check_id, label, f"criteria.{name}")
                prompts[name] = item.strip()
            names.append(name)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: критерий должен быть непустой строкой"
                )
            _reject_check_secret(item, check_id, label, "criteria")
            names.append(item.strip())
    else:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: criteria должен быть списком или словарём"
        )
    if not names:
        raise ProfileError(f"проверка {check_id} в профиле {label}: criteria пуст")
    if len(names) != len(set(names)):
        raise ProfileError(f"проверка {check_id} в профиле {label}: повтор критерия")
    return tuple(names), prompts


def _check_floors(
    value: object,
    check_id: str,
    label: str,
    params: Mapping[str, object],
) -> Mapping[str, int]:
    """Validate per-criterion floors in the closed range 0..10."""
    raw = value if value is not None else params.get("floors")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ProfileError(f"проверка {check_id} в профиле {label}: floors должен быть словарём")
    floors: dict[str, int] = {}
    for key, item in raw.items():
        name = str(key).strip()
        if not name:
            raise ProfileError(f"проверка {check_id} в профиле {label}: пустой критерий floors")
        if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 10:
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: floors.{name} должен быть целым 0..10"
            )
        floors[name] = item
    return floors


def _check_pass_score(
    value: object,
    check_id: str,
    label: str,
    params: Mapping[str, object],
) -> int | None:
    """Validate the optional LLM pass score."""
    raw = value if value is not None else params.get("pass_score")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 100:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: pass_score должен быть целым 0..100"
        )
    return raw


def _check_model(value: object, check_id: str, label: str) -> str | None:
    """Validate the optional model override of a check."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: model должен быть непустой строкой"
        )
    return value.strip()


def _check_optional_int(
    value: object,
    check_id: str,
    label: str,
    field: str,
    low: int,
    high: int,
) -> int | None:
    """Validate an optional bounded integer field."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} должен быть целым {low}..{high}"
        )
    return value


def _check_optional_timeout(value: object, check_id: str, label: str) -> float | None:
    """Validate an optional positive timeout."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: timeout должен быть положительным числом"
        )
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: timeout должен быть положительным числом"
        )
    return number


def _optional_check_text(value: object, check_id: str, label: str, field: str) -> str | None:
    """Read an optional non-blank display string of a check."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} должен быть непустой строкой"
        )
    _reject_check_secret(value, check_id, label, field)
    return value.strip()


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
    "read_profile_checks",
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
    "reject_uniq_generator_keys",
]
