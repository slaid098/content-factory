"""Comfy cube: runs ordered ComfyUI graph stages against one server."""

from __future__ import annotations

import contextlib
import copy
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from content_factory.config.settings import GeneratorSettings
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
from content_factory.schemas.generator.server import ServerConnection
from content_factory.services.cubes._shared import (
    _ArtifactError,
    _ServerRef,
    extract_server_ref,
    is_finite_number,
    is_permanent_comfy_error,
    parse_artifact,
    resolve_client,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.generator_ports import default_comfy_client
from content_factory.services.cubes.validation import validate_unique_items

_ATTEMPTS = 3
_JOB_TIMEOUT = 1800.0
_HEALTH_INTERVAL = 60.0
_HEALTH_FAIL_LIMIT = 3
_POLL_INTERVAL = 10.0
_STAGE_KEYS = frozenset({"graph", "outputs"})
_MEDIA_KEYS = ("gifs", "videos", "images")


class _StageTransient(Exception):
    """A temporary stage failure that may submit the graph again."""


class _StagePermanent(Exception):
    """A permanent stage failure such as an HTTP 4xx refusal."""


class _StageTimeout(Exception):
    """A prompt did not produce history within the job timeout."""


class _StageHealth(Exception):
    """The ComfyUI server stopped answering health checks."""


@dataclass(frozen=True, slots=True)
class _Stage:
    """Validated graph and declared output nodes of one stage."""

    graph: Mapping[str, Any]
    outputs: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _StageOutcome:
    """Result of one stage run."""

    status: CubeOutcomeStatus
    outputs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True, slots=True)
class _Options:
    """Runtime retry, timeout and health options of one batch."""

    attempts: int
    job_timeout: float
    health_interval: float
    health_fail_limit: int
    poll_interval: float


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
    if "graph" not in raw:
        raise CubePermanentError(f"стадия {index}: нет ключа graph")
    if "outputs" not in raw:
        raise CubePermanentError(f"стадия {index}: нет ключа outputs")
    graph = _parse_graph(raw.get("graph"), index)
    raw_outputs = raw.get("outputs")
    if not isinstance(raw_outputs, Mapping) or not raw_outputs:
        raise CubePermanentError(f"стадия {index}: outputs должен быть непустым словарём")
    declared: list[tuple[str, str]] = []
    for raw_name, raw_node_id in raw_outputs.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise CubePermanentError(f"стадия {index}: имя выхода должно быть непустой строкой")
        node_id = _node_id(raw_node_id, f"стадия {index}: outputs {raw_name!r}")
        if node_id not in graph:
            raise CubePermanentError(
                f"стадия {index}: выход {raw_name!r} ссылается на отсутствующий узел {node_id!r}"
            )
        declared.append((raw_name, node_id))
    return _Stage(graph=graph, outputs=tuple(declared))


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


class ComfyCube:
    """Generator cube that executes ordered ComfyUI graph stages."""

    def __init__(
        self,
        settings: GeneratorSettings | None = None,
        *,
        client_factory: Callable[[ServerConnection], Any] | None = None,
        transport: Any = None,
        client: Any = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int | None = None,
        job_timeout: float | None = None,
        health_interval: float | None = None,
        health_fail_limit: int | None = None,
        poll_interval: float = _POLL_INTERVAL,
        fail_limit: int | None = None,
    ) -> None:
        """Store optional ComfyUI ports and timing settings for tests."""
        self._settings = settings
        self._client_factory = client_factory
        self._transport = transport
        self._client = client
        self._clock = clock
        self._sleep = sleep
        default_timeout = (
            float(settings.comfy_job_timeout) if settings is not None else _JOB_TIMEOUT
        )
        default_interval = (
            float(settings.comfy_health_interval) if settings is not None else _HEALTH_INTERVAL
        )
        base_attempts = attempts if attempts is not None else _ATTEMPTS
        base_limit = (
            health_fail_limit
            if health_fail_limit is not None
            else (fail_limit if fail_limit is not None else _HEALTH_FAIL_LIMIT)
        )
        self._defaults = _Options(
            attempts=max(1, int(base_attempts)),
            job_timeout=float(job_timeout) if job_timeout is not None else default_timeout,
            health_interval=(
                float(health_interval) if health_interval is not None else default_interval
            ),
            health_fail_limit=max(1, int(base_limit)),
            poll_interval=float(poll_interval),
        )

    @property
    def passport(self) -> CubePassport:
        """Passport of the comfy cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config/server inputs and run every item through all stages."""
        del context
        validate_unique_items(items)
        if not isinstance(config, Mapping):
            raise CubePermanentError("config кубика comfy должен быть словарём")
        stages = _parse_stages(config)
        options = _parse_options(config, self._defaults)
        if not items:
            return CubeResult(outcomes=())
        plans, chosen = self._plan_inputs(items)
        if chosen is None:
            return CubeResult(
                outcomes=tuple(
                    _outcome(item, CubeOutcomeStatus.FAILED, reason=error or "нет сервера")
                    for item, _ref, error in plans
                )
            )
        try:
            connection = chosen.connection()
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        return self._execute(plans, stages, connection, options)

    def _plan_inputs(
        self,
        items: Sequence[CubeItem],
    ) -> tuple[list[tuple[CubeItem, _ServerRef | None, str | None]], _ServerRef | None]:
        """Resolve item server references and reject mixed contracts."""
        plans: list[tuple[CubeItem, _ServerRef | None, str | None]] = []
        contracts: set[str] = set()
        for item in items:
            try:
                ref = extract_server_ref(item.inputs)
            except _ArtifactError as ex:
                plans.append((item, None, str(ex)))
                continue
            if ref is None:
                plans.append((item, None, "во входе нет ссылки на сервер"))
                continue
            try:
                ref.connection()
            except _ArtifactError as ex:
                plans.append((item, None, str(ex)))
                continue
            contracts.add(ref.contract_id)
            plans.append((item, ref, None))
        if len(contracts) > 1:
            listed = ", ".join(sorted(contracts))
            raise CubePermanentError(f"в батче смешаны разные server.contract_id: {listed}")
        return plans, next((ref for _item, ref, _err in plans if ref is not None), None)

    def _execute(
        self,
        plans: Sequence[tuple[CubeItem, _ServerRef | None, str | None]],
        stages: Sequence[_Stage],
        connection: ServerConnection,
        options: _Options,
    ) -> CubeResult:
        """Run planned items through the resolved ComfyUI transport."""
        client: Any = None
        owned = False
        try:
            try:
                client, owned = resolve_client(
                    self._transport,
                    self._client,
                    self._client_factory,
                    connection,
                    marker="submit",
                    default_factory=default_comfy_client,
                )
            except Exception as ex:  # noqa: BLE001 — server unavailable is explicit
                permanent = is_permanent_comfy_error(ex)
                reason = f"ComfyUI недоступен: {type(ex).__name__}: {ex}"
                return CubeResult(
                    outcomes=tuple(
                        _outcome(item, CubeOutcomeStatus.FAILED, reason=error)
                        if error is not None
                        else _outcome(
                            item,
                            CubeOutcomeStatus.FAILED if permanent else CubeOutcomeStatus.RETRY,
                            reason=reason,
                        )
                        for item, _ref, error in plans
                    )
                )
            collected: list[CubeOutcome] = []
            for item, ref, error in plans:
                if ref is None:
                    collected.append(
                        _outcome(item, CubeOutcomeStatus.FAILED, reason=error or "нет сервера")
                    )
                    continue
                collected.append(self._run_item(item, stages, ref, client, options))
            return CubeResult(outcomes=tuple(collected))
        finally:
            if owned and client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()

    def _run_item(
        self,
        item: CubeItem,
        stages: Sequence[_Stage],
        ref: _ServerRef,
        client: Any,
        options: _Options,
    ) -> CubeOutcome:
        """Run every stage of one item in declaration order."""
        server_link = ref.link(full=False)
        outputs: dict[str, Any] = {}
        for index, stage in enumerate(stages, start=1):
            outcome = self._run_stage(client, stage, index, options)
            if outcome.status is not CubeOutcomeStatus.OK:
                return _outcome(item, outcome.status, reason=outcome.reason)
            for name, artifact in outcome.outputs.items():
                outputs[name] = {**artifact, "server": dict(server_link)}
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"outputs": outputs},
        )

    def _run_stage(
        self,
        client: Any,
        stage: _Stage,
        index: int,
        options: _Options,
    ) -> _StageOutcome:
        """Submit and wait for one stage with bounded transient retries."""
        last_reason = "нет попыток"
        for _attempt in range(1, options.attempts + 1):
            try:
                prompt_id = client.submit(copy.deepcopy(dict(stage.graph)))
            except Exception as ex:  # noqa: BLE001 — classify transport failures
                reason = f"стадия {index}: постановка workflow: {type(ex).__name__}: {ex}"
                if is_permanent_comfy_error(ex):
                    return _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason)
                last_reason = reason
                continue
            if not isinstance(prompt_id, str) or not prompt_id.strip():
                last_reason = f"стадия {index}: ComfyUI не вернул prompt_id"
                continue
            try:
                history = self._wait_history(client, prompt_id, options)
            except _StageTimeout as ex:
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=f"стадия {index}: {ex}")
            except _StageHealth as ex:
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=f"стадия {index}: {ex}")
            except _StagePermanent as ex:
                return _StageOutcome(CubeOutcomeStatus.FAILED, reason=f"стадия {index}: {ex}")
            except _StageTransient as ex:
                last_reason = f"стадия {index}: {ex}"
                continue
            try:
                outputs = self._extract_outputs(history, stage)
            except _StageTransient as ex:
                last_reason = f"стадия {index}: {ex}"
                continue
            return _StageOutcome(CubeOutcomeStatus.OK, outputs=outputs)
        return _StageOutcome(
            CubeOutcomeStatus.RETRY,
            reason=f"{last_reason} (исчерпаны {options.attempts} попытки)",
        )

    def _wait_history(
        self,
        client: Any,
        prompt_id: str,
        options: _Options,
    ) -> Mapping[str, Any]:
        """Poll history until the prompt finishes, times out or health fails."""
        started = self._clock()
        last_health = started
        health_failures = 0
        while True:
            now = self._clock()
            if now - last_health >= options.health_interval:
                last_health = now
                if self._health_failed(client):
                    health_failures += 1
                    if health_failures >= options.health_fail_limit:
                        raise _StageHealth("сервер перестал отвечать")
                else:
                    health_failures = 0
            try:
                history = client.history(prompt_id)
            except Exception as ex:  # noqa: BLE001 — classify transport failures
                if is_permanent_comfy_error(ex):
                    raise _StagePermanent(f"постоянная ошибка ComfyUI: {ex}") from ex
                raise _StageTransient(f"ошибка истории ComfyUI: {ex}") from ex
            if history is not None:
                if not isinstance(history, Mapping) or not history:
                    raise _StageTransient("пустая или невалидная история ComfyUI")
                return history
            if self._clock() - started > options.job_timeout:
                raise _StageTimeout(f"нет результата за {options.job_timeout:g} с")
            self._sleep(options.poll_interval)

    def _health_failed(self, client: Any) -> bool:
        """Return whether one ``/system_stats`` check failed."""
        stats = getattr(client, "system_stats", None)
        if not callable(stats):
            return False
        try:
            stats()
        except Exception:  # noqa: BLE001 — any health error counts as a failure
            return True
        return False

    def _extract_outputs(
        self,
        history: Mapping[str, Any],
        stage: _Stage,
    ) -> dict[str, dict[str, Any]]:
        """Take each declared node's first output file and validate its structure."""
        raw_outputs = history.get("outputs")
        if not isinstance(raw_outputs, Mapping):
            wrapped = self._wrapped_outputs(history)
            if wrapped is None:
                raise _StageTransient("в истории ComfyUI нет outputs")
            raw_outputs = wrapped
        normalized = {str(key): value for key, value in raw_outputs.items()}
        extracted: dict[str, dict[str, Any]] = {}
        for name, node_id in stage.outputs:
            node_output = normalized.get(node_id)
            if not isinstance(node_output, Mapping):
                raise _StageTransient(f"в истории нет объявленного узла {node_id!r}")
            raw_file = self._first_file(node_output, name)
            try:
                artifact = parse_artifact(
                    raw_file,
                    require_output=True,
                    allow_defaults=True,
                )
            except _ArtifactError as ex:
                raise _StageTransient(f"невалидный выход {name!r}: {ex}") from ex
            extracted[name] = artifact.as_dict()
        return extracted

    def _wrapped_outputs(self, history: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Unwrap a raw ``{prompt_id: {outputs: ...}}`` history payload when present."""
        if len(history) != 1:
            return None
        item = next(iter(history.values()))
        if not isinstance(item, Mapping):
            return None
        outputs = item.get("outputs")
        return outputs if isinstance(outputs, Mapping) else None

    def _first_file(self, node_output: Mapping[str, Any], name: str) -> Mapping[str, Any]:
        """Return the first file mapping of ``gifs``/``videos``/``images``."""
        for key in _MEDIA_KEYS:
            files = node_output.get(key)
            if not isinstance(files, list) or not files:
                continue
            first = files[0]
            if not isinstance(first, Mapping):
                raise _StageTransient(f"битая ссылка на выход {name!r}")
            return first
        raise _StageTransient(f"нет файла объявленного выхода {name!r}")


_PASSPORT = CubePassport(
    name="comfy",
    work_type=WorkType.GENERATE,
    description="Последовательный запуск стадий графов ComfyUI на одном сервере.",
)


__all__ = ["ComfyCube"]
