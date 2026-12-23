"""Reading and validation of the ``production`` block of a profile recipe.

The registry and the generator share this module: the registry only needs the
producer and content type to know what a profile can produce, while the
generator builds the layers themselves. Both must reject the same broken
recipe, so the check lives next to the producer and QA registries it consults.

A legacy generation video profile without a ``production`` block keeps
:data:`DEFAULT_RECIPE`; programmatic profiles require an explicit non-empty
``production`` block, and ``uniqueization`` profiles must not have one. The
producer allowlist is fixed by the profile type and method pair.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.pipeline import ArtifactKind, Layer, artifact_kind
from content_factory.schemas.profiles.checks import EXECUTABLE_CHECK_STAGES, ProfileCheck
from content_factory.schemas.profiles.recipe import ProfileRecipe
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileIdentity,
    ProfileType,
    content_type_of,
)
from content_factory.services.production import qa, registry
from content_factory.utils.profiles import read_profile_checks, read_profile_identity

_DEFAULT_QA = ("clef", "mp4")
_PHOTO_QA = ("image",)
_VIDEO_ONLY_QA = frozenset({"clef", "mp4"})
_PHOTO_ONLY_QA = frozenset({"image"})

VAST_PRODUCER = "vast"
SCRIPT_PRODUCER = "script"
CARD_PRODUCER = "card"
UNIQ_PRODUCER = "uniq"

_PRODUCERS: Mapping[tuple[ProfileType, ProductionMethod], frozenset[str]] = {
    (ProfileType.SHORTS, ProductionMethod.GENERATION): frozenset({VAST_PRODUCER}),
    (ProfileType.SHORTS, ProductionMethod.PROGRAMMATIC): frozenset({SCRIPT_PRODUCER}),
    (ProfileType.POSTS, ProductionMethod.PROGRAMMATIC): frozenset({CARD_PRODUCER}),
}

# Keys that belong to the uniq engine recipe, not to the CF profile. Keeping
# them out of CF config prevents two sources of truth for effects and seeds.
_ENGINE_KEYS = frozenset(
    {"effects", "filter_graph", "opacity", "params", "ranges", "recipe_version", "seed"}
)

DEFAULT_RECIPE: tuple[Layer, ...] = (
    Layer(
        name=VAST_PRODUCER,
        producer=VAST_PRODUCER,
        inputs=(),
        output=ArtifactKind.VIDEO,
        checks=("clef", "mp4"),
    ),
)
"""Legacy video recipe kept for a generation profile without ``production``."""


def _validate_declared_checks(checks: tuple[ProfileCheck, ...], label: str) -> None:
    """Validate the QA list of ``check_declared`` against the process registry."""
    for check in checks:
        if check.kind != "deterministic" or check.id != "check_declared":
            continue
        raw = check.params.get("checks", check.params.get("qa"))
        if raw is None:
            continue
        if not isinstance(raw, list) or not raw:
            raise ProfileError(
                f"проверка {check.id} в профиле {label}: params.checks должен быть непустым списком"
            )
        seen: set[str] = set()
        for value in raw:
            if not isinstance(value, str) or not value.strip():
                raise ProfileError(
                    f"проверка {check.id} в профиле {label}: "
                    "имя QA-проверки должно быть непустой строкой"
                )
            qa_name = value.strip()
            if qa_name in seen:
                raise ProfileError(
                    f"проверка {check.id} в профиле {label}: повтор QA-проверки {qa_name!r}"
                )
            seen.add(qa_name)
            try:
                declared = qa.resolve(qa_name)
            except ProfileError as ex:
                raise ProfileError(f"проверка {check.id} в профиле {label}: {ex}") from ex
            if declared.stage == qa.QA_FINAL and qa_name != "mp4":
                raise ProfileError(
                    f"проверка {check.id} в профиле {label}: нет обработчика QA-проверки {qa_name}"
                )


def _validate_uniq_llm_checks(
    checks: tuple[ProfileCheck, ...],
    identity: ProfileIdentity,
    label: str,
) -> None:
    """Reject uniq QC LLM checks whose artifact cannot exist at that stage."""
    if identity.method is not ProductionMethod.UNIQUEIZATION:
        return
    has_text = PipelineBlock.TEXT in identity.pipeline
    for check in checks:
        if check.kind != "llm" or check.stage not in EXECUTABLE_CHECK_STAGES:
            continue
        if has_text:
            raise ProfileError(
                f"проверка {check.id} в профиле {label}: LLM-проверка uniq-профиля "
                "с шагом text не выполняется в QC: карточка создаётся после QC, "
                "а vision для такого профиля запрещён"
            )
        if check.artifact not in {None, "video"}:
            raise ProfileError(
                f"проверка {check.id} в профиле {label}: у uniq-профиля без шага text "
                f"нет артефакта {check.artifact}; допустим только artifact=video или пропуск"
            )


def read_recipe(
    data: Mapping[str, Any],
    name: str,
    *,
    directory: Path | None = None,
) -> ProfileRecipe:
    """Validate the identity and the ``production`` block of a profile.

    A ``uniqueization`` profile has no ``production`` block: its copy is made
    by the external engine and the pipeline declares the ``uniq`` block. A
    legacy generation video profile without the block uses
    :data:`DEFAULT_RECIPE`; other methods require a non-empty list. Every step
    is checked against the process registries before a batch is planned: the
    producer is allowed for the type and method pair, it supports the step
    type, and every QA check exists and fits that type. The registry relies on
    the same call, so a broken recipe never reaches either the refill decision
    or the generator.

    Args:
        data: Parsed ``profile.yaml``.
        name: Profile id used in error messages.
        directory: Profile directory used to resolve relative check prompt
            files; absent validates the lexical path rules only.

    Returns:
        The layers in declaration order and the validated identity.

    Raises:
        ProfileError: The identity is invalid, the block is forbidden,
            missing, empty or not a list, a step is not a mapping, repeats a
            producer, names a producer outside the allowlist, mismatches the
            profile content type, or a QA check is unknown, repeated or unfit
            for the step type.
    """
    identity = read_profile_identity(data, name)
    _reject_engine_keys(data, name, "профиля")
    _reject_mixed_recipe(data, name)
    checks = read_profile_checks(data, name, directory=directory)
    _validate_declared_checks(checks, name)
    _validate_uniq_llm_checks(checks, identity, name)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        if "production" in data:
            raise ProfileError(
                f"в uniq-профиле {name} production запрещён: уникализация — отдельный method"
            )
        return ProfileRecipe(layers=(), profile_type=identity.profile_type, method=identity.method)
    allowed_producers = _PRODUCERS.get((identity.profile_type, identity.method))
    if allowed_producers is None:
        raise ProfileError(
            f"в профиле {name} сочетание {identity.profile_type.value}/"
            f"{identity.method.value} не поддержано"
        )
    expected_type = content_type_of(identity.profile_type)
    if "production" not in data:
        if VAST_PRODUCER in allowed_producers and expected_type is ContentType.VIDEO:
            return ProfileRecipe(
                layers=DEFAULT_RECIPE,
                profile_type=identity.profile_type,
                method=identity.method,
            )
        raise ProfileError(f"в профиле {name} production должен быть непустым списком")
    raw = data["production"]
    if not isinstance(raw, list) or not raw:
        raise ProfileError(f"в профиле {name} production должен быть непустым списком")
    allowed_qa = qa.available_checks()
    layers: list[Layer] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        layers.append(
            _read_layer(
                item,
                index,
                name,
                identity,
                allowed_producers,
                expected_type,
                allowed_qa,
                seen,
            )
        )
    return ProfileRecipe(
        layers=tuple(layers), profile_type=identity.profile_type, method=identity.method
    )


def _read_layer(
    item: object,
    index: int,
    name: str,
    identity: ProfileIdentity,
    allowed_producers: frozenset[str],
    expected_type: ContentType,
    allowed_qa: tuple[str, ...],
    seen: set[str],
) -> Layer:
    """Validate one ``production`` step and build its layer.

    Raises:
        ProfileError: The step is not a mapping, repeats the previous one,
            names an engine key, an unknown producer or a producer that does
            not match the profile type, or declares an unfit QA check.
    """
    if not isinstance(item, dict):
        raise ProfileError(f"шаг production {index} в профиле {name} должен быть словарём")
    _reject_engine_keys(item, name, f"шага production {index}")
    producer = str(item.get("producer") or "").strip()
    if not producer:
        raise ProfileError(f"у шага production {index} в профиле {name} нет producer")
    if producer == UNIQ_PRODUCER:
        raise ProfileError(
            f"producer {producer!r} в профиле {name} — независимый шаг: "
            "его нельзя объявлять в production"
        )
    if producer in seen:
        raise ProfileError(f"повтор producer {producer!r} в production профиля {name}")
    if producer not in allowed_producers and not _custom_producer_allowed(producer):
        allowed = ", ".join(sorted(allowed_producers))
        raise ProfileError(
            f"неизвестный producer {producer!r} в профиле {name} для "
            f"{identity.profile_type.value}/{identity.method.value}: допустимы {allowed}"
        )
    engine = _supported_outputs(producer)
    content_type = _content_type(item.get("type"), name, expected_type)
    output = artifact_kind(content_type)
    if output not in engine:
        supported = ", ".join(sorted(kind.value for kind in engine))
        raise ProfileError(
            f"producer {producer!r} в профиле {name} не производит "
            f"type={content_type.value!r}: поддержаны {supported}"
        )
    seen.add(producer)
    return Layer(
        name=producer,
        producer=producer,
        inputs=(),
        output=output,
        checks=_qa_names(item.get("qa"), name, index, allowed_qa, content_type),
    )


_BUILTIN_OUTPUTS: Mapping[str, frozenset[ArtifactKind]] = {
    VAST_PRODUCER: frozenset({ArtifactKind.VIDEO}),
    SCRIPT_PRODUCER: frozenset({ArtifactKind.VIDEO}),
    CARD_PRODUCER: frozenset({ArtifactKind.PHOTO}),
}


def _supported_outputs(producer: str) -> frozenset[ArtifactKind]:
    """Return the output kinds of a builtin or explicitly registered producer."""
    builtin = _BUILTIN_OUTPUTS.get(producer)
    if builtin is not None:
        return builtin
    return registry.resolve(producer).supported_outputs


def _custom_producer_allowed(producer: str) -> bool:
    """Allow a newly registered producer while keeping builtin pairs fixed."""
    builtins = {
        VAST_PRODUCER,
        SCRIPT_PRODUCER,
        CARD_PRODUCER,
        UNIQ_PRODUCER,
    }
    return producer not in builtins and producer in registry.available()


def _reject_mixed_recipe(data: Mapping[str, Any], name: str) -> None:
    """Reject a profile that declares legacy production and recipe variants."""
    if "production" not in data:
        return
    recipe = data.get("recipe")
    if not isinstance(recipe, Mapping):
        return
    variants = recipe.get("variants")
    if isinstance(variants, Mapping) and variants:
        raise ProfileError(
            f"в профиле {name} нельзя одновременно задавать production и recipe.variants"
        )


def _reject_engine_keys(data: Mapping[str, Any], name: str, place: str) -> None:
    """Reject engine-owned recipe keys in CF configuration.

    Raises:
        ProfileError: The mapping holds an effect, seed, range or another key
            that belongs to the external engine recipe.
    """
    found = sorted(_ENGINE_KEYS.intersection(data))
    if found:
        raise ProfileError(f"в {place} профиля {name} есть ключи движка uniq: {', '.join(found)}")


def _content_type(
    raw: object,
    name: str,
    expected: ContentType,
) -> ContentType:
    """Parse a step type and require it to match the profile type.

    Raises:
        ProfileError: The value is unknown or differs from the profile type.
    """
    if raw is None:
        return expected
    try:
        content_type = ContentType(str(raw).strip().lower())
    except ValueError as ex:
        allowed = ", ".join(item.value for item in ContentType)
        raise ProfileError(
            f"неизвестный type {raw!r} в профиле {name}: допустимы {allowed}"
        ) from ex
    if content_type is not expected:
        raise ProfileError(
            f"type {content_type.value!r} в профиле {name} не совпадает с типом профиля "
            f"{expected.value!r}"
        )
    return content_type


def _qa_names(
    raw: object,
    name: str,
    index: int,
    allowed: tuple[str, ...],
    content_type: ContentType,
) -> tuple[str, ...]:
    """Read the ordered QA names of one step, rejecting blanks and repeats."""
    if raw is None:
        return _PHOTO_QA if content_type is ContentType.PHOTO else _DEFAULT_QA
    if not isinstance(raw, list) or not raw:
        raise ProfileError(
            f"qa шага production {index} в профиле {name} должен быть непустым списком"
        )
    names: list[str] = []
    incompatible = _VIDEO_ONLY_QA if content_type is ContentType.PHOTO else _PHOTO_ONLY_QA
    for value in raw:
        qa_name = str(value).strip()
        if not qa_name:
            raise ProfileError(f"пустое имя QA в профиле {name}")
        if qa_name in names:
            raise ProfileError(f"повтор QA {qa_name!r} в профиле {name}")
        if qa_name not in allowed:
            raise ProfileError(
                f"неизвестная QA-проверка {qa_name!r} в профиле {name}: "
                f"допустимы {', '.join(allowed)}"
            )
        if qa_name in incompatible:
            raise ProfileError(
                f"QA {qa_name!r} не подходит для type={content_type.value!r} в профиле {name}"
            )
        names.append(qa_name)
    return tuple(names)


def filter_recipe(
    name: str,
    layers: tuple[Layer, ...],
    selected: ContentType,
) -> tuple[Layer, ...]:
    """Keep the recipe layers of *selected* and reject dangling inputs.

    Args:
        name: Profile id used in error messages.
        directory: Profile directory used to resolve relative check prompt
            files; absent validates the lexical path rules only.
        layers: Recipe layers in execution order.
        selected: Content type the batch should produce.

    Returns:
        The layers that produce *selected*, in their original order.

    Raises:
        ProfileError: The recipe has no layer of that type, or a kept layer
            depends on a layer of another type that the filter would drop.
    """
    kept = tuple(layer for layer in layers if layer.output.value == selected.value)
    if not kept:
        raise ProfileError(f"у профиля {name} нет слоя type={selected.value!r}")
    names = {layer.name for layer in kept}
    for layer in kept:
        for source in layer.inputs:
            if source not in names:
                raise ProfileError(
                    f"у профиля {name} слой {layer.name!r} типа {selected.value!r} "
                    f"зависит от слоя {source!r} другого типа"
                )
    return kept


__all__ = ["DEFAULT_RECIPE", "ProfileRecipe", "filter_recipe", "read_recipe"]
