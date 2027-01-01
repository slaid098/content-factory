"""Comfy cube: runs ordered ComfyUI graph stages against one server."""

from __future__ import annotations

import contextlib
import copy
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from loguru import logger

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
from content_factory.schemas.generator.ssh import ServerShell
from content_factory.services.cubes._shared import (
    _ArtifactError,
    _ServerRef,
    extract_server_ref,
    is_permanent_comfy_error,
    parse_server_ref,
    resolve_client,
)
from content_factory.services.cubes.adoption import adopt_server, probe_ref_health
from content_factory.services.cubes.comfy_config import (
    _parse_graph,
    _parse_options,
    _parse_stages,
)
from content_factory.services.cubes.comfy_renew import StageLease
from content_factory.services.cubes.comfy_stage import (
    _Options,
    _Stage,
    _StageHealth,
    _StageLeaseLost,
    _StageOutcome,
    _StagePermanent,
    _StageTimeout,
    _StageTransient,
    apply_seed,
    discover_prompt,
    extract_outputs,
    item_extra_data,
    prompt_trace,
    stage_record,
    wait_history,
)
from content_factory.services.cubes.comfy_stage import (
    state_prompts as _state_prompts,
)
from content_factory.services.cubes.comfy_transition import apply_transition
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.generator_ports import default_comfy_client
from content_factory.services.cubes.server_shell import SshServerShell
from content_factory.services.cubes.state import (
    block_rent,
    checkpoint,
    clear_server_state,
    load_state,
    mark_server_lost,
    retire_server,
    server_gone,
)
from content_factory.services.cubes.validation import validate_unique_items

_ATTEMPTS = 3
_JOB_TIMEOUT = 1800.0
_HEALTH_INTERVAL = 60.0
_HEALTH_FAIL_LIMIT = 3
_POLL_INTERVAL = 10.0


@dataclass(slots=True)
class _StageRun:
    """Fixed context of one durable stage run within an item."""

    context: CubeContext
    item: CubeItem
    client: Any
    stage: _Stage
    index: int
    stage_fp: str
    ref: _ServerRef
    state: dict[str, Any]
    bucket: dict[str, Any]
    record: dict[str, Any]
    taken: set[str]
    options: _Options
    lease: StageLease


def _discover_own_prompt(run: _StageRun) -> tuple[str, str | None, bool | None]:
    """Look for an in-flight or completed prompt owned by this item."""
    return discover_prompt(
        run.client, run.stage, run.stage_fp, run.ref.contract_id, run.taken, item_key=run.item.key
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
        shell: ServerShell | None = None,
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
        self._shell = shell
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
                    retire_server(context, chosen.contract_id, reason=adopted.reason)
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
        return probe_ref_health(
            ref,
            transport=self._transport,
            client=self._client,
            client_factory=self._client_factory,
        )

    def _shell_for(self) -> ServerShell:
        """Return the SSH shell of the transition, creating the default lazily."""
        if self._shell is None:
            self._shell = SshServerShell()
        return self._shell

    def _drop_lost_state(
        self,
        context: CubeContext,
        plans: Sequence[tuple[CubeItem, _ServerRef | None, str | None]],
        reason: str,
    ) -> None:
        """Clear a lost server link and leave a retry marker in item state."""
        for item, _ref, _error in plans:
            self._drop_item_state(context, item, reason)

    def _drop_item_state(self, context: CubeContext, item: CubeItem, reason: str) -> None:
        """Clear the server link of one item and persist a retry marker."""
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
        except Exception as ex:  # noqa: BLE001 — loss outcome stays retry
            logger.bind(
                item=item.key,
                error=str(ex),
                error_type=type(ex).__name__,
            ).warning("Не удалось сохранить отметку потерянного сервера: {}", ex)

    def _retire_dead(
        self,
        context: CubeContext,
        item: CubeItem,
        ref: _ServerRef,
        reason: str,
    ) -> None:
        """Return a dead server item to the rental step and release its lease."""
        self._drop_item_state(context, item, reason)
        retire_server(context, ref.contract_id, reason=reason or "сервер потерян")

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
        lease = StageLease(context, ref.contract_id, clock=self._clock)
        outputs: dict[str, Any] = {}
        for index, stage in enumerate(stages, start=1):
            if not lease.renew(force=True):
                reason = f"стадия {index}: аренда сервера {ref.contract_id} потеряна"
                self._retire_dead(context, item, ref, reason)
                return _outcome(item, CubeOutcomeStatus.RETRY, reason=reason)
            runtime_stage, error = self._runtime_stage(item, stage, index, context)
            if error is not None:
                return _outcome(item, CubeOutcomeStatus.FAILED, reason=error)
            if durable:
                outcome = self._run_stage_durable(
                    item,
                    client,
                    runtime_stage,
                    index,
                    options,
                    context,
                    ref,
                    item_state,
                    taken if taken is not None else set(),
                    lease,
                )
            else:
                outcome = self._run_stage(client, runtime_stage, index, options, ref, lease)
            if outcome.status is not CubeOutcomeStatus.OK:
                if outcome.dead:
                    self._retire_dead(context, item, ref, outcome.reason)
                return _outcome(item, outcome.status, reason=outcome.reason)
            for name, artifact in outcome.outputs.items():
                outputs[name] = {**artifact, "server": dict(server_link)}
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"outputs": outputs},
        )

    def _runtime_stage(
        self,
        item: CubeItem,
        stage: _Stage,
        index: int,
        context: CubeContext,
    ) -> tuple[_Stage, str | None]:
        """Resolve the stage graph and write the item seed into it before it runs."""
        if stage.graph_input is None and stage.seed is None:
            return stage, None
        graph = stage.graph
        if stage.graph_input is not None:
            raw_graph = item.inputs.get(stage.graph_input)
            try:
                graph = _parse_graph(raw_graph, index)
            except CubePermanentError as ex:
                return stage, str(ex)
            for output_name, node_id in stage.outputs:
                if node_id not in graph:
                    return stage, (
                        f"стадия {index}: выход {output_name!r} ссылается "
                        f"на отсутствующий узел {node_id!r}"
                    )
        if stage.seed is not None:
            try:
                graph = apply_seed(
                    graph,
                    stage.seed,
                    item.key,
                    index,
                    variant_id=context.variant_id,
                )
            except CubePermanentError as ex:
                return stage, str(ex)
        runtime = _Stage(
            graph=graph,
            outputs=stage.outputs,
            transition=stage.transition,
        )
        return runtime, None

    def _lease_loss(
        self,
        index: int,
        contract_id: str,
        detail: str | None = None,
    ) -> _StageOutcome:
        """Return a retry outcome that retires a server whose lease was lost."""
        reason = detail or f"стадия {index}: аренда сервера {contract_id} потеряна"
        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason, dead=True)

    def _run_stage(
        self,
        client: Any,
        stage: _Stage,
        index: int,
        options: _Options,
        ref: _ServerRef,
        lease: StageLease,
    ) -> _StageOutcome:
        """Submit and wait for one stage with bounded transient retries."""
        failure = self._transition_stage(stage, ref, client, index)
        if failure is not None:
            return failure
        if not lease.renew(force=True):
            return self._lease_loss(index, ref.contract_id)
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
                history = self._wait_history(client, prompt_id, options, lease.on_tick)
            except _StageLeaseLost as ex:
                return self._lease_loss(index, ref.contract_id, f"стадия {index}: {ex}")
            except _StageTimeout as ex:
                dead = prompt_trace(client, prompt_id) == "present"
                reason = f"стадия {index}: {ex}"
                return _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason, dead=dead)
            except _StageHealth as ex:
                return _StageOutcome(
                    CubeOutcomeStatus.RETRY, reason=f"стадия {index}: {ex}", dead=True
                )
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
        lease: StageLease,
    ) -> _StageOutcome:
        """Run one stage with durable intent, prompt adoption and resume."""
        bucket, _stages, record = stage_record(state, ref, stage, index)
        cached = _cached_stage_outcome(record)
        if cached is not None:
            return cached
        stage_fp = str(record["fingerprint"])
        if record.get("status") not in ("intent", "submitted"):
            record["status"] = "intent"
        run = _StageRun(
            context=context,
            item=item,
            client=client,
            stage=stage,
            index=index,
            stage_fp=stage_fp,
            ref=ref,
            state=state,
            bucket=bucket,
            record=record,
            taken=taken,
            options=options,
            lease=lease,
        )
        failure = self._preflight_transition(run)
        if failure is not None:
            return failure
        error = self._persist_intent(run)
        if error is not None:
            return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
        last_reason = "нет попыток"
        for _attempt in range(1, options.attempts + 1):
            outcome, last_reason = self._stage_attempt(run, last_reason)
            if outcome is not None:
                return outcome
        return _StageOutcome(
            CubeOutcomeStatus.RETRY,
            reason=f"{last_reason} (исчерпаны {options.attempts} попытки)",
        )

    def _preflight_transition(self, run: _StageRun) -> _StageOutcome | None:
        """Run a transition once unless a prompt or completion already exists."""
        if run.stage.transition is None or _transition_recorded(run.record):
            return None
        found = _discover_own_prompt(run)
        status, value = found[0], found[1]
        if status in ("permanent", "transient"):
            reason = f"стадия {run.index}: проверка сервера ComfyUI: {value}"
            outcome = CubeOutcomeStatus.FAILED if status == "permanent" else CubeOutcomeStatus.RETRY
            return _StageOutcome(outcome, reason=reason)
        if status == "found":
            return None
        failure = self._transition_stage(run.stage, run.ref, run.client, run.index)
        if failure is not None:
            return failure
        run.record["transition_done"] = True
        error = self._run_save(
            run,
            f"стадия {run.index}: переход encode→sample выполнен",
            {"stage": run.index, "transition_done": True},
        )
        if error is not None:
            return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
        return None

    def _transition_stage(
        self,
        stage: _Stage,
        ref: _ServerRef,
        client: Any,
        index: int,
    ) -> _StageOutcome | None:
        """Apply the declared transition of one stage before it submits."""
        if stage.transition is None:
            return None
        transition = apply_transition(
            stage.transition,
            ref,
            client,
            self._shell_for(),
            clock=self._clock,
            sleep=self._sleep,
        )
        if transition is None:
            return None
        return _StageOutcome(
            transition.status,
            reason=f"стадия {index}: {transition.reason}",
        )

    def _stage_attempt(self, run: _StageRun, last_reason: str) -> tuple[_StageOutcome | None, str]:
        """Perform one durable submit/wait/extract attempt of a stage."""
        if not run.lease.renew(force=True):
            return self._lease_loss(run.index, run.ref.contract_id), last_reason
        prompt_id, last_reason, outcome = self._ensure_prompt(run, last_reason)
        if outcome is not None:
            return outcome, last_reason
        if prompt_id is None:
            return None, last_reason
        history, last_reason, outcome, reset = self._wait_stage(run, prompt_id, last_reason)
        if outcome is not None:
            return outcome, last_reason
        if reset:
            return self._reset_outcome(run, "след prompt отсутствует", last_reason)
        if history is None:
            return None, last_reason
        return self._extract_stage(run, history, prompt_id, last_reason)

    def _reset_outcome(
        self, run: _StageRun, event: str, last_reason: str
    ) -> tuple[_StageOutcome | None, str]:
        """Reset a stale prompt and report any persistence failure as retry."""
        error = self._reset_stage_prompt(run, event)
        if error is not None:
            return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error), last_reason
        return None, last_reason

    def _persist_intent(self, run: _StageRun) -> str | None:
        """Persist the submit intent of a stage once before its first submit."""
        if run.record.get("persisted"):
            return None
        run.record["persisted"] = True
        return self._run_save(
            run,
            f"намерение стадии {run.index}",
            {
                "stage": run.index,
                "intent": "submit",
                "fingerprint": run.stage_fp,
                "contract_id": run.ref.contract_id,
            },
        )

    def _ensure_prompt(
        self, run: _StageRun, last_reason: str
    ) -> tuple[str | None, str, _StageOutcome | None]:
        """Return a recorded, confirmed or freshly submitted prompt id."""
        prompt_raw = run.record.get("prompt_id")
        if isinstance(prompt_raw, str) and prompt_raw.strip():
            return prompt_raw.strip(), last_reason, None
        found = _discover_own_prompt(run)
        status, value = found[0], found[1]
        if status == "permanent":
            reason = f"стадия {run.index}: проверка сервера ComfyUI: {value}"
            return (
                None,
                last_reason,
                _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason),
            )
        if status == "transient":
            return None, f"стадия {run.index}: проверка сервера ComfyUI: {value}", None
        if status == "found" and isinstance(value, str):
            return self._adopt_prompt(run, value, last_reason)
        return self._submit_stage_prompt(run, last_reason)

    def _adopt_prompt(
        self,
        run: _StageRun,
        prompt_id: str,
        last_reason: str,
    ) -> tuple[str | None, str, _StageOutcome | None]:
        """Persist an adopted prompt id before waiting for its history."""
        run.taken.add(prompt_id)
        run.record.update(status="submitted", prompt_id=prompt_id)
        run.bucket.update(status="submitted", prompt_id=prompt_id, stage=run.index)
        error = self._run_save(
            run,
            f"стадия {run.index}: prompt подхвачен",
            {"stage": run.index, "prompt_id": prompt_id, "adopted": True},
        )
        if error is not None:
            return None, last_reason, _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
        return prompt_id, last_reason, None

    def _submit_stage_prompt(
        self, run: _StageRun, last_reason: str
    ) -> tuple[str | None, str, _StageOutcome | None]:
        """Submit the stage graph and persist its accepted prompt id."""
        try:
            submitted = run.client.submit(
                copy.deepcopy(dict(run.stage.graph)), extra_data=item_extra_data(run.item.key)
            )
        except Exception as ex:  # noqa: BLE001 — classify transport failures
            reason = f"стадия {run.index}: постановка workflow: {type(ex).__name__}: {ex}"
            if is_permanent_comfy_error(ex):
                return (
                    None,
                    last_reason,
                    _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason),
                )
            return None, reason, None
        if not isinstance(submitted, str) or not submitted.strip():
            return None, f"стадия {run.index}: ComfyUI не вернул prompt_id", None
        prompt_id = submitted.strip()
        run.taken.add(prompt_id)
        run.record.update(status="submitted", prompt_id=prompt_id)
        run.bucket.update(status="submitted", prompt_id=prompt_id, stage=run.index)
        error = self._run_save(
            run,
            f"стадия {run.index}: prompt принят",
            {"stage": run.index, "prompt_id": prompt_id},
        )
        if error is not None:
            return None, last_reason, _StageOutcome(CubeOutcomeStatus.RETRY, reason=error)
        return prompt_id, last_reason, None

    def _wait_stage(
        self, run: _StageRun, prompt_id: str, last_reason: str
    ) -> tuple[Mapping[str, Any] | None, str, _StageOutcome | None, bool]:
        """Wait for a prompt result and classify timeout or transport errors."""
        try:
            history = self._wait_history(
                run.client,
                prompt_id,
                run.options,
                run.lease.on_tick,
            )
        except _StageTimeout as ex:
            return self._wait_timeout(run, prompt_id, ex, last_reason)
        except _StageHealth as ex:
            return (
                None,
                last_reason,
                self._health_outcome(run, str(ex)),
                False,
            )
        except _StageLeaseLost as ex:
            detail = f"стадия {run.index}: {ex}"
            return (
                None,
                last_reason,
                self._lease_loss(run.index, run.ref.contract_id, detail),
                False,
            )
        except _StagePermanent as ex:
            reason = f"стадия {run.index}: {ex}"
            return (
                None,
                last_reason,
                _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason),
                False,
            )
        except _StageTransient as ex:
            return self._wait_transient(run, prompt_id, ex, last_reason)
        return history, last_reason, None, False

    def _wait_timeout(
        self,
        run: _StageRun,
        prompt_id: str,
        ex: _StageTimeout,
        last_reason: str,
    ) -> tuple[Mapping[str, Any] | None, str, _StageOutcome | None, bool]:
        """Classify a stage timeout by the server trace of the prompt."""
        trace = prompt_trace(run.client, prompt_id)
        if trace == "permanent":
            reason = f"стадия {run.index}: проверка prompt: {ex}"
            return (
                None,
                last_reason,
                _StageOutcome(CubeOutcomeStatus.FAILED, reason=reason),
                False,
            )
        if trace == "absent":
            return None, last_reason, None, True
        reason = f"стадия {run.index}: {ex}"
        return (
            None,
            last_reason,
            _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason, dead=trace == "present"),
            False,
        )

    def _wait_transient(
        self,
        run: _StageRun,
        prompt_id: str,
        ex: _StageTransient,
        last_reason: str,
    ) -> tuple[Mapping[str, Any] | None, str, _StageOutcome | None, bool]:
        """Classify a transient wait error by the server trace of the prompt."""
        reason = f"стадия {run.index}: {ex}"
        trace = prompt_trace(run.client, prompt_id)
        if trace == "permanent":
            detail = f"стадия {run.index}: проверка prompt: {reason}"
            return (
                None,
                reason,
                _StageOutcome(CubeOutcomeStatus.FAILED, reason=detail),
                False,
            )
        if trace == "transient":
            outcome = _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason)
            return None, reason, outcome, False
        if trace == "present":
            return None, reason, None, False
        if trace == "absent":
            return None, reason, None, True
        return (
            None,
            reason,
            _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason),
            False,
        )

    def _extract_stage(
        self,
        run: _StageRun,
        history: Mapping[str, Any],
        prompt_id: str,
        last_reason: str,
    ) -> tuple[_StageOutcome | None, str]:
        """Validate stage outputs and persist completion."""
        try:
            outputs = self._extract_outputs(history, run.stage)
        except _StageTransient as ex:
            reason = f"стадия {run.index}: {ex}"
            return _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason), reason
        saved_outputs = {name: dict(artifact) for name, artifact in outputs.items()}
        run.record.update(status="completed", outputs=saved_outputs, prompt_id=prompt_id)
        run.bucket.update(status="completed", stage=run.index, prompt_id=prompt_id)
        error = self._run_save(
            run,
            f"стадия {run.index} завершена",
            {
                "stage": run.index,
                "status": "completed",
                "prompt_id": prompt_id,
            },
        )
        if error is not None:
            return _StageOutcome(CubeOutcomeStatus.RETRY, reason=error), last_reason
        return _StageOutcome(CubeOutcomeStatus.OK, outputs=outputs), last_reason

    def _reset_stage_prompt(self, run: _StageRun, event: str) -> str | None:
        """Drop a stale prompt id and persist the stage back to submit intent."""
        run.record.pop("prompt_id", None)
        run.record["status"] = "intent"
        run.bucket.update(status="intent")
        run.bucket.pop("prompt_id", None)
        return self._run_save(
            run,
            f"стадия {run.index}: {event}",
            {
                "stage": run.index,
                "intent": "submit",
                "fingerprint": run.stage_fp,
            },
        )

    def _run_save(
        self,
        run: _StageRun,
        reason: str,
        data: Mapping[str, Any],
    ) -> str | None:
        """Save state of a durable stage run through the optional port."""
        return self._save_state(run.context, run.item, run.state, reason, data)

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

    def _health_outcome(self, run: _StageRun, detail: str) -> _StageOutcome:
        """Map a health failure to retry and mark a vanished server lost."""
        reason = f"стадия {run.index}: {detail}"
        block_rent(run.context)
        if server_gone(run.context, run.ref.contract_id):
            contract = run.ref.contract_id
            reason = f"стадия {run.index}: сервер {contract} потерян: {detail}"
            mark_server_lost(run.context, contract, reason)
            clear_server_state(run.state)
            bucket = run.state.get("comfy")
            if isinstance(bucket, dict):
                bucket["server_lost"] = True
            self._run_save(
                run,
                f"стадия {run.index}: сервер потерян",
                {
                    "stage": run.index,
                    "server_lost": True,
                    "contract_id": contract,
                },
            )
        return _StageOutcome(CubeOutcomeStatus.RETRY, reason=reason, dead=True)

    def _wait_history(
        self,
        client: Any,
        prompt_id: str,
        options: _Options,
        on_tick: Callable[[], None] | None = None,
    ) -> Mapping[str, Any]:
        """Poll history until the prompt finishes, times out or health fails."""
        return wait_history(self._clock, self._sleep, client, prompt_id, options, on_tick)

    def _extract_outputs(
        self,
        history: Mapping[str, Any],
        stage: _Stage,
    ) -> dict[str, dict[str, Any]]:
        """Take each declared node's first output file and validate its structure."""
        return extract_outputs(history, stage)


def _transition_recorded(record: Mapping[str, Any]) -> bool:
    """Return whether a transition already ran or a prompt was accepted."""
    if record.get("transition_done") is True or record.get("status") == "submitted":
        return True
    prompt = record.get("prompt_id")
    return isinstance(prompt, str) and bool(prompt.strip())


def _cached_stage_outcome(record: Mapping[str, Any]) -> _StageOutcome | None:
    """Return the saved stage outputs when a stage is already completed."""
    if record.get("status") != "completed":
        return None
    raw_outputs = record.get("outputs")
    if not isinstance(raw_outputs, Mapping):
        return None
    saved = {
        str(name): {str(k): v for k, v in artifact.items()}
        for name, artifact in raw_outputs.items()
        if isinstance(artifact, Mapping)
    }
    return _StageOutcome(CubeOutcomeStatus.OK, outputs=saved)


_PASSPORT = CubePassport(
    name="comfy",
    work_type=WorkType.GENERATE,
    description="Последовательный запуск стадий графов ComfyUI на одном сервере.",
)


__all__ = ["ComfyCube"]
