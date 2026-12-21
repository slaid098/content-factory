"""Comfy cube: runs ordered ComfyUI graph stages against one server."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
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
    parse_server_ref,
    resolve_client,
)
from content_factory.services.cubes.adoption import adopt_server
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.generator_ports import default_comfy_client
from content_factory.services.cubes.state import (
    block_rent,
    checkpoint,
    clear_server_state,
    load_state,
    mark_server_lost,
    server_gone,
)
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
        provider: Any = None,
        journal: Any = None,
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
        self._provider = provider
        self._journal = journal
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
        if context.servers is not None:
            adopted = adopt_server(
                context,
                chosen,
                provider=self._provider,
                journal=self._journal,
                health=self._probe_ref_health,
                settings=self._settings,
            )
            if not adopted.ok:
                if adopted.status == "lost":
                    self._drop_lost_state(context, plans, adopted.reason)
                status = (
                    CubeOutcomeStatus.FAILED
                    if adopted.status == "failed"
                    else CubeOutcomeStatus.RETRY
                )
                reason = adopted.reason or "сервер недоступен"
                return CubeResult(
                    outcomes=tuple(
                        _outcome(
                            item,
                            CubeOutcomeStatus.FAILED if error is not None else status,
                            reason=error if error is not None else reason,
                        )
                        for item, _ref, error in plans
                    )
                )
            if adopted.link is not None:
                with contextlib.suppress(_ArtifactError):
                    chosen = parse_server_ref(adopted.link) or chosen
        try:
            connection = chosen.connection()
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        return self._execute(plans, stages, connection, options, context)

    def _plan_inputs(
        self,
        items: Sequence[CubeItem],
    ) -> tuple[list[tuple[CubeItem, _ServerRef | None, str | None]], _ServerRef | None]:
        """Resolve item server references and reject mixed contracts."""
        plans: list[tuple[CubeItem, _ServerRef | None, str | None]] = []
        contracts: set[str] = set()
        for item in items:
            try:
                ref = self._server_ref(item)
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

    def _server_ref(self, item: CubeItem) -> _ServerRef | None:
        """Read the server link from item inputs first, then durable state."""
        raw_state = getattr(item, "state", None)
        merged_inputs: dict[str, Any] = dict(item.inputs)
        if isinstance(raw_state, Mapping) and raw_state:
            merged_inputs.setdefault("state", raw_state)
        return extract_server_ref(merged_inputs)

    def _probe_ref_health(self, ref: _ServerRef) -> bool:
        """Check ``/system_stats`` of a persisted server link once."""
        try:
            connection = ref.connection()
        except _ArtifactError:
            return False
        client: Any = None
        owned = False
        try:
            client, owned = resolve_client(
                self._transport,
                self._client,
                self._client_factory,
                connection,
                marker="system_stats",
                default_factory=default_comfy_client,
            )
            stats = getattr(client, "system_stats", None)
            if not callable(stats):
                return True
            result = stats()
        except Exception:  # noqa: BLE001 — any health error fails the probe
            return False
        finally:
            if owned and client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()
        return result is not None and result is not False

    def _drop_lost_state(
        self,
        context: CubeContext,
        plans: Sequence[tuple[CubeItem, _ServerRef | None, str | None]],
        reason: str,
    ) -> None:
        """Clear a lost server link and leave a retry marker in item state."""
        for item, _ref, _error in plans:
            state = load_state(item)
            clear_server_state(state)
            bucket = state.get("comfy")
            if not isinstance(bucket, dict):
                bucket = {}
                state["comfy"] = bucket
            bucket["server_lost"] = True
            try:
                self._save_state(
                    context,
                    item,
                    state,
                    "сервер потерян",
                    {"server_lost": True, "reason": reason},
                )
            except Exception:  # noqa: BLE001 — loss outcome stays retry
                continue

    def _execute(
        self,
        plans: Sequence[tuple[CubeItem, _ServerRef | None, str | None]],
        stages: Sequence[_Stage],
        connection: ServerConnection,
        options: _Options,
        context: CubeContext,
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
            taken: set[str] = set()
            for item, _ref, _error in plans:
                taken.update(_state_prompts(item))
            for item, ref, error in plans:
                if ref is None:
                    collected.append(
                        _outcome(item, CubeOutcomeStatus.FAILED, reason=error or "нет сервера")
                    )
                    continue
                collected.append(self._run_item(item, stages, ref, client, options, context, taken))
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
        context: CubeContext,
        taken: set[str] | None = None,
    ) -> CubeOutcome:
        """Run every stage of one item in declaration order."""
        server_link = ref.link(full=False)
        durable = context.state is not None
        item_state = load_state(item)
        outputs: dict[str, Any] = {}
        for index, stage in enumerate(stages, start=1):
            if durable:
                outcome = self._run_stage_durable(
                    item,
                    client,
                    stage,
                    index,
                    options,
                    context,
                    ref,
                    item_state,
                    taken if taken is not None else set(),
                )
            else:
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

    def _run_stage_durable(
        self,
        item: CubeItem,
        client: Any,
        stage: _Stage,
        index: int,
        options: _Options,
        context: CubeContext,
        ref: _ServerRef,
        state: dict[str, Any],
        taken: set[str],
    ) -> _StageOutcome:
        """Run one stage with durable intent, prompt adoption and resume."""
        bucket, stages, record = self._stage_record(state, ref, stage, index)
        if record.get("status") == "completed" and isinstance(record.get("outputs"), Mapping):
            saved = {
                str(name): {str(k): v for k, v in artifact.items()}
                for name, artifact in record["outputs"].items()
                if isinstance(artifact, Mapping)
            }
            if saved:
                return _StageOutcome(CubeOutcomeStatus.OK, outputs=saved)
        stage_fp = str(record["fingerprint"])
        if record.get("status") != "intent" and record.get("status") != "submitted":
            record["status"] = "intent"
        if not record.get("persisted"):
            record["persisted"] = True
            error = self._save_state(
                context,
                item,
                state,
                f"намерение стадии {index}",
                {
                    "stage": index,
                    "intent": "submit",
                    "fingerprint": stage_fp,
                    "contract_id": ref.contract_id,
                },
            )
            if error is not None:
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
        last_reason = "нет попыток"
        for _attempt in range(1, options.attempts + 1):
            prompt_raw = record.get("prompt_id")
            prompt_id = (
                prompt_raw.strip() if isinstance(prompt_raw, str) and prompt_raw.strip() else None
            )
            adopted_unknown = False
            if prompt_id is None:
                found = self._discover_prompt(
                    client, stage, index, stage_fp, ref.contract_id, taken
                )
                status, value = found[0], found[1]
                if status == "permanent":
                    return _StageOutcome(
                        CubeOutcomeStatus.FAILED,
                        reason=f"стадия {index}: проверка сервера ComfyUI: {value}",
                    )
                if status == "transient":
                    last_reason = f"стадия {index}: проверка сервера ComfyUI: {value}"
                    continue
                if status == "found" and isinstance(value, str):
                    adopted_unknown = bool(found[2]) if len(found) > 2 else False
                    prompt_id = value
                    taken.add(prompt_id)
                    record.update(status="submitted", prompt_id=prompt_id)
                    bucket.update(status="submitted", prompt_id=prompt_id, stage=index)
                    error = self._save_state(
                        context,
                        item,
                        state,
                        f"стадия {index}: prompt подхвачен",
                        {"stage": index, "prompt_id": prompt_id, "adopted": True},
                    )
                    if error is not None:
                        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
                else:
                    try:
                        submitted = client.submit(copy.deepcopy(dict(stage.graph)))
                    except Exception as ex:  # noqa: BLE001 — classify transport failures
                        reason = f"стадия {index}: постановка workflow: {type(ex).__name__}: {ex}"
                        if is_permanent_comfy_error(ex):
                            return _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason)
                        last_reason = reason
                        continue
                    if not isinstance(submitted, str) or not submitted.strip():
                        last_reason = f"стадия {index}: ComfyUI не вернул prompt_id"
                        continue
                    prompt_id = submitted.strip()
                    taken.add(prompt_id)
                    record.update(status="submitted", prompt_id=prompt_id)
                    bucket.update(status="submitted", prompt_id=prompt_id, stage=index)
                    error = self._save_state(
                        context,
                        item,
                        state,
                        f"стадия {index}: prompt принят",
                        {"stage": index, "prompt_id": prompt_id},
                    )
                    if error is not None:
                        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
            try:
                history = self._wait_history(client, prompt_id, options)
            except _StageTimeout as ex:
                trace = self._prompt_trace(client, prompt_id)
                if trace == "permanent":
                    return _StageOutcome(
                        CubeOutcomeStatus.FAILED,
                        reason=f"стадия {index}: проверка prompt: {ex}",
                    )
                if trace == "absent":
                    record.pop("prompt_id", None)
                    record["status"] = "intent"
                    bucket.update(status="intent")
                    bucket.pop("prompt_id", None)
                    error = self._save_state(
                        context,
                        item,
                        state,
                        f"стадия {index}: след prompt отсутствует",
                        {"stage": index, "intent": "submit", "fingerprint": stage_fp},
                    )
                    if error is not None:
                        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
                    continue
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=f"стадия {index}: {ex}")
            except _StageHealth as ex:
                return self._health_outcome(context, item, ref, state, index, str(ex))
            except _StagePermanent as ex:
                return _StageOutcome(CubeOutcomeStatus.FAILED, reason=f"стадия {index}: {ex}")
            except _StageTransient as ex:
                last_reason = f"стадия {index}: {ex}"
                trace = self._prompt_trace(client, prompt_id)
                if trace == "permanent":
                    return _StageOutcome(
                        CubeOutcomeStatus.FAILED,
                        reason=f"стадия {index}: проверка prompt: {last_reason}",
                    )
                if trace == "transient":
                    return _StageOutcome(CubeOutcomeStatus.RETRY, reason=last_reason)
                if trace == "present":
                    continue
                if trace == "absent":
                    record.pop("prompt_id", None)
                    record["status"] = "intent"
                    bucket.update(status="intent")
                    bucket.pop("prompt_id", None)
                    error = self._save_state(
                        context,
                        item,
                        state,
                        f"стадия {index}: след prompt отсутствует",
                        {"stage": index, "intent": "submit", "fingerprint": stage_fp},
                    )
                    if error is not None:
                        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
                    continue
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=last_reason)
            try:
                outputs = self._extract_outputs(history, stage)
            except _StageTransient as ex:
                last_reason = f"стадия {index}: {ex}"
                if adopted_unknown:
                    record.pop("prompt_id", None)
                    record["status"] = "intent"
                    bucket.update(status="intent")
                    bucket.pop("prompt_id", None)
                    error = self._save_state(
                        context,
                        item,
                        state,
                        f"стадия {index}: чужой prompt сброшен",
                        {"stage": index, "intent": "submit", "fingerprint": stage_fp},
                    )
                    if error is not None:
                        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
                    continue
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=last_reason)
            saved_outputs = {name: dict(artifact) for name, artifact in outputs.items()}
            record.update(
                status="completed",
                outputs=saved_outputs,
                prompt_id=prompt_id,
            )
            bucket.update(status="completed", stage=index, prompt_id=prompt_id)
            error = self._save_state(
                context,
                item,
                state,
                f"стадия {index} завершена",
                {"stage": index, "status": "completed", "prompt_id": prompt_id},
            )
            if error is not None:
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
            return _StageOutcome(CubeOutcomeStatus.OK, outputs=outputs)
        return _StageOutcome(
            CubeOutcomeStatus.RETRY,
            reason=f"{last_reason} (исчерпаны {options.attempts} попытки)",
        )

    def _stage_record(
        self,
        state: dict[str, Any],
        ref: _ServerRef,
        stage: _Stage,
        index: int,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Return the comfy bucket, stages map and current stage record."""
        bucket = state.get("comfy")
        if not isinstance(bucket, dict):
            bucket = {}
            state["comfy"] = bucket
        bucket["contract_id"] = ref.contract_id
        stages = bucket.get("stages")
        if not isinstance(stages, dict):
            stages = {}
            bucket["stages"] = stages
        fingerprint = self._stage_fingerprint(stage, ref.contract_id)
        key = str(index)
        record = stages.get(key)
        if not isinstance(record, dict) or record.get("fingerprint") != fingerprint:
            record = {"fingerprint": fingerprint, "status": "intent", "stage": index}
            stages[key] = record
        return bucket, stages, record

    def _stage_fingerprint(self, stage: _Stage, contract_id: str) -> str:
        """Hash the stage graph, declared outputs and server contract."""
        payload = {
            "contract_id": contract_id,
            "graph": stage.graph,
            "outputs": [list(item) for item in stage.outputs],
        }
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _graph_fingerprint(self, graph: object, stage: _Stage, contract_id: str) -> str:
        """Hash an observed server graph against the declared outputs."""
        payload = {
            "contract_id": contract_id,
            "graph": graph,
            "outputs": [list(item) for item in stage.outputs],
        }
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _save_state(
        self,
        context: CubeContext,
        item: CubeItem,
        state: Mapping[str, Any],
        reason: str,
        data: Mapping[str, Any],
    ) -> str | None:
        """Persist durable state through the optional port; return an error."""
        port = context.state
        if port is None:
            return None
        method = getattr(port, "checkpoint", None)
        try:
            if callable(method):
                result = method(
                    item.key,
                    state,
                    reason=reason,
                    event="state",
                    data=dict(data),
                )
            elif callable(port):
                result = port(item.key, state, reason=reason, event="state", data=dict(data))
            else:
                result = checkpoint(context, item.key, state, reason=reason, data=data)
        except Exception as ex:  # noqa: BLE001 — checkpoint failure must not submit
            return f"не удалось сохранить состояние стадии: {type(ex).__name__}: {ex}"
        if result is False:
            return "состояние элемента не сохранено: аренда элемента потеряна"
        return None

    def _discover_prompt(
        self,
        client: Any,
        stage: _Stage,
        index: int,
        stage_fp: str,
        contract_id: str,
        taken: set[str],
    ) -> tuple[str, str | None, bool | None]:
        """Look for an own in-flight or completed prompt without submitting."""
        del index
        queue_fn = getattr(client, "queue", None)
        history_fn = getattr(client, "history_all", None)
        if not callable(queue_fn) and not callable(history_fn):
            return "none", None, False
        errors: list[tuple[bool, str]] = []
        if callable(queue_fn):
            try:
                payload = queue_fn()
            except Exception as ex:  # noqa: BLE001 — classify queue lookup
                permanent = is_permanent_comfy_error(ex)
                if permanent:
                    return "permanent", f"{type(ex).__name__}: {ex}", None
                errors.append((False, f"{type(ex).__name__}: {ex}"))
            else:
                found = self._queue_candidate(payload, stage, contract_id, taken)
                if found is not None:
                    prompt_id, matched = found
                    return "found", prompt_id, not matched
        if callable(history_fn):
            try:
                history_payload = history_fn()
            except Exception as ex:  # noqa: BLE001 — classify history lookup
                if is_permanent_comfy_error(ex):
                    return "permanent", f"{type(ex).__name__}: {ex}", None
                errors.append((False, f"{type(ex).__name__}: {ex}"))
            else:
                found = self._history_candidate(
                    history_payload, stage, contract_id, stage_fp, taken
                )
                if found is not None:
                    prompt_id, matched = found
                    return "found", prompt_id, not matched
        if errors:
            return "transient", errors[-1][1], None
        return "none", None, False

    def _queue_candidate(
        self,
        payload: object,
        stage: _Stage,
        contract_id: str,
        taken: set[str],
    ) -> tuple[str, bool] | None:
        """Return a prompt id from a ComfyUI queue payload and graph match."""
        if not isinstance(payload, Mapping):
            return None
        entries: list[object] = []
        for key in ("queue_running", "queue_pending"):
            raw = payload.get(key)
            if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
                entries.extend(raw)
        expected = self._stage_fingerprint(stage, contract_id)
        weak: list[str] = []
        for entry in entries:
            prompt_id = _entry_prompt_id(entry)
            if prompt_id is None or prompt_id in taken:
                continue
            graph = _entry_graph(entry)
            if graph is None:
                if prompt_id not in weak:
                    weak.append(prompt_id)
                continue
            if self._graph_fingerprint(graph, stage, contract_id) == expected:
                return prompt_id, True
        if len(weak) == 1:
            return weak[0], False
        return None

    def _history_candidate(
        self,
        payload: object,
        stage: _Stage,
        contract_id: str,
        stage_fp: str,
        taken: set[str],
    ) -> tuple[str, bool] | None:
        """Return a completed prompt id from a full history payload."""
        if not isinstance(payload, Mapping):
            return None
        weak: list[str] = []
        for raw_id, entry in payload.items():
            prompt_id = str(raw_id).strip()
            if not prompt_id or prompt_id in taken or not isinstance(entry, Mapping):
                continue
            if "outputs" not in entry and "prompt" not in entry:
                continue
            graph = _entry_graph(entry)
            if graph is None:
                if "outputs" in entry and prompt_id not in weak:
                    weak.append(prompt_id)
                continue
            if self._graph_fingerprint(graph, stage, contract_id) == stage_fp:
                return prompt_id, True
        if len(weak) == 1:
            return weak[0], False
        return None

    def _prompt_trace(self, client: Any, prompt_id: str) -> str:
        """Classify whether a known prompt still has a server trace."""
        queue_fn = getattr(client, "queue", None)
        history_fn = getattr(client, "history_all", None)
        checked = False
        if callable(queue_fn):
            try:
                payload = queue_fn()
            except Exception as ex:  # noqa: BLE001 — classify queue lookup
                if is_permanent_comfy_error(ex):
                    return "permanent"
                return "transient"
            checked = True
            if isinstance(payload, Mapping):
                for key in ("queue_running", "queue_pending"):
                    raw = payload.get(key)
                    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
                        for entry in raw:
                            if _entry_prompt_id(entry) == prompt_id:
                                return "present"
        if callable(history_fn):
            try:
                payload = history_fn()
            except Exception as ex:  # noqa: BLE001 — classify history lookup
                if is_permanent_comfy_error(ex):
                    return "permanent"
                return "transient"
            checked = True
            if isinstance(payload, Mapping) and prompt_id in payload:
                return "present"
        elif callable(getattr(client, "history", None)):
            try:
                entry = client.history(prompt_id)
            except Exception as ex:  # noqa: BLE001 — classify history lookup
                if is_permanent_comfy_error(ex):
                    return "permanent"
                return "transient"
            checked = True
            if entry:
                return "present"
        return "absent" if checked else "unknown"

    def _health_outcome(
        self,
        context: CubeContext,
        item: CubeItem,
        ref: _ServerRef,
        state: dict[str, Any],
        index: int,
        detail: str,
    ) -> _StageOutcome:
        """Map a health failure to retry and mark a vanished server lost."""
        reason = f"стадия {index}: {detail}"
        block_rent(context)
        if server_gone(context, ref.contract_id):
            reason = f"стадия {index}: сервер {ref.contract_id} потерян: {detail}"
            mark_server_lost(context, ref.contract_id, reason)
            clear_server_state(state)
            bucket = state.get("comfy")
            if isinstance(bucket, dict):
                bucket["server_lost"] = True
            self._save_state(
                context,
                item,
                state,
                f"стадия {index}: сервер потерян",
                {"stage": index, "server_lost": True, "contract_id": ref.contract_id},
            )
        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason)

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
                history = _read_history(client, prompt_id)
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


def _state_prompts(item: CubeItem) -> set[str]:
    """Return prompt ids already recorded in the durable state of *item*."""
    raw_state = getattr(item, "state", None)
    result: set[str] = set()
    if not isinstance(raw_state, Mapping):
        return result
    bucket = raw_state.get("comfy")
    if not isinstance(bucket, Mapping):
        return result
    stages = bucket.get("stages")
    if not isinstance(stages, Mapping):
        return result
    for record in stages.values():
        if isinstance(record, Mapping):
            prompt_id = record.get("prompt_id")
            if isinstance(prompt_id, str) and prompt_id.strip():
                result.add(prompt_id.strip())
    return result


def _read_history(client: Any, prompt_id: str) -> object | None:
    """Read one prompt history via ``history`` or the full history payload."""
    history_fn = getattr(client, "history", None)
    if callable(history_fn):
        result: object | None = history_fn(prompt_id)
        return result
    all_fn = getattr(client, "history_all", None)
    if callable(all_fn):
        payload = all_fn()
        if isinstance(payload, Mapping):
            return payload.get(prompt_id)
    return None


def _graph_like(value: object) -> Mapping[str, Any] | None:
    """Return *value* when it looks like a ComfyUI API graph mapping."""
    if not isinstance(value, Mapping) or not value:
        return None
    for node in value.values():
        if isinstance(node, Mapping) and "class_type" in node:
            return value
    return value if all(isinstance(key, str) for key in value) else None


def _entry_prompt_id(entry: object) -> str | None:
    """Extract a prompt id from a ComfyUI queue item or mapping."""
    if isinstance(entry, Mapping):
        raw = entry.get("prompt_id", entry.get("id"))
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        prompt = entry.get("prompt")
        if (
            isinstance(prompt, Sequence)
            and not isinstance(prompt, str | bytes)
            and len(prompt) > 1
            and isinstance(prompt[1], str)
            and prompt[1].strip()
        ):
            return prompt[1].strip()
        return None
    if isinstance(entry, Sequence) and not isinstance(entry, str | bytes):
        if len(entry) > 1 and isinstance(entry[1], str) and entry[1].strip():
            return entry[1].strip()
        for value in entry:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _entry_graph(entry: object) -> object | None:
    """Extract an API graph from a ComfyUI queue/history entry if present."""
    if isinstance(entry, Mapping):
        raw = entry.get("prompt", entry.get("graph"))
        if isinstance(raw, Mapping):
            return _graph_like(raw)
        if (
            isinstance(raw, Sequence)
            and not isinstance(raw, str | bytes)
            and len(raw) > 2
            and isinstance(raw[2], Mapping)
        ):
            return _graph_like(raw[2])
        return None
    if (
        isinstance(entry, Sequence)
        and not isinstance(entry, str | bytes)
        and len(entry) > 2
        and isinstance(entry[2], Mapping)
    ):
        return _graph_like(entry[2])
    return None


_PASSPORT = CubePassport(
    name="comfy",
    work_type=WorkType.GENERATE,
    description="Последовательный запуск стадий графов ComfyUI на одном сервере.",
)


__all__ = ["ComfyCube"]
