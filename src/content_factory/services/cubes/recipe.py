"""Loading, validation and dry-run planning of ``recipe.variants``."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import CubeError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import CubePassport, WorkType
from content_factory.schemas.cubes.recipe import PlannedStep, RecipePlan, RecipeStep, RecipeVariant
from content_factory.schemas.steps.settings import MAX_STEP_ID_LENGTH, STEP_ID_RE
from content_factory.services.cubes.registry import CubeRegistry, default_registry

_VARIANT_KEYS = frozenset({"type", "steps"})
_STEP_KEYS = frozenset({"id", "cube", "inputs", "config"})
_STEP_MARKER_KEYS = frozenset({"$step", "output"})
_CONTENT_TYPES = frozenset({"photo", "video"})


@dataclass(frozen=True, slots=True)
class _RawStep:
    """One structurally checked step before markers are resolved."""

    id: str
    cube: str
    inputs: Mapping[str, Any]
    config: Mapping[str, Any]
    index: int


@dataclass(frozen=True, slots=True)
class _RawVariant:
    """One structurally checked variant before cube lookup and resolution."""

    id: str
    type: ContentType
    steps: tuple[_RawStep, ...]
    step_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class _ResolveScope:
    """Lookup state shared while resolving markers of one step."""

    label: str
    profile_dir: Path
    root: Path
    prior_ids: set[str]
    step_id: str
    variant_id: str
    all_ids: Mapping[str, frozenset[str]]


def read_variants(
    data: Mapping[str, Any],
    profile_dir: Path,
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipeVariant, ...]:
    """Read and validate ``recipe.variants`` of one profile.

    The loader never runs a cube: it only resolves passports to check cube
    names and per-step work types. ``$file`` markers are replaced by JSON
    files inside *profile_dir*, and ``$step`` markers in step inputs must
    point to an earlier step of the same variant.

    Args:
        data: Parsed ``profile.yaml``.
        profile_dir: Directory of the profile, the root for ``$file`` paths.
        cubes: Cube registry to consult; the process registry when omitted.

    Returns:
        Validated variants in declaration order with steps in YAML order, or
        an empty tuple when ``recipe.variants`` is absent.

    Raises:
        ProfileError: The recipe block, a variant, a step, a cube reference,
            a ``$file`` marker or a ``$step`` marker violates the contract.
    """
    raw_variants = _read_variants_block(data)
    if raw_variants is None:
        return ()
    raw = _read_raw_variants(raw_variants)
    root = profile_dir.resolve()
    registry = cubes if cubes is not None else default_registry()
    all_ids = {variant.id: variant.step_ids for variant in raw}
    passports: dict[str, CubePassport] = {}
    step_work_types: dict[str, WorkType] = {}
    variants = [
        _resolve_variant(
            variant,
            registry=registry,
            profile_dir=profile_dir,
            root=root,
            all_ids=all_ids,
            passports=passports,
            step_work_types=step_work_types,
        )
        for variant in raw
    ]
    _validate_variant_audio_inputs(variants, data, profile_dir)
    return tuple(variants)


def _collect_audio_inputs(
    variant: Any,
) -> tuple[bool, bool, list[tuple[Any, str, object]]]:
    """Collect audio expectations of a variant and its explicit audio inputs."""
    needs_audio = False
    external_audio = False
    explicit_inputs: list[tuple[Any, str, object]] = []
    for step in variant.steps:
        cube = getattr(step, "cube", None)
        config = getattr(step, "config", {})
        if not isinstance(config, Mapping):
            continue
        if cube == "check":
            video = config.get("video")
            if isinstance(video, Mapping) and video.get("audio") == "required":
                needs_audio = True
        if cube == "overlay":
            if config.get("audio_tracks") is not None:
                needs_audio = True
            audio = config.get("audio")
            music_mode = isinstance(audio, Mapping) and audio.get("mode") == "music"
            name = config.get("audio_input")
            if music_mode and not name and config.get("audio_tracks") is None:
                needs_audio = True
                continue
            if name:
                inputs = getattr(step, "inputs", {})
                raw = inputs.get(name) if isinstance(inputs, Mapping) else None
                if isinstance(raw, Mapping):
                    needs_audio = True
                    external_audio = True
                    continue
                explicit_inputs.append((step, name, raw))
                needs_audio = True
    return needs_audio, external_audio, explicit_inputs


def _collect_audio_track_steps(variant: Any) -> list[tuple[Any, object]]:
    """Collect overlay steps that declare a profile track list."""
    steps: list[tuple[Any, object]] = []
    for step in variant.steps:
        if getattr(step, "cube", None) != "overlay":
            continue
        config = getattr(step, "config", {})
        if isinstance(config, Mapping) and "audio_tracks" in config:
            steps.append((step, config["audio_tracks"]))
    return steps


def _resolve_audio_track(raw: str, profile_dir: Path, audio_dir: str) -> Path:
    """Resolve one track name against the profile root and its audio directory."""
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.resolve()
    direct = (profile_dir / candidate).resolve()
    if direct.is_file():
        return direct
    return (profile_dir / audio_dir / candidate).resolve()


def _canonicalize_audio_tracks(
    variant: Any,
    track_steps: list[tuple[Any, object]],
    profile_dir: Path,
    base: Path,
    data: Mapping[str, Any],
) -> None:
    """Validate declared track lists and replace them with absolute paths."""
    audio_dir = str(data.get("audio_dir") or "audio")
    changed: dict[int, Any] = {}
    for step, raw in track_steps:
        if not isinstance(raw, list | tuple) or not raw:
            raise ProfileError(f"вариант {variant.id}: audio_tracks должен быть непустым списком")
        resolved: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
                raise ProfileError(f"вариант {variant.id}: audio_tracks содержит не путь трека")
            path = _resolve_audio_track(entry.strip(), profile_dir, audio_dir)
            try:
                path.relative_to(base)
            except ValueError as exc:
                raise ProfileError(f"вариант {variant.id}: аудио вне каталога профиля") from exc
            if path.suffix.lower() not in {".mp3", ".wav"} or not path.is_file():
                raise ProfileError(f"вариант {variant.id}: нет аудиодорожки {entry.strip()}")
            resolved.append(str(path))
        changed[id(step)] = replace(step, config={**step.config, "audio_tracks": resolved})
    steps = tuple(changed.get(id(step), step) for step in variant.steps)
    object.__setattr__(variant, "steps", steps)


def _canonicalize_audio_inputs(
    variant: Any,
    explicit_inputs: list[tuple[Any, str, object]],
    profile_dir: Path,
    base: Path,
) -> None:
    """Validate explicit audio paths and replace them with absolute paths."""
    changed: dict[int, Any] = {}
    for step, name, raw in explicit_inputs:
        if not isinstance(raw, str) or not raw:
            raise ProfileError(f"вариант {variant.id}: не задан путь аудиодорожки")
        path = (profile_dir / raw).resolve()
        try:
            path.relative_to(base)
        except ValueError as exc:
            raise ProfileError(f"вариант {variant.id}: аудио вне каталога профиля") from exc
        if path.suffix.lower() not in {".mp3", ".wav"} or not path.is_file():
            raise ProfileError(f"вариант {variant.id}: нет аудиодорожки {raw}")
        changed[id(step)] = replace(step, inputs={**step.inputs, name: str(path)})
    steps = tuple(changed.get(id(step), step) for step in variant.steps)
    object.__setattr__(variant, "steps", steps)


def _require_audio_dir(
    variant: Any,
    data: Mapping[str, Any],
    profile_dir: Path,
) -> None:
    """Require an mp3/wav track in the configured audio directory."""
    audio_dir = str(data.get("audio_dir") or "audio")
    folder = profile_dir / audio_dir
    tracks = (
        [
            item
            for item in sorted(folder.iterdir())
            if item.is_file() and item.suffix.lower() in {".mp3", ".wav"}
        ]
        if folder.is_dir()
        else []
    )
    if not tracks:
        raise ProfileError(f"вариант {variant.id}: нет аудиодорожки в {audio_dir} (.mp3/.wav)")


def _validate_variant_audio_inputs(
    variants: list[Any],
    data: Mapping[str, Any],
    profile_dir: Path,
) -> None:
    """Validate audio inputs and canonicalize relative tracks to absolute paths."""
    base = profile_dir.resolve()
    for variant in variants:
        needs_audio, external_audio, explicit_inputs = _collect_audio_inputs(variant)
        track_steps = _collect_audio_track_steps(variant)
        if track_steps:
            if explicit_inputs or external_audio:
                raise ProfileError(
                    f"вариант {variant.id}: audio_tracks нельзя сочетать с audio_input"
                )
            _canonicalize_audio_tracks(variant, track_steps, profile_dir, base, data)
        if not needs_audio:
            continue
        if explicit_inputs:
            _canonicalize_audio_inputs(variant, explicit_inputs, profile_dir, base)
            continue
        if track_steps or external_audio:
            continue
        _require_audio_dir(variant, data, profile_dir)


def _read_variants_block(data: Mapping[str, Any]) -> Mapping[Any, Any] | None:
    """Validate the recipe wrapper and return ``recipe.variants`` or ``None``."""
    if "recipe" not in data:
        return None
    raw_recipe = data["recipe"]
    if not isinstance(raw_recipe, Mapping):
        raise ProfileError("recipe в профиле должен быть словарём")
    if "variants" not in raw_recipe:
        return None
    raw_variants = raw_recipe["variants"]
    if not isinstance(raw_variants, Mapping) or not raw_variants:
        raise ProfileError("recipe.variants должен быть непустым словарём")
    if "production" in data:
        raise ProfileError("в профиле нельзя одновременно задавать production и recipe.variants")
    return raw_variants


def _resolve_variant(
    variant: _RawVariant,
    *,
    registry: CubeRegistry,
    profile_dir: Path,
    root: Path,
    all_ids: Mapping[str, frozenset[str]],
    passports: dict[str, CubePassport],
    step_work_types: dict[str, WorkType],
) -> RecipeVariant:
    """Resolve markers and produce one validated variant."""
    prior: set[str] = set()
    steps: list[RecipeStep] = []
    for step in variant.steps:
        label = f"шаг {step.index} ({step.id!r}) варианта {variant.id!r}"
        passport = _passport(registry, step.cube, label, passports)
        _check_step_work_type(step.id, passport, step_work_types, label)
        scope = _ResolveScope(
            label=label,
            profile_dir=profile_dir,
            root=root,
            prior_ids=prior,
            step_id=step.id,
            variant_id=variant.id,
            all_ids=all_ids,
        )
        inputs = _resolve_node(step.inputs, scope=scope, allow_step=True, stack=())
        config = _resolve_node(step.config, scope=scope, allow_step=False, stack=())
        if not isinstance(inputs, Mapping) or not isinstance(config, Mapping):
            raise ProfileError(f"{label}: inputs и config должны остаться словарями")
        steps.append(
            RecipeStep(id=step.id, cube=step.cube, inputs=dict(inputs), config=dict(config))
        )
        prior.add(step.id)
    return RecipeVariant(id=variant.id, type=variant.type, steps=tuple(steps))


def _check_step_work_type(
    step_id: str,
    passport: CubePassport,
    cache: dict[str, WorkType],
    label: str,
) -> None:
    """Reject a step id reused across variants with a different work type."""
    previous = cache.get(step_id)
    if previous is not None and previous != passport.work_type:
        raise ProfileError(
            f"{label}: work_type кубика {passport.work_type.value!r} "
            f"не совпадает с work_type {previous.value!r} шага с тем же id "
            "в другом варианте"
        )
    cache[step_id] = passport.work_type


def plan_variants(
    variants: Sequence[RecipeVariant],
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipePlan, ...]:
    """Build the ordered dry-run plan of *variants* without running cubes.

    Args:
        variants: Validated recipe variants in declaration order.
        cubes: Cube registry to consult; the process registry when omitted.

    Returns:
        One plan per variant with the passport work type of every step.

    Raises:
        ProfileError: A step names an unknown cube.
    """
    registry = cubes if cubes is not None else default_registry()
    passports: dict[str, CubePassport] = {}
    work_types: dict[str, WorkType] = {}
    plans: list[RecipePlan] = []
    for variant in variants:
        planned: list[PlannedStep] = []
        for step in variant.steps:
            label = f"шаг {step.id!r} варианта {variant.id!r}"
            passport = _passport(registry, step.cube, label, passports)
            _check_step_work_type(step.id, passport, work_types, label)
            planned.append(
                PlannedStep(
                    id=step.id,
                    cube=step.cube,
                    work_type=passport.work_type,
                    inputs=step.inputs,
                    config=step.config,
                )
            )
        plans.append(RecipePlan(variant_id=variant.id, type=variant.type, steps=tuple(planned)))
    return tuple(plans)


def dry_run_recipe(
    variants: Sequence[RecipeVariant],
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipePlan, ...]:
    """Alias of :func:`plan_variants` for callers of the dry-run plan."""
    return plan_variants(variants, cubes=cubes)


def _read_raw_variants(raw_variants: Mapping[Any, Any]) -> tuple[_RawVariant, ...]:
    """Check the structure and ids of every variant before marker resolution."""
    variants: list[_RawVariant] = []
    for variant_key, raw_variant in raw_variants.items():
        if not isinstance(variant_key, str) or STEP_ID_RE.fullmatch(variant_key) is None:
            raise ProfileError(
                f"вариант {variant_key!r}: недопустимый id, допустимы [a-z0-9][a-z0-9_-]*"
            )
        variant_id = variant_key
        if not isinstance(raw_variant, Mapping):
            raise ProfileError(f"вариант {variant_id!r}: должен быть словарём")
        extra_variant = sorted(str(key) for key in raw_variant if key not in _VARIANT_KEYS)
        if extra_variant:
            raise ProfileError(f"вариант {variant_id!r}: лишние ключи {', '.join(extra_variant)}")
        if "type" not in raw_variant:
            raise ProfileError(f"вариант {variant_id!r}: нет ключа type")
        raw_type = raw_variant["type"]
        if not isinstance(raw_type, str) or raw_type not in _CONTENT_TYPES:
            raise ProfileError(
                f"вариант {variant_id!r}: type должен быть photo или video, получено {raw_type!r}"
            )
        content_type = ContentType(raw_type)
        if "steps" not in raw_variant:
            raise ProfileError(f"вариант {variant_id!r}: нет ключа steps")
        raw_steps = raw_variant["steps"]
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ProfileError(f"вариант {variant_id!r}: steps должен быть непустым списком")
        steps: list[_RawStep] = []
        seen: set[str] = set()
        for index, raw_step in enumerate(raw_steps, start=1):
            step = _read_raw_step(raw_step, index, variant_id)
            if step.id in seen:
                raise ProfileError(f"вариант {variant_id!r}: повтор id шага {step.id!r}")
            seen.add(step.id)
            steps.append(step)
        variants.append(
            _RawVariant(
                id=variant_id,
                type=content_type,
                steps=tuple(steps),
                step_ids=frozenset(seen),
            )
        )
    return tuple(variants)


def _read_raw_step(raw_step: object, index: int, variant_id: str) -> _RawStep:
    """Validate one step mapping and its safe id and cube name."""
    if not isinstance(raw_step, Mapping):
        raise ProfileError(f"шаг {index} варианта {variant_id!r} должен быть словарём")
    extra = sorted(str(key) for key in raw_step if key not in _STEP_KEYS)
    if extra:
        raise ProfileError(f"шаг {index} варианта {variant_id!r}: лишние ключи {', '.join(extra)}")
    step_id = raw_step.get("id")
    if (
        not isinstance(step_id, str)
        or STEP_ID_RE.fullmatch(step_id) is None
        or len(step_id) > MAX_STEP_ID_LENGTH
    ):
        raise ProfileError(
            f"шаг {index} варианта {variant_id!r}: недопустимый id {step_id!r} "
            f"(не длиннее {MAX_STEP_ID_LENGTH})"
        )
    cube = raw_step.get("cube")
    if not isinstance(cube, str) or STEP_ID_RE.fullmatch(cube) is None:
        raise ProfileError(
            f"шаг {step_id!r} варианта {variant_id!r}: недопустимое имя кубика {cube!r}"
        )
    inputs = raw_step.get("inputs", {})
    if not isinstance(inputs, Mapping):
        raise ProfileError(f"шаг {step_id!r} варианта {variant_id!r}: inputs должен быть словарём")
    config = raw_step.get("config", {})
    if not isinstance(config, Mapping):
        raise ProfileError(f"шаг {step_id!r} варианта {variant_id!r}: config должен быть словарём")
    return _RawStep(id=step_id, cube=cube, inputs=inputs, config=config, index=index)


def _passport(
    registry: CubeRegistry,
    cube: str,
    label: str,
    cache: dict[str, CubePassport],
) -> CubePassport:
    """Resolve a cube from the registry and return its cached passport."""
    cached = cache.get(cube)
    if cached is not None:
        return cached
    try:
        instance = registry.resolve(cube)
        passport = instance.passport
    except CubeError as ex:
        raise ProfileError(f"{label}: неизвестный кубик {cube!r}: {ex}") from ex
    except Exception as ex:
        raise ProfileError(f"{label}: не удалось получить паспорт кубика {cube!r}: {ex}") from ex
    if not isinstance(passport, CubePassport):
        raise ProfileError(f"{label}: кубик {cube!r} вернул некорректный паспорт")
    cache[cube] = passport
    return passport


def _resolve_node(
    value: object,
    *,
    scope: _ResolveScope,
    allow_step: bool,
    stack: tuple[Path, ...],
) -> object:
    """Recursively resolve ``$file`` and validate ``$step`` markers."""
    if isinstance(value, Mapping):
        return _resolve_mapping(value, scope=scope, allow_step=allow_step, stack=stack)
    if isinstance(value, (list, tuple)):
        resolved = [
            _resolve_node(item, scope=scope, allow_step=allow_step, stack=stack) for item in value
        ]
        return tuple(resolved) if isinstance(value, tuple) else resolved
    return value


def _resolve_mapping(
    value: Mapping[Any, Any],
    *,
    scope: _ResolveScope,
    allow_step: bool,
    stack: tuple[Path, ...],
) -> object:
    """Resolve ``$file`` and ``$step`` markers at the top of one mapping."""
    if "$file" in value:
        if set(value.keys()) != {"$file"}:
            raise ProfileError(f"{scope.label}: маркер $file должен содержать ровно один ключ")
        return _resolve_file(value["$file"], scope=scope, allow_step=allow_step, stack=stack)
    if "$step" in value:
        if not allow_step:
            raise ProfileError(f"{scope.label}: $step допустим только в inputs, не в config")
        return _resolve_step(value, scope=scope)
    return {
        key: _resolve_node(item, scope=scope, allow_step=allow_step, stack=stack)
        for key, item in value.items()
    }


def _resolve_file(
    raw_path: object,
    *,
    scope: _ResolveScope,
    allow_step: bool,
    stack: tuple[Path, ...],
) -> object:
    """Read a JSON ``$file`` inside the profile directory and resolve its markers."""
    label = scope.label
    if not isinstance(raw_path, str):
        raise ProfileError(f"{label}: $file должен быть строкой с относительным путём")
    if not raw_path.strip():
        raise ProfileError(f"{label}: $file не может быть пустым")
    relative = Path(raw_path)
    if relative.is_absolute():
        raise ProfileError(f"{label}: $file не может быть абсолютным путём: {raw_path!r}")
    if ".." in relative.parts:
        raise ProfileError(
            f"{label}: $file не может выходить из каталога профиля через '..': {raw_path!r}"
        )
    candidate = scope.profile_dir / relative
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as ex:
        raise ProfileError(f"{label}: не удалось разрешить $file {raw_path!r}: {ex}") from ex
    if not resolved.is_relative_to(scope.root):
        raise ProfileError(f"{label}: $file выходит за каталог профиля: {raw_path!r}")
    if not resolved.exists():
        raise ProfileError(f"{label}: файл $file не найден: {raw_path!r}")
    if not resolved.is_file():
        raise ProfileError(f"{label}: $file указывает на каталог или не файл: {raw_path!r}")
    if resolved in stack:
        raise ProfileError(f"{label}: цикл вложенных $file: {raw_path!r}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError as ex:
        raise ProfileError(f"{label}: файл $file не в UTF-8: {raw_path!r}") from ex
    except OSError as ex:
        raise ProfileError(f"{label}: не удалось прочитать $file {raw_path!r}: {ex}") from ex
    try:
        payload: object = json.loads(text)
    except json.JSONDecodeError as ex:
        raise ProfileError(f"{label}: битый JSON в $file {raw_path!r}: {ex}") from ex
    return _resolve_node(
        payload,
        scope=scope,
        allow_step=allow_step,
        stack=(*stack, resolved),
    )


def _resolve_step(marker: Mapping[Any, Any], *, scope: _ResolveScope) -> dict[str, object]:
    """Validate a ``$step`` marker and keep it as a marker for runtime."""
    label = scope.label
    extra = sorted(str(key) for key in marker if key not in _STEP_MARKER_KEYS)
    if extra:
        raise ProfileError(f"{label}: лишние ключи в маркере $step: {', '.join(extra)}")
    reference = marker.get("$step")
    if not isinstance(reference, str) or STEP_ID_RE.fullmatch(reference) is None:
        raise ProfileError(f"{label}: $step должен ссылаться на id шага: {reference!r}")
    if "output" in marker:
        output = marker["output"]
        if not isinstance(output, str) or not output.strip():
            raise ProfileError(f"{label}: $step.output должен быть непустой строкой")
    if reference == scope.step_id:
        raise ProfileError(f"{label}: $step ссылается на сам шаг {reference!r}")
    if reference not in scope.prior_ids:
        if reference in scope.all_ids[scope.variant_id]:
            raise ProfileError(
                f"{label}: $step {reference!r} ссылается на будущий шаг "
                f"варианта {scope.variant_id!r}"
            )
        if any(
            reference in ids for other, ids in scope.all_ids.items() if other != scope.variant_id
        ):
            raise ProfileError(f"{label}: $step {reference!r} ссылается на шаг другого варианта")
        raise ProfileError(f"{label}: $step {reference!r} ссылается на неизвестный шаг")
    result: dict[str, object] = {"$step": reference}
    if "output" in marker:
        result["output"] = marker["output"]
    return result


__all__ = [
    "dry_run_recipe",
    "plan_variants",
    "read_variants",
]
