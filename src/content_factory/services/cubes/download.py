"""Download cube: saves declared ComfyUI outputs into the work directory."""

from __future__ import annotations

import contextlib
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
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
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.generator_ports import (
    default_comfy_client,
    output_file,
)
from content_factory.services.cubes.validation import validate_unique_items

_FILE_MODE = 0o644
_TEMP_PREFIX = ".dl-"
_TEMP_SUFFIX = ".tmp"


class _PlanError(Exception):
    """An item input cannot be turned into a safe download plan."""


@dataclass(frozen=True, slots=True)
class _Target:
    """Validated destination of one declared output."""

    name: str
    relative: str
    path: Path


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
        targets.append(_Target(name=raw_name, relative=relative, path=resolved))
    return tuple(targets)


def _plan_item(item: CubeItem, targets: Sequence[_Target]) -> _DownloadPlan:
    """Validate every declared server output of one item before any request."""
    try:
        raw_outputs = item.inputs.get("outputs")
        if not isinstance(raw_outputs, Mapping):
            raise _PlanError("во входе нет словаря outputs")
        top_server = extract_server_ref(item.inputs)
        planned: list[_PlannedOutput] = []
        for target in targets:
            if target.name not in raw_outputs:
                raise _PlanError(f"нет объявленного выхода {target.name!r} во входе")
            raw_artifact = raw_outputs[target.name]
            try:
                artifact = parse_artifact(raw_artifact)
                ref = _output_server(raw_artifact, top_server, target.name)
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
                    destination=target.path,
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
        client_factory: Callable[[ServerConnection], Any] | None = None,
        transport: Any = None,
        client: Any = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Store optional ComfyUI transport ports for hermetic tests."""
        del settings, clock, sleep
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
        contracts = {output.server.contract_id for plan in plans for output in plan.outputs}
        if len(contracts) > 1:
            listed = ", ".join(sorted(contracts))
            raise CubePermanentError(f"в батче смешаны разные server.contract_id: {listed}")
        first = next((output for plan in plans for output in plan.outputs), None)
        if first is None:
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
        try:
            connection = first.server.connection()
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        return self._execute(plans, connection)

    def _execute(
        self,
        plans: Sequence[_DownloadPlan],
        connection: ServerConnection,
    ) -> CubeResult:
        """Download planned items through the resolved ComfyUI transport."""
        client: Any = None
        owned = False
        try:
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
                self._download_item(plan, client)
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

    def _download_item(self, plan: _DownloadPlan, client: Any) -> CubeOutcome:
        """Download every planned output of one item and write it atomically."""
        files: dict[str, str] = {}
        for output in plan.outputs:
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
                    return _outcome(plan.item, CubeOutcomeStatus.FAILED, reason=reason)
                return _outcome(plan.item, CubeOutcomeStatus.RETRY, reason=reason)
            if not isinstance(content, bytes | bytearray):
                return _outcome(
                    plan.item,
                    CubeOutcomeStatus.RETRY,
                    reason=f"скачивание {output.name!r}: ответ не является байтами",
                )
            payload = bytes(content)
            if not payload:
                return _outcome(
                    plan.item,
                    CubeOutcomeStatus.RETRY,
                    reason=f"скачивание {output.name!r}: пустой ответ ComfyUI",
                )
            try:
                _write_atomic(output.destination, payload)
            except Exception as ex:  # noqa: BLE001 — write failure is an item verdict
                return _outcome(
                    plan.item,
                    CubeOutcomeStatus.FAILED,
                    reason=f"запись {output.name!r}: {type(ex).__name__}: {ex}",
                )
            files[output.name] = str(output.destination)
        return _outcome(plan.item, CubeOutcomeStatus.OK, outputs={"files": files})


_PASSPORT = CubePassport(
    name="download",
    work_type=WorkType.GENERATE,
    description="Скачивание объявленных выходов ComfyUI в work_dir атомарной записью.",
)


__all__ = ["DownloadCube"]
