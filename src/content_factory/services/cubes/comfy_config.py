"""Parsing and validation of Comfy cube config and stages."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.services.cubes._shared import is_finite_number
from content_factory.services.cubes.comfy_stage import _Options, _Stage

_STAGE_KEYS = frozenset({"graph", "graph_input", "outputs"})


def _node_id(raw: object, label: str) -> str:
    """Normalize one ComfyUI node id to a non-empty string."""
    if isinstance(raw, bool):
        raise CubePermanentError(f"{label}: недопустимый node_id {raw!r}")
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw
    raise CubePermanentError(f"{label}: недопустимый node_id {raw!r}")


def _parse_graph(raw: object, index: int) -> dict[str, Any]:
    """Validate a complete ComfyUI API graph ``{node_id: {class_type, inputs}}``."""
    if not isinstance(raw, Mapping) or not raw:
        raise CubePermanentError(f"стадия {index}: graph должен быть непустым словарём")
    graph: dict[str, Any] = {}
    for raw_id, raw_node in raw.items():
        node_id = _node_id(raw_id, f"стадия {index}: graph")
        if node_id in graph:
            raise CubePermanentError(f"стадия {index}: повтор node_id {node_id!r}")
        if not isinstance(raw_node, Mapping):
            raise CubePermanentError(f"стадия {index}: узел {node_id!r} должен быть словарём")
        class_type = raw_node.get("class_type")
        if not isinstance(class_type, str) or not class_type.strip():
            raise CubePermanentError(f"стадия {index}: у узла {node_id!r} нет непустого class_type")
        inputs = raw_node.get("inputs")
        if not isinstance(inputs, Mapping):
            raise CubePermanentError(f"стадия {index}: у узла {node_id!r} нет словаря inputs")
        graph[node_id] = copy.deepcopy(dict(raw_node))
    return graph


def _parse_stage(raw: object, index: int) -> _Stage:
    """Validate one stage mapping and its declared outputs."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError(f"стадия {index}: должна быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _STAGE_KEYS)
    if unknown:
        raise CubePermanentError(f"стадия {index}: неизвестные ключи {', '.join(unknown)}")
    raw_graph_input = raw.get("graph_input")
    if raw_graph_input is not None and (
        not isinstance(raw_graph_input, str) or not raw_graph_input.strip()
    ):
        raise CubePermanentError(f"стадия {index}: graph_input должен быть непустой строкой")
    if "graph" not in raw and raw_graph_input is None:
        raise CubePermanentError(f"стадия {index}: нет ключа graph")
    if "outputs" not in raw:
        raise CubePermanentError(f"стадия {index}: нет ключа outputs")
    graph = _parse_graph(raw.get("graph"), index) if "graph" in raw else {}
    raw_outputs = raw.get("outputs")
    if not isinstance(raw_outputs, Mapping) or not raw_outputs:
        raise CubePermanentError(f"стадия {index}: outputs должен быть непустым словарём")
    declared: list[tuple[str, str]] = []
    for raw_name, raw_node_id in raw_outputs.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise CubePermanentError(f"стадия {index}: имя выхода должно быть непустой строкой")
        node_id = _node_id(raw_node_id, f"стадия {index}: outputs {raw_name!r}")
        if graph and node_id not in graph:
            raise CubePermanentError(
                f"стадия {index}: выход {raw_name!r} ссылается на отсутствующий узел {node_id!r}"
            )
        declared.append((raw_name, node_id))
    return _Stage(
        graph=graph,
        outputs=tuple(declared),
        graph_input=raw_graph_input,
    )


def _parse_stages(config: Mapping[str, Any]) -> tuple[_Stage, ...]:
    """Validate ``config.stages`` and reject duplicate declared output names."""
    raw_stages = config.get("stages")
    if (
        not isinstance(raw_stages, Sequence)
        or isinstance(raw_stages, str | bytes)
        or not raw_stages
    ):
        raise CubePermanentError("config.stages кубика comfy должен быть непустым списком")
    stages: list[_Stage] = []
    seen_names: set[str] = set()
    for index, raw_stage in enumerate(raw_stages, start=1):
        stage = _parse_stage(raw_stage, index)
        for name, _node in stage.outputs:
            if name in seen_names:
                raise CubePermanentError(f"повтор имени выхода стадии: {name!r}")
            seen_names.add(name)
        stages.append(stage)
    return tuple(stages)


def _config_int(config: Mapping[str, Any], key: str, default: int) -> int:
    """Read an optional positive integer override from config."""
    if key not in config:
        return default
    raw = config[key]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise CubePermanentError(f"config.{key} должен быть целым >= 1")
    return raw


def _config_float(config: Mapping[str, Any], key: str, default: float) -> float:
    """Read an optional positive finite number override from config."""
    if key not in config:
        return default
    raw = config[key]
    if not is_finite_number(raw) or float(raw) <= 0:
        raise CubePermanentError(f"config.{key} должен быть положительным числом")
    return float(raw)


def _parse_options(config: Mapping[str, Any], fallback: _Options) -> _Options:
    """Apply optional timing overrides of *config* over constructor defaults."""
    attempts = _config_int(config, "attempts", fallback.attempts)
    health_fail_limit = _config_int(config, "health_fail_limit", fallback.health_fail_limit)
    if "fail_limit" in config:
        health_fail_limit = _config_int(config, "fail_limit", health_fail_limit)
    timeout_key = "job_timeout" if "job_timeout" in config else "timeout"
    job_timeout = (
        _config_float(config, timeout_key, fallback.job_timeout)
        if timeout_key in config
        else fallback.job_timeout
    )
    return _Options(
        attempts=attempts,
        job_timeout=job_timeout,
        health_interval=_config_float(config, "health_interval", fallback.health_interval),
        health_fail_limit=health_fail_limit,
        poll_interval=_config_float(config, "poll_interval", fallback.poll_interval),
    )
