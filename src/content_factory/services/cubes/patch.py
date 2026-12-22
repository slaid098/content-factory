"""Pure local cube that patches JSON documents with declarative rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes.prompts import _TemplateError, digest_index, render_template
from content_factory.services.cubes.validation import _is_json_value, validate_unique_items

_SEED_MIN = 1
_SEED_MAX = 2**48 - 1
_PATH_SEGMENT = str | int


class _PatchError(ValueError):
    """A rule cannot be applied to the current document value."""


@dataclass(frozen=True, slots=True)
class _Rule:
    """Validated patch rule ready to apply to an item document."""

    path: tuple[_PATH_SEGMENT, ...]
    op: str
    value: Any = None
    minimum: int = 0
    maximum: int = 0
    step: int = 1
    options: tuple[Any, ...] = ()
    template: str = ""


def _clone_json(value: Any) -> Any:
    """Return a detached copy of a JSON-compatible value."""
    if isinstance(value, Mapping):
        return {key: _clone_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone_json(item) for item in value]
    return value


def _path_segment(raw: object, index: int) -> _PATH_SEGMENT:
    """Validate one list segment of a rule path."""
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    raise CubePermanentError(f"правило {index}: битый сегмент path {raw!r}")


def _path_segments(raw: object, index: int) -> tuple[_PATH_SEGMENT, ...]:
    """Validate the path of rule *index* and return its segments."""
    if isinstance(raw, str):
        segments = raw.split(".")
        if not raw or any(not segment for segment in segments):
            raise CubePermanentError(f"правило {index}: пустой или битый path")
        return tuple(segments)
    if isinstance(raw, list) and raw:
        return tuple(_path_segment(segment, index) for segment in raw)
    raise CubePermanentError(f"правило {index}: path должен быть строкой или списком")


def _require_int(rule: Mapping[str, Any], key: str, index: int) -> int:
    """Read a mandatory integer option of a rule or reject the config."""
    value = rule.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise CubePermanentError(f"правило {index}: {key} должен быть целым")
    return value


def _build_fixed(rule: Mapping[str, Any], path: tuple[_PATH_SEGMENT, ...], index: int) -> _Rule:
    """Validate a fixed-value rule."""
    if "value" not in rule or not _is_json_value(rule["value"]):
        raise CubePermanentError(f"правило {index}: value должен быть JSON-значением")
    return _Rule(path=path, op="fixed", value=rule["value"])


def _build_range(rule: Mapping[str, Any], path: tuple[_PATH_SEGMENT, ...], index: int) -> _Rule:
    """Validate a range rule."""
    minimum = _require_int(rule, "min", index)
    maximum = _require_int(rule, "max", index)
    raw_step = rule.get("step", 1)
    if not isinstance(raw_step, int) or isinstance(raw_step, bool):
        raise CubePermanentError(f"правило {index}: step должен быть целым")
    if raw_step <= 0 or minimum > maximum:
        raise CubePermanentError(f"правило {index}: некорректный диапазон range")
    return _Rule(path=path, op="range", minimum=minimum, maximum=maximum, step=raw_step)


def _build_choice(rule: Mapping[str, Any], path: tuple[_PATH_SEGMENT, ...], index: int) -> _Rule:
    """Validate a choice rule."""
    options = rule.get("options")
    if not isinstance(options, list) or not options:
        raise CubePermanentError(f"правило {index}: options должен быть непустым списком")
    if not all(_is_json_value(option) for option in options):
        raise CubePermanentError(f"правило {index}: options содержит не-JSON значение")
    return _Rule(path=path, op="choice", options=tuple(options))


def _build_template(rule: Mapping[str, Any], path: tuple[_PATH_SEGMENT, ...], index: int) -> _Rule:
    """Validate a template rule."""
    template = rule.get("template")
    if not isinstance(template, str):
        raise CubePermanentError(f"правило {index}: template должен быть строкой")
    return _Rule(path=path, op="template", template=template)


def _build_seed(rule: Mapping[str, Any], path: tuple[_PATH_SEGMENT, ...], index: int) -> _Rule:
    """Validate a seed rule and its 48-bit bounds."""
    minimum = _require_int(rule, "min", index) if "min" in rule else _SEED_MIN
    maximum = _require_int(rule, "max", index) if "max" in rule else _SEED_MAX
    if not _SEED_MIN <= minimum <= maximum <= _SEED_MAX:
        raise CubePermanentError(f"правило {index}: seed вне диапазона")
    return _Rule(path=path, op="seed", minimum=minimum, maximum=maximum)


_BUILDERS = {
    "fixed": _build_fixed,
    "range": _build_range,
    "choice": _build_choice,
    "template": _build_template,
    "seed": _build_seed,
}


def _parse_rules(config: Mapping[str, Any]) -> tuple[_Rule, ...]:
    """Validate every rule of *config* before any item is processed."""
    raw_rules = config.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise CubePermanentError("config кубика patch должен содержать непустой список rules")
    rules: list[_Rule] = []
    for index, raw in enumerate(raw_rules):
        if not isinstance(raw, Mapping):
            raise CubePermanentError(f"правило {index}: должно быть словарём")
        path = _path_segments(raw.get("path"), index)
        op = raw.get("op")
        builder = _BUILDERS.get(op) if isinstance(op, str) else None
        if builder is None:
            raise CubePermanentError(f"правило {index}: неизвестный op {op!r}")
        rules.append(builder(raw, path, index))
    return tuple(rules)


def _list_index(container: list[Any], segment: _PATH_SEGMENT) -> int:
    """Resolve a list index segment and check it stays inside the list."""
    if isinstance(segment, int) and not isinstance(segment, bool):
        index = segment
    elif isinstance(segment, str) and segment.isdigit():
        index = int(segment)
    else:
        raise _PatchError(f"индекс списка должен быть целым: {segment!r}")
    if index < 0 or index >= len(container):
        raise _PatchError(f"индекс списка вне границ: {index}")
    return index


def _step(container: object, segment: _PATH_SEGMENT) -> object:
    """Descend one intermediate path segment or raise a patch error."""
    if isinstance(container, dict):
        if not isinstance(segment, str):
            raise _PatchError(f"ключ mapping должен быть строкой: {segment!r}")
        if segment not in container:
            raise _PatchError(f"нет ключа {segment!r}")
        return container[segment]
    if isinstance(container, list):
        return container[_list_index(container, segment)]
    raise _PatchError("путь проходит по скалярному значению")


def _assign(parent: object, segment: _PATH_SEGMENT, value: Any) -> None:
    """Write *value* at the last path segment of *parent*."""
    if isinstance(parent, dict):
        if not isinstance(segment, str):
            raise _PatchError(f"ключ mapping должен быть строкой: {segment!r}")
        parent[segment] = value
        return
    if isinstance(parent, list):
        parent[_list_index(parent, segment)] = value
        return
    raise _PatchError("путь проходит по скалярному значению")


def _apply_value(document: Any, path: tuple[_PATH_SEGMENT, ...], value: Any) -> None:
    """Apply one value at *path* of the already-cloned *document*."""
    current = document
    for segment in path[:-1]:
        current = _step(current, segment)
    _assign(current, path[-1], value)


def _rule_value(rule: _Rule, item: CubeItem, index: int) -> Any:
    """Compute the deterministic value of *rule* for *item*."""
    if rule.op == "fixed":
        return _clone_json(rule.value)
    if rule.op == "range":
        count = (rule.maximum - rule.minimum) // rule.step + 1
        offset = digest_index(f"{item.key}:{index}:range", count)
        return rule.minimum + offset * rule.step
    if rule.op == "choice":
        offset = digest_index(f"{item.key}:{index}:choice", len(rule.options))
        return _clone_json(rule.options[offset])
    if rule.op == "template":
        return render_template(rule.template, item.inputs, seed=f"{item.key}:{index}")
    count = rule.maximum - rule.minimum + 1
    offset = digest_index(f"{item.key}:{index}:seed", count)
    return rule.minimum + offset


def _resolve_role_paths(rules: tuple[_Rule, ...], roles: Mapping[str, Any]) -> tuple[_Rule, ...]:
    """Replace ``@role`` path segments with node IDs from *roles*."""
    resolved: list[_Rule] = []
    for rule in rules:
        path: list[_PATH_SEGMENT] = []
        for segment in rule.path:
            if isinstance(segment, str) and segment.startswith("@"):
                node = roles.get(segment[1:])
                if not isinstance(node, str) or not node:
                    raise _PatchError(f"в roles нет роли {segment[1:]!r}")
                path.append(node)
            else:
                path.append(segment)
        resolved.append(
            _Rule(
                path=tuple(path),
                op=rule.op,
                value=rule.value,
                minimum=rule.minimum,
                maximum=rule.maximum,
                step=rule.step,
                options=rule.options,
                template=rule.template,
            )
        )
    return tuple(resolved)


def _patch_item(item: CubeItem, rules: tuple[_Rule, ...], unpack: str | None = None) -> Any:
    """Clone the item document and apply every rule in order."""
    document = item.inputs.get("document")
    if unpack is not None:
        if not isinstance(document, Mapping) or unpack not in document:
            raise _PatchError(f"в документе нет поля {unpack!r}")
        roles = document.get("roles")
        if not isinstance(roles, Mapping):
            raise _PatchError("для ролей в документе нужен объект roles")
        rules = _resolve_role_paths(rules, roles)
        document = document[unpack]
    if not isinstance(document, (Mapping, list)):
        raise _PatchError("document должен быть mapping или списком")
    if not _is_json_value(document):
        raise _PatchError("document должен быть JSON-совместимым")
    clone = _clone_json(document)
    for index, rule in enumerate(rules):
        _apply_value(clone, rule.path, _rule_value(rule, item, index))
    return clone


_PASSPORT = CubePassport(
    name="patch",
    work_type=WorkType.LOCAL,
    description="Патч JSON-документа правилами fixed/range/choice/template/seed.",
)


class PatchCube:
    """Pure local cube that applies declarative rules to JSON documents."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the patch cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config, patch every document copy and report per-item failures."""
        validate_unique_items(items)
        if not isinstance(config, Mapping):
            raise CubePermanentError("config кубика patch должен быть словарём")
        rules = _parse_rules(config)
        unpack = config.get("unpack")
        if unpack is not None and (not isinstance(unpack, str) or not unpack):
            raise CubePermanentError("config кубика patch: unpack должен быть строкой")
        outcomes: list[CubeOutcome] = []
        for item in items:
            try:
                document = _patch_item(item, rules, unpack)
            except (_PatchError, _TemplateError) as ex:
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.FAILED,
                        reason=str(ex),
                    )
                )
            else:
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"document": document},
                    )
                )
        return CubeResult(outcomes=tuple(outcomes))
