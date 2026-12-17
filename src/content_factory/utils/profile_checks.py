"""Validation of declarative quality checks of a profile."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.clef import QUESTIONS as DEFAULT_CLEF_QUESTIONS
from content_factory.schemas.generator.jade import CRITERIA
from content_factory.schemas.profiles.checks import (
    CHECK_ARTIFACTS,
    CHECK_KINDS,
    CHECK_STAGES,
    DETERMINISTIC_IDS,
    MANDATORY_DETERMINISTIC_IDS,
    REASONING_EFFORTS,
    ProfileCheck,
)

_CHECK_KEYS = frozenset(
    {
        "id",
        "kind",
        "enabled",
        "stage",
        "params",
        "artifact",
        "thresholds",
        "prompt",
        "questions",
        "rubric",
        "criteria",
        "floors",
        "pass_score",
        "model",
        "reasoning_effort",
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
    _reject_check_secrets_deep(item, f"checks[{index}]", label, "checks")
    check_id, kind, stage, enabled = _read_check_header(item, index, label, seen)
    params = _check_mapping(item.get("params"), check_id, label, "params")
    _validate_check_params(params, check_id, label)
    artifact = _check_artifact(item.get("artifact"), check_id, kind, label)
    fields = _read_check_fields(item, check_id, kind, stage, label, params, directory)
    return ProfileCheck(
        id=check_id,
        kind=kind,
        enabled=enabled,
        stage=stage,
        params=dict(params),
        artifact=artifact,
        **fields,
    )


def _read_check_header(
    item: Mapping[str, object],
    index: int,
    label: str,
    seen: set[str],
) -> tuple[str, str, str, bool]:
    """Validate the identity, kind, stage and enabled flag of one check."""
    found = sorted(str(key) for key in item if str(key) not in _CHECK_KEYS)
    for key in found:
        _reject_check_secret(key, f"checks[{index}]", label, "checks")
    if found:
        raise ProfileError(f"неизвестные ключи проверки checks[{index}]: {', '.join(found)}")
    _reject_check_engine_keys(item, label, f"checks[{index}]")
    check_id = item.get("id")
    if isinstance(check_id, str):
        _reject_check_secret(check_id, f"checks[{index}]", label, "id")
    if not isinstance(check_id, str) or not _CHECK_ID_RE.fullmatch(check_id.strip()):
        raise ProfileError(f"некорректный id проверки checks[{index}] в профиле {label}")
    check_id = check_id.strip()
    if check_id in seen:
        raise ProfileError(f"повтор id проверки {check_id} в профиле {label}")
    seen.add(check_id)
    kind = item.get("kind")
    if isinstance(kind, str):
        _reject_check_secret(kind, check_id, label, "kind")
    if not isinstance(kind, str) or kind.strip() not in CHECK_KINDS:
        allowed = ", ".join(CHECK_KINDS)
        raise ProfileError(
            f"неизвестный kind проверки {check_id} в профиле {label}; допустимы {allowed}"
        )
    kind = kind.strip()
    stage = item.get("stage")
    if isinstance(stage, str):
        _reject_check_secret(stage, check_id, label, "stage")
    if not isinstance(stage, str) or stage.strip() not in CHECK_STAGES:
        allowed = ", ".join(CHECK_STAGES)
        raise ProfileError(
            f"неизвестный этап проверки {check_id} в профиле {label}; допустимы {allowed}"
        )
    stage = stage.strip()
    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: enabled должен быть true или false"
        )
    _validate_deterministic(check_id, kind, enabled, label)
    return check_id, kind, stage, enabled


def _validate_deterministic(check_id: str, kind: str, enabled: bool, label: str) -> None:
    """Check deterministic ids and forbid disabling a mandatory base check."""
    if kind != "deterministic":
        return
    if check_id not in DETERMINISTIC_IDS:
        known = ", ".join(sorted(DETERMINISTIC_IDS))
        raise ProfileError(
            f"неизвестная детерминированная проверка {check_id} "
            f"в профиле {label}: допустимы {known}"
        )
    if check_id in MANDATORY_DETERMINISTIC_IDS and not enabled:
        raise ProfileError(f"обязательную проверку {check_id} в профиле {label} нельзя отключить")


def _read_check_fields(
    item: Mapping[str, object],
    check_id: str,
    kind: str,
    stage: str,
    label: str,
    params: Mapping[str, object],
    directory: Path | None,
) -> dict[str, Any]:
    """Read and validate every payload field of one check entry."""
    fields = _read_check_content(item, check_id, kind, stage, label, params, directory)
    fields.update(
        model=_check_model(item.get("model", params.get("model")), check_id, label),
        reasoning_effort=_check_reasoning_effort(
            item.get("reasoning_effort", params.get("reasoning_effort")),
            check_id,
            label,
        ),
        frames=_check_optional_int(item.get("frames"), check_id, label, "frames", 1, 48),
        attempts=_check_optional_int(item.get("attempts"), check_id, label, "attempts", 1, 10),
        timeout_seconds=_check_optional_timeout(
            item.get("timeout_seconds", item.get("timeout")),
            check_id,
            label,
        ),
        name=_optional_check_text(item.get("name"), check_id, label, "name"),
        description=_optional_check_text(item.get("description"), check_id, label, "description"),
    )
    return fields


def _read_check_content(
    item: Mapping[str, object],
    check_id: str,
    kind: str,
    stage: str,
    label: str,
    params: Mapping[str, object],
    directory: Path | None,
) -> dict[str, Any]:
    """Read the prompt, criteria, floors and score payload of one check."""
    thresholds = _check_thresholds(item.get("thresholds"), check_id, label)
    prompt, prompt_link, _ = _check_text(item.get("prompt"), check_id, label, "prompt", directory)
    rubric, rubric_link, _ = _check_text(item.get("rubric"), check_id, label, "rubric", directory)
    questions, questions_link = _check_questions(item.get("questions"), check_id, label, directory)
    unresolved_questions = directory is None and bool(questions_link) and not questions
    if not unresolved_questions:
        _validate_threshold_questions(kind, check_id, thresholds, questions, label)
    criteria, criteria_prompts, criteria_link = _check_criteria(
        item.get("criteria"), check_id, label, directory
    )
    floors = _check_floors(item.get("floors"), check_id, label, params)
    pass_score = _check_pass_score(item.get("pass_score"), check_id, label, params)
    _validate_check_criteria(
        kind,
        stage,
        criteria,
        criteria_link,
        floors,
        check_id,
        label,
        directory,
    )
    return {
        "thresholds": thresholds,
        "prompt": prompt,
        "prompt_link": prompt_link,
        "questions": questions,
        "questions_link": questions_link,
        "rubric": rubric,
        "rubric_link": rubric_link,
        "criteria": criteria,
        "criteria_link": criteria_link,
        "criteria_prompts": criteria_prompts,
        "floors": floors,
        "pass_score": pass_score,
    }


def _validate_check_criteria(
    kind: str,
    stage: str,
    criteria: tuple[str, ...],
    criteria_link: str | None,
    floors: Mapping[str, int],
    check_id: str,
    label: str,
    directory: Path | None,
) -> None:
    """Reject empty text-check criteria and floors of unknown criteria."""
    unresolved_criteria = directory is None and bool(criteria_link) and not criteria
    if kind == "llm" and stage == "text" and not criteria and not unresolved_criteria:
        raise ProfileError(f"проверка {check_id} в профиле {label}: criteria пуст")
    effective_criteria = criteria or (CRITERIA if kind == "llm" else ())
    if not unresolved_criteria and (ceilings := sorted(set(floors) - set(effective_criteria))):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: floors заданы для неизвестных критериев "
            f"{', '.join(ceilings)}"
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


def _check_artifact(
    value: object,
    check_id: str,
    kind: str,
    label: str,
) -> str | None:
    """Validate the explicit artifact field of an LLM check."""
    if value is None:
        return None
    if kind != "llm":
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: artifact допустим только для llm"
        )
    if not isinstance(value, str) or value.strip() not in CHECK_ARTIFACTS:
        allowed = ", ".join(CHECK_ARTIFACTS)
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: artifact должен быть одним из {allowed}"
        )
    return value.strip()


def _validate_check_params(
    params: Mapping[str, object],
    check_id: str,
    label: str,
) -> None:
    """Validate the known typed parameters of a check."""
    _reject_check_secrets_deep(params, check_id, label, "params")
    if "artifact" in params:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: artifact задаётся полем проверки, а не params"
        )
    if "frames" in params:
        _check_optional_int(params["frames"], check_id, label, "params.frames", 1, 48)
    if "attempts" in params:
        _check_optional_int(params["attempts"], check_id, label, "params.attempts", 1, 10)
    for key in ("timeout_seconds", "timeout"):
        if key in params:
            _check_optional_timeout(params[key], check_id, label)
    if "model" in params:
        _check_model(params["model"], check_id, label)
    if "reasoning_effort" in params:
        _check_reasoning_effort(params["reasoning_effort"], check_id, label)
    if "state" in params and (not isinstance(params["state"], str) or not params["state"].strip()):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: params.state должен быть непустой строкой"
        )
    _validate_expectations(params, check_id, label)


def _validate_expectations(params: Mapping[str, object], check_id: str, label: str) -> None:
    """Validate optional media expectations used by deterministic checks."""
    if "expected_seconds" in params:
        value = params["expected_seconds"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
        ):
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: "
                "params.expected_seconds должен быть положительным числом"
            )
    for key in ("width", "height"):
        if key in params:
            _check_optional_int(params[key], check_id, label, f"params.{key}", 1, 100000)
    for key in ("expect_audio", "audio"):
        if key in params and not isinstance(params[key], bool):
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: params.{key} должен быть true или false"
            )


def _validate_threshold_questions(
    kind: str,
    check_id: str,
    thresholds: Mapping[str, float],
    questions: Mapping[str, str],
    label: str,
) -> None:
    """Reject Clef thresholds whose keys are not in the effective question set."""
    if not thresholds:
        return
    if kind == "clef":
        effective = set(questions) if questions else set(DEFAULT_CLEF_QUESTIONS)
    elif kind == "deterministic" and check_id == "safety":
        effective = set(DEFAULT_CLEF_QUESTIONS)
    else:
        return
    unknown = sorted(set(thresholds) - effective)
    if unknown:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: thresholds заданы для неизвестных "
            f"вопросов {', '.join(unknown)}"
        )


def _reject_check_secrets_deep(
    value: object,
    check_id: str,
    label: str,
    field: str,
) -> None:
    """Reject credentials in every key and string value of a nested check value."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            _reject_check_secret(name, check_id, label, field)
            _reject_check_secrets_deep(item, check_id, label, f"{field}.{name}")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_check_secrets_deep(item, check_id, label, field)
    elif isinstance(value, str):
        _reject_check_secret(value, check_id, label, field)


def _check_thresholds(value: object, check_id: str, label: str) -> Mapping[str, float]:
    """Validate a mapping of question thresholds in the closed range 0..1."""
    raw = _check_mapping(value, check_id, label, "thresholds")
    result: dict[str, float] = {}
    for name, item in raw.items():
        _reject_check_secret(name, check_id, label, "thresholds")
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
    _reject_check_secret(value, check_id, label, field)
    if not _looks_like_check_file(value, directory):
        return value.strip(), f"profile.yaml#checks.{check_id}.{field}", False
    relative = _safe_relative_path(value, check_id, label, field)
    _reject_check_secret(relative.as_posix(), check_id, label, field)
    if directory is None:
        return value.strip(), relative.as_posix(), True
    path = _resolve_check_file(directory, relative, check_id, label, field)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: не удалось прочитать {field}"
        ) from ex
    if not text.strip():
        raise ProfileError(f"проверка {check_id} в профиле {label}: пустой файл {field}")
    _reject_check_secret(text, check_id, label, field)
    return text.strip(), relative.as_posix(), True


def _looks_like_check_file(value: str, directory: Path | None) -> bool:
    """Return whether a check string names a relative file rather than inline text."""
    if "\n" in value or "\r" in value:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    path = Path(stripped)
    if path.is_absolute() or ".." in path.parts:
        return True
    if stripped.startswith(("./", "../", ".\\", "..\\")):
        return True
    if directory is not None and _check_path_entry_exists(directory, path):
        return True
    if any(char.isspace() for char in stripped):
        return False
    return path.suffix.lower() in _CHECK_FILE_SUFFIXES


def _check_path_entry_exists(directory: Path, relative: Path) -> bool:
    """Return whether *relative* names an existing or symlink entry under *directory*."""
    current = directory
    for part in relative.parts:
        if part in ("", "."):
            continue
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return False
    try:
        return current.exists() or current.is_symlink()
    except OSError:
        return False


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
            f"проверка {check_id} в профиле {label}: {field} должен быть внутри каталога профиля"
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
                "символической ссылкой"
            )
    root = directory.resolve()
    try:
        resolved = current.resolve()
    except (OSError, RuntimeError) as ex:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: не удалось разрешить {field}"
        ) from ex
    if not resolved.is_relative_to(root):
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: {field} выходит за каталог профиля"
        )
    if not current.is_file():
        raise ProfileError(f"проверка {check_id} в профиле {label}: нет файла {field}")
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
            if directory is None:
                return {}, link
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
        _reject_check_secret(name, check_id, label, "questions")
        if not isinstance(item, str) or not item.strip():
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: вопрос {name} должен быть непустой строкой"
            )
        _reject_check_secret(item, check_id, label, f"questions.{name}")
        questions[name] = item.strip()
    if not questions:
        raise ProfileError(f"проверка {check_id} в профиле {label}: questions пуст")
    return questions, link


def _check_criteria(
    value: object,
    check_id: str,
    label: str,
    directory: Path | None,
) -> tuple[tuple[str, ...], Mapping[str, str], str | None]:
    """Resolve the criteria names, descriptions and source link of an LLM check."""
    if value is None:
        return (), {}, None
    link: str | None = f"profile.yaml#checks.{check_id}.criteria"
    if isinstance(value, str):
        raw, link = _criteria_from_text(value, check_id, label, directory)
        if raw is None:
            return (), {}, link
    else:
        raw = value
    prompts: dict[str, str] = {}
    names: list[str] = []
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            name = str(key).strip()
            if not name:
                raise ProfileError(f"проверка {check_id} в профиле {label}: пустой критерий")
            _reject_check_secret(name, check_id, label, "criteria")
            if not isinstance(item, str):
                raise ProfileError(
                    f"проверка {check_id} в профиле {label}: критерий {name} должен быть строкой"
                )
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
    return tuple(names), prompts, link


def _criteria_from_text(
    value: str,
    check_id: str,
    label: str,
    directory: Path | None,
) -> tuple[object, str | None]:
    """Load criteria from a relative file or parse inline names and prompts."""
    text, link, from_file = _check_text(value, check_id, label, "criteria", directory)
    if from_file:
        if directory is None:
            return None, link
        try:
            return yaml.safe_load(text or ""), link
        except yaml.YAMLError as ex:
            raise ProfileError(
                f"проверка {check_id} в профиле {label}: битые criteria: {ex}"
            ) from ex
    lines = [part.strip() for part in re.split(r"[,;\n]", text or "") if part.strip()]
    parsed: dict[str, str] = {}
    for line in lines:
        name, sep, description = line.partition(":")
        clean = name.strip()
        if not clean:
            continue
        parsed[clean] = description.strip() if sep else ""
    return parsed, link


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
        _reject_check_secret(name, check_id, label, "floors")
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
    model = value.strip()
    _reject_check_secret(model, check_id, label, "model")
    return model


def _check_reasoning_effort(value: object, check_id: str, label: str) -> str | None:
    """Validate the optional reasoning effort override of a check."""
    if value is None:
        return None
    allowed = ", ".join(REASONING_EFFORTS)
    if not isinstance(value, str) or value.strip() not in REASONING_EFFORTS:
        raise ProfileError(
            f"проверка {check_id} в профиле {label}: "
            f"reasoning_effort должен быть одним из {allowed}"
        )
    effort = value.strip()
    _reject_check_secret(effort, check_id, label, "reasoning_effort")
    return effort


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


__all__ = ["read_profile_checks"]
