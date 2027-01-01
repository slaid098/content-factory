"""Download cube: saves declared ComfyUI outputs into the work directory."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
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
from content_factory.services.cubes._shared import (
    _Artifact,
    _ArtifactError,
    _ServerRef,
    extract_server_ref,
    is_permanent_comfy_error,
    parse_artifact,
    parse_server_ref,
    resolve_client,
    resolve_destination,
    validate_destination,
)
from content_factory.services.cubes.adoption import adopt_server, parse_link, probe_ref_health
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.generator_ports import (
    default_comfy_client,
    output_file,
)
from content_factory.services.cubes.state import (
    checkpoint,
    clear_server_state,
    load_state,
    release_server,
    server_busy,
)
from content_factory.services.cubes.validation import validate_unique_items

_FILE_MODE = 0o644
_TEMP_PREFIX = ".dl-"
_TEMP_SUFFIX = ".tmp"
_KEY_TOKEN = "{key}"


class _PlanError(Exception):
    """An item input cannot be turned into a safe download plan."""


@dataclass(frozen=True, slots=True)
class _Target:
    """Validated destination template of one declared output."""

    name: str
    relative: str
    root: Path
    path: Path | None


@dataclass(frozen=True, slots=True)
class _PlannedOutput:
    """One validated output ready to download."""

    name: str
    artifact: _Artifact
    destination: Path
    server: _ServerRef


@dataclass(frozen=True, slots=True)
class _DownloadPlan:
    """All outputs of one item or its input error."""

    item: CubeItem
    outputs: tuple[_PlannedOutput, ...] = ()
    error: str | None = None


def _work_root(work_dir: Path) -> Path:
    """Resolve the work directory that contains every configured destination."""
    try:
        return work_dir.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise CubePermanentError(f"work_dir: {ex}") from ex


def _parse_targets(
    config: Mapping[str, Any],
    context: CubeContext,
) -> tuple[_Target, ...]:
    """Validate configured output destinations and their containment."""
    unknown = sorted(str(key) for key in config if key != "outputs")
    if unknown:
        raise CubePermanentError(f"config кубика download: неизвестные ключи {', '.join(unknown)}")
    raw_outputs = config.get("outputs")
    if not isinstance(raw_outputs, Mapping) or not raw_outputs:
        raise CubePermanentError("config.outputs кубика download должен быть непустым словарём")
    root = _work_root(context.work_dir)
    seen_relative: set[str] = set()
    seen_resolved: set[Path] = set()
    targets: list[_Target] = []
    for raw_name, raw_destination in raw_outputs.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise CubePermanentError("имя выхода в config.outputs должно быть непустой строкой")
        try:
            relative = validate_destination(raw_destination)
        except _ArtifactError as ex:
            raise CubePermanentError(f"config.outputs[{raw_name!r}]: {ex}") from ex
        _validate_placeholders(relative, raw_name)
        if relative in seen_relative:
            raise CubePermanentError(f"config.outputs: повтор пути назначения {relative!r}")
        seen_relative.add(relative)
        try:
            resolved = resolve_destination(context.work_dir, relative)
        except _ArtifactError as ex:
            raise CubePermanentError(f"config.outputs[{raw_name!r}]: {ex}") from ex
        if resolved in seen_resolved:
            raise CubePermanentError(f"config.outputs: повтор пути назначения {relative!r}")
        seen_resolved.add(resolved)
        has_key = _KEY_TOKEN in relative
        targets.append(
            _Target(
                name=raw_name,
                relative=relative,
                root=root,
                path=None if has_key else resolved,
            )
        )
    return tuple(targets)


def _validate_placeholders(relative: str, name: str) -> None:
    """Reject template braces other than the supported ``{key}`` token."""
    stripped = relative.replace(_KEY_TOKEN, "")
    if "{" in stripped or "}" in stripped:
        raise CubePermanentError(
            f"config.outputs[{name!r}]: неизвестный плейсхолдер в {relative!r}, "
            f"поддерживается только {_KEY_TOKEN}"
        )


def _target_path(target: _Target, item_key: str) -> Path:
    """Resolve the destination of one output for one item key."""
    if target.path is not None:
        return target.path
    key = _safe_key(item_key)
    try:
        relative = validate_destination(target.relative.replace(_KEY_TOKEN, key))
    except _ArtifactError as ex:
        raise _PlanError(f"подстановка ключа {item_key!r} в {target.name!r}: {ex}") from ex
    try:
        return resolve_destination(target.root, relative)
    except _ArtifactError as ex:
        raise _PlanError(f"подстановка ключа {item_key!r} в {target.name!r}: {ex}") from ex


def _safe_key(item_key: str) -> str:
    """Return the item key as one safe path segment or reject it."""
    if not isinstance(item_key, str) or not item_key.strip():
        raise _PlanError("ключ элемента для {key} не может быть пустым")
    if "\x00" in item_key:
        raise _PlanError(f"ключ элемента {item_key!r} содержит NUL")
    if "/" in item_key or "\\" in item_key:
        raise _PlanError(f"ключ элемента {item_key!r} не может содержать разделители пути")
    if ".." in item_key:
        raise _PlanError(f"ключ элемента {item_key!r} не может содержать '..'")
    if Path(item_key).is_absolute():
        raise _PlanError(f"ключ элемента {item_key!r} не может быть абсолютным путём")
    return item_key


def _plan_item(item: CubeItem, targets: Sequence[_Target]) -> _DownloadPlan:
    """Validate every declared server output of one item before any request."""
    try:
        raw_outputs = item.inputs.get("outputs")
        if not isinstance(raw_outputs, Mapping):
            raise _PlanError("во входе нет словаря outputs")
        top_server = extract_server_ref(item.inputs)
        if top_server is None:
            raw_state = getattr(item, "state", None)
            if isinstance(raw_state, Mapping) and raw_state:
                top_server = extract_server_ref({"state": raw_state})
        planned: list[_PlannedOutput] = []
        for target in targets:
            if target.name not in raw_outputs:
                raise _PlanError(f"нет объявленного выхода {target.name!r} во входе")
            raw_artifact = raw_outputs[target.name]
            try:
                artifact = parse_artifact(raw_artifact)
                ref = _output_server(raw_artifact, top_server, target.name)
                destination = _target_path(target, item.key)
            except _ArtifactError as ex:
                raise _PlanError(str(ex)) from ex
            try:
                ref.connection()
            except _ArtifactError as ex:
                raise _PlanError(str(ex)) from ex
            planned.append(
                _PlannedOutput(
                    name=target.name,
                    artifact=artifact,
                    destination=destination,
                    server=ref,
                )
            )
        return _DownloadPlan(item=item, outputs=tuple(planned))
    except (_ArtifactError, _PlanError) as ex:
        return _DownloadPlan(item=item, error=str(ex))


def _output_server(
    raw_artifact: object,
    top_server: _ServerRef | None,
    name: str,
) -> _ServerRef:
    """Resolve the server link of one output and check it matches the batch."""
    raw_server: object = None
    if isinstance(raw_artifact, Mapping):
        raw_server = raw_artifact.get("server")
        if raw_server is None:
            raw_server = raw_artifact.get("server_ref")
    if raw_server is not None:
        ref = parse_server_ref(raw_server)
        if ref is None:
            raise _ArtifactError(f"у выхода {name!r} нет ссылки на сервер")
        if top_server is not None and ref.contract_id != top_server.contract_id:
            raise _ArtifactError(f"у выхода {name!r} другой server.contract_id {ref.contract_id!r}")
        return ref
    if top_server is None:
        raise _ArtifactError(f"у выхода {name!r} нет ссылки на сервер")
    return top_server


def _plan_satisfied(plan: _DownloadPlan) -> bool:
    """Return whether every declared output is already durable on disk."""
    if plan.error is not None or not plan.outputs:
        return False
    state = load_state(plan.item)
    records = state.get("downloads")
    if not isinstance(records, Mapping):
        return False
    for output in plan.outputs:
        record = records.get(output.name)
        if _completed_ok(record, output) or _intent_recovered(record, output):
            continue
        return False
    return True


def _write_atomic(destination: Path, content: bytes) -> None:
    """Write *content* next to *destination* and swap it atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=_TEMP_PREFIX,
        suffix=_TEMP_SUFFIX,
        dir=destination.parent,
    )
    temp_path = Path(temp_name)
    try:
        handle = os.fdopen(descriptor, "wb")
        descriptor = -1
        with handle:
            handle.write(content)
        temp_path.chmod(_FILE_MODE)
        os.replace(temp_path, destination)  # noqa: PTH105 - контракт: os.replace
    finally:
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)


class DownloadCube:
    """Generator cube that downloads declared ComfyUI outputs into work_dir."""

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
    ) -> None:
        """Store optional ComfyUI transport ports for hermetic tests."""
        del clock, sleep
        self._settings = settings
        self._provider = provider
        self._journal = journal
        self._client_factory = client_factory
        self._transport = transport
        self._client = client

    @property
    def passport(self) -> CubePassport:
        """Passport of the download cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate destinations and inputs, then download declared outputs."""
        validate_unique_items(items)
        if not isinstance(config, Mapping):
            raise CubePermanentError("config кубика download должен быть словарём")
        targets = _parse_targets(config, context)
        if not items:
            return CubeResult(outcomes=())
        plans = [_plan_item(item, targets) for item in items]
        self._validate_contracts(plans)
        first = next((output for plan in plans for output in plan.outputs), None)
        if first is None:
            return self._no_outputs(plans)
        return self._run_plans(plans, first.server, context)

    def _validate_contracts(self, plans: Sequence[_DownloadPlan]) -> None:
        """Reject a batch that mixes outputs of several server contracts."""
        contracts = {output.server.contract_id for plan in plans for output in plan.outputs}
        if len(contracts) > 1:
            listed = ", ".join(sorted(contracts))
            raise CubePermanentError(f"в батче смешаны разные server.contract_id: {listed}")

    def _no_outputs(self, plans: Sequence[_DownloadPlan]) -> CubeResult:
        """Return a failed outcome for every item that declared no outputs."""
        return CubeResult(
            outcomes=tuple(
                _outcome(
                    plan.item,
                    CubeOutcomeStatus.FAILED,
                    reason=plan.error or "нет файлов для скачивания",
                )
                for plan in plans
            )
        )

    def _run_plans(
        self,
        plans: Sequence[_DownloadPlan],
        chosen: _ServerRef,
        context: CubeContext,
    ) -> CubeResult:
        """Adopt the persisted server when needed and execute the plans."""
        if context.state is not None and all(_plan_satisfied(plan) for plan in plans):
            if context.servers is not None:
                adopt_server(
                    context,
                    chosen,
                    provider=self._provider,
                    journal=self._journal,
                    settings=self._settings,
                    block_on_fail=False,
                )
            return self._finish(plans, None, context, chosen)
        if context.servers is not None:
            adopted = adopt_server(
                context,
                chosen,
                provider=self._provider,
                journal=self._journal,
                health=self._health_probe(),
                settings=self._settings,
            )
            if not adopted.ok:
                return self._adoption_failure(context, plans, adopted)
            if adopted.link is not None:
                with contextlib.suppress(_ArtifactError):
                    chosen = parse_link(adopted.link)
        return self._finish(plans, self._connection(chosen), context, chosen)

    def _finish(
        self,
        plans: Sequence[_DownloadPlan],
        connection: ServerConnection | None,
        context: CubeContext,
        chosen: _ServerRef,
    ) -> CubeResult:
        """Execute the plans and release the lease once no other item needs it."""
        result = self._execute(plans, connection, context)
        complete = all(outcome.status is CubeOutcomeStatus.OK for outcome in result.outcomes)
        if (
            complete
            and context.servers is not None
            and not server_busy(context, chosen.contract_id)
        ):
            release_server(context, chosen.contract_id, reason="выходы скачаны")
        return result

    def _health_probe(self) -> Callable[[_ServerRef], bool]:
        """Build the persisted-link health probe using this cube's transport."""
        return lambda ref: probe_ref_health(
            ref,
            transport=self._transport,
            client=self._client,
            client_factory=self._client_factory,
        )

    def _adoption_failure(
        self,
        context: CubeContext,
        plans: Sequence[_DownloadPlan],
        adopted: Any,
    ) -> CubeResult:
        """Map a failed server adoption to failed or retry item outcomes."""
        if adopted.status == "lost":
            self._drop_lost_state(context, plans, adopted.reason)
        status = CubeOutcomeStatus.FAILED if adopted.status == "failed" else CubeOutcomeStatus.RETRY
        reason = adopted.reason or "сервер недоступен"
        return CubeResult(
            outcomes=tuple(
                _outcome(
                    plan.item,
                    CubeOutcomeStatus.FAILED if plan.error is not None else status,
                    reason=plan.error if plan.error is not None else reason,
                )
                for plan in plans
            )
        )

    def _connection(self, chosen: _ServerRef) -> ServerConnection:
        """Build a full server connection or raise a permanent cube error."""
        try:
            return chosen.connection()
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex

    def _drop_lost_state(
        self,
        context: CubeContext,
        plans: Sequence[_DownloadPlan],
        reason: str,
    ) -> None:
        """Clear a lost server link and leave a retry marker in item state."""
        for plan in plans:
            state = load_state(plan.item)
            clear_server_state(state)
            state["server_lost"] = True
            try:
                checkpoint(
                    context,
                    plan.item.key,
                    state,
                    reason="сервер потерян",
                    data={"server_lost": True, "reason": reason},
                )
            except Exception as ex:  # noqa: BLE001 — loss outcome stays retry
                logger.bind(
                    item=plan.item.key,
                    error=str(ex),
                    error_type=type(ex).__name__,
                ).warning("Не удалось сохранить отметку потерянного сервера: {}", ex)
                continue

    def _execute(
        self,
        plans: Sequence[_DownloadPlan],
        connection: ServerConnection | None,
        context: CubeContext,
    ) -> CubeResult:
        """Download planned items through the resolved ComfyUI transport."""
        client: Any = None
        owned = False
        try:
            if connection is not None:
                try:
                    client, owned = resolve_client(
                        self._transport,
                        self._client,
                        self._client_factory,
                        connection,
                        marker="download",
                        default_factory=default_comfy_client,
                    )
                except Exception as ex:  # noqa: BLE001 — unavailable ComfyUI is explicit
                    reason = f"ComfyUI недоступен: {type(ex).__name__}: {ex}"
                    permanent = is_permanent_comfy_error(ex)
                    return CubeResult(
                        outcomes=tuple(
                            _outcome(plan.item, CubeOutcomeStatus.FAILED, reason=plan.error)
                            if plan.error is not None
                            else _outcome(
                                plan.item,
                                CubeOutcomeStatus.FAILED if permanent else CubeOutcomeStatus.RETRY,
                                reason=reason,
                            )
                            for plan in plans
                        )
                    )
            collected = [
                self._download_item(plan, client, context)
                if plan.error is None
                else _outcome(plan.item, CubeOutcomeStatus.FAILED, reason=plan.error)
                for plan in plans
            ]
            return CubeResult(outcomes=tuple(collected))
        finally:
            if owned and client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()

    def _download_item(
        self,
        plan: _DownloadPlan,
        client: Any,
        context: CubeContext,
    ) -> CubeOutcome:
        """Download every planned output, atomically and resumably in a worker.

        A single declared output is also exposed as ``media`` so the next local
        step (check, stash) can take the file without rebuilding its keyed name.
        """
        files: dict[str, str] = {}
        durable = context.state is not None
        state = load_state(plan.item) if durable else {}
        records = _records(state) if durable else {}
        for output in plan.outputs:
            failure = (
                self._download_durable(plan, output, client, context, state, records)
                if durable
                else self._download_legacy(plan, output, client)
            )
            if failure is not None:
                return failure
            files[output.name] = str(output.destination)
        outputs: dict[str, Any] = {"files": files}
        if len(files) == 1:
            outputs["media"] = next(iter(files.values()))
        return _outcome(plan.item, CubeOutcomeStatus.OK, outputs=outputs)

    def _download_legacy(
        self,
        plan: _DownloadPlan,
        output: _PlannedOutput,
        client: Any,
    ) -> CubeOutcome | None:
        """Download one output without durable state, returning failure only."""
        payload, failure = _fetch(plan, output, client)
        if failure is not None:
            return failure
        try:
            _write_atomic(output.destination, payload)
        except Exception as ex:  # noqa: BLE001 — write failure is an item verdict
            return _outcome(
                plan.item,
                CubeOutcomeStatus.FAILED,
                reason=f"запись {output.name!r}: {type(ex).__name__}: {ex}",
            )
        return None

    def _download_durable(
        self,
        plan: _DownloadPlan,
        output: _PlannedOutput,
        client: Any,
        context: CubeContext,
        state: dict[str, Any],
        records: dict[str, Any],
    ) -> CubeOutcome | None:
        """Resume or perform one output with a durable intent and completion."""
        _cleanup_temps(output.destination.parent)
        record = records.get(output.name)
        if _completed_ok(record, output):
            return None
        if _intent_recovered(record, output):
            record = _completed_record(
                output,
                _signature(output.destination),
                _file_digest(output.destination),
            )
            records[output.name] = record
            error = self._save_record(
                context, plan, state, records, output, record, "скачивание уже записано"
            )
            if error is not None:
                return _outcome(plan.item, CubeOutcomeStatus.RETRY, reason=error)
            return None
        prior = _signature(output.destination)
        record = _intent_record(output, prior)
        records[output.name] = record
        error = self._save_record(
            context, plan, state, records, output, record, "намерение скачать"
        )
        if error is not None:
            return _outcome(plan.item, CubeOutcomeStatus.RETRY, reason=error)
        payload, failure = _fetch(plan, output, client)
        if failure is not None:
            return failure
        try:
            _write_atomic(output.destination, payload)
        except Exception as ex:  # noqa: BLE001 — write failure is an item verdict
            return _outcome(
                plan.item,
                CubeOutcomeStatus.FAILED,
                reason=f"запись {output.name!r}: {type(ex).__name__}: {ex}",
            )
        _cleanup_temps(output.destination.parent)
        record = _completed_record(
            output,
            _signature(output.destination),
            hashlib.sha256(payload).hexdigest(),
        )
        records[output.name] = record
        error = self._save_record(context, plan, state, records, output, record, "файл скачан")
        if error is not None:
            return _outcome(plan.item, CubeOutcomeStatus.RETRY, reason=error)
        return None

    def _save_record(
        self,
        context: CubeContext,
        plan: _DownloadPlan,
        state: dict[str, Any],
        records: dict[str, Any],
        output: _PlannedOutput,
        record: Mapping[str, Any],
        reason: str,
    ) -> str | None:
        """Persist one exact download record and return an error text."""
        records[output.name] = dict(record)
        state["downloads"] = records
        try:
            saved = checkpoint(
                context,
                plan.item.key,
                state,
                reason=reason,
                data={"output": output.name, "path": str(output.destination)},
            )
        except Exception as ex:  # noqa: BLE001 — checkpoint failure is a retry
            return f"не удалось сохранить состояние скачивания: {type(ex).__name__}: {ex}"
        if not saved:
            return "состояние элемента не сохранено: аренда элемента потеряна"
        return None


def _fetch(
    plan: _DownloadPlan,
    output: _PlannedOutput,
    client: Any,
) -> tuple[bytes, CubeOutcome | None]:
    """Download one declared output and map transport failures to outcomes."""
    target = output_file(
        output.artifact.filename,
        output.artifact.subfolder,
        output.artifact.type,
    )
    try:
        content = client.download(target)
    except Exception as ex:  # noqa: BLE001 — classify transport failures
        reason = f"скачивание {output.name!r}: {type(ex).__name__}: {ex}"
        if is_permanent_comfy_error(ex):
            return b"", _outcome(plan.item, CubeOutcomeStatus.FAILED, reason=reason)
        return b"", _outcome(plan.item, CubeOutcomeStatus.RETRY, reason=reason)
    if not isinstance(content, bytes | bytearray):
        return b"", _outcome(
            plan.item,
            CubeOutcomeStatus.RETRY,
            reason=f"скачивание {output.name!r}: ответ не является байтами",
        )
    payload = bytes(content)
    if not payload:
        return b"", _outcome(
            plan.item,
            CubeOutcomeStatus.RETRY,
            reason=f"скачивание {output.name!r}: пустой ответ ComfyUI",
        )
    return payload, None


def _records(state: dict[str, Any]) -> dict[str, Any]:
    """Return the mutable per-output download records of durable state."""
    raw = state.get("downloads")
    if isinstance(raw, dict):
        return raw
    records: dict[str, Any] = {}
    state["downloads"] = records
    return records


def _artifact_map(output: _PlannedOutput) -> dict[str, str]:
    """Return the artifact identity stored in download records."""
    return {
        "filename": output.artifact.filename,
        "subfolder": output.artifact.subfolder,
        "type": output.artifact.type,
    }


def _signature(path: Path) -> tuple[int, int, int] | None:
    """Return the filesystem signature of *path* or ``None`` when absent."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return (stat.st_size, stat.st_mtime_ns, stat.st_ino)


def _record_matches(record: object, output: _PlannedOutput) -> bool:
    """Return whether a stored record belongs to the current output."""
    if not isinstance(record, Mapping):
        return False
    return record.get("destination") == str(output.destination) and record.get(
        "artifact"
    ) == _artifact_map(output)


def _completed_ok(record: object, output: _PlannedOutput) -> bool:
    """Return whether a completed record proves the destination is valid."""
    if not _record_matches(record, output) or not isinstance(record, Mapping):
        return False
    if record.get("status") != "completed":
        return False
    signature = _signature(output.destination)
    if signature is None or signature[0] <= 0:
        return False
    size = record.get("size")
    if isinstance(size, int) and size != signature[0]:
        return False
    digest = record.get("sha256")
    if isinstance(digest, str) and digest:
        return _file_digest(output.destination) == digest
    return True


def _intent_recovered(record: object, output: _PlannedOutput) -> bool:
    """Return whether a crash happened after atomic replace and before state."""
    if not _record_matches(record, output) or not isinstance(record, Mapping):
        return False
    if record.get("status") != "intent":
        return False
    signature = _signature(output.destination)
    if signature is None or signature[0] <= 0:
        return False
    prior = record.get("prior")
    prior_tuple = tuple(prior) if isinstance(prior, list | tuple) and prior else None
    return signature != prior_tuple


def _intent_record(
    output: _PlannedOutput,
    prior: tuple[int, int, int] | None,
) -> dict[str, Any]:
    """Build the durable intent written before downloading one output."""
    return {
        "status": "intent",
        "destination": str(output.destination),
        "artifact": _artifact_map(output),
        "prior": None if prior is None else list(prior),
    }


def _completed_record(
    output: _PlannedOutput,
    signature: tuple[int, int, int] | None,
    digest: str | None = None,
) -> dict[str, Any]:
    """Build the durable completed marker of one downloaded output."""
    return {
        "status": "completed",
        "destination": str(output.destination),
        "artifact": _artifact_map(output),
        "size": None if signature is None else signature[0],
        "sha256": digest,
    }


def _file_digest(path: Path) -> str | None:
    """Return the SHA-256 digest of *path*, or ``None`` when unreadable."""
    try:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
    except OSError:
        return None
    return hasher.hexdigest()


def _cleanup_temps(directory: Path) -> None:
    """Remove leftover ``.dl-*.tmp`` files of interrupted downloads."""
    try:
        children = list(directory.iterdir())
    except OSError:
        return
    for path in children:
        if path.name.startswith(_TEMP_PREFIX) and path.name.endswith(_TEMP_SUFFIX):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


_PASSPORT = CubePassport(
    name="download",
    work_type=WorkType.GENERATE,
    description=(
        "Скачивание объявленных выходов ComfyUI в work_dir атомарной записью; "
        "имя пути может содержать {key} от ключа элемента."
    ),
)


__all__ = ["DownloadCube"]
