"""File transition between the encode and sample stages of a ComfyUI job.

The encode graph saves conditioning and latent artifacts into ComfyUI
``output``. The sample graph loads them from ``models/embeddings`` and
``input``, so the sample stage is valid only after the files were moved and
ComfyUI rescanned its loader folders. The cube calls this module before a
stage that declares a ``transition``; a missing source, an unmoved destination
or a loader that does not list the file keeps the item retryable, while a
broken SSH path or a 4xx ComfyUI answer fails it permanently. A reload is
followed by a health backoff, and a repeated transition first proves that the
loaders already see the files instead of restarting a healthy server again.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from content_factory.schemas.cubes.contract import CubeOutcomeStatus
from content_factory.schemas.generator.server import ServerConnection
from content_factory.schemas.generator.ssh import ServerShell
from content_factory.services.cubes._shared import (
    _ArtifactError,
    _ServerRef,
    is_permanent_comfy_error,
)
from content_factory.services.cubes.comfy_stage import _Move, _Transition
from content_factory.services.cubes.server_shell import (
    COMFY_EMBEDDINGS_DIR,
    COMFY_INPUT_DIR,
    COMFY_OUTPUT_DIR,
    ShellError,
    ShellPermanentError,
)

DEFAULT_RELOAD_COMMAND = "supervisorctl restart comfyui"
"""Default restart of the ComfyUI process after a transition with ``reload: true``."""

_RELOAD_TIMEOUT = 120.0
_RELOAD_BASE_DELAY = 1.0
_RELOAD_MAX_DELAY = 10.0
_TRANSITION_KINDS: dict[str, tuple[str, str, str]] = {
    "conditioning": (".safetensors", "ConditioningLoader", "conditioning_name"),
    "latent": (".latent", "LoadLatent", "latent"),
}
_ERROR_LIMIT = 500


@dataclass(frozen=True, slots=True)
class _TransitionOutcome:
    """Verdict of one encode-to-sample transition."""

    status: CubeOutcomeStatus
    reason: str


def apply_transition(
    transition: _Transition,
    ref: _ServerRef,
    client: Any,
    shell: ServerShell,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    reload_timeout: float = _RELOAD_TIMEOUT,
) -> _TransitionOutcome | None:
    """Move encode artifacts, free models and prove the loaders see them.

    Returns:
        ``None`` when the stage may submit, otherwise a failed or retryable
        verdict with its reason.
    """
    try:
        connection = ref.connection()
    except _ArtifactError as ex:
        return _TransitionOutcome(CubeOutcomeStatus.FAILED, str(ex))
    try:
        pending, failure = _pending_moves(transition, connection, shell)
        if failure is not None:
            return failure
        if not pending and transition.reload and transition.moves:
            verified = _verify_loaders(client, transition)
            if verified is None:
                return None
            if verified.status is CubeOutcomeStatus.FAILED:
                return verified
        for move, source in pending:
            shell.move(connection, source, _destination(move))
        failure = _free_client(client)
        if failure is not None:
            return failure
        if transition.reload:
            command = transition.reload_command or DEFAULT_RELOAD_COMMAND
            shell.run(connection, command)
            failure = _wait_ready(client, clock, sleep, reload_timeout)
            if failure is not None:
                return failure
    except ShellError as ex:
        return _shell_failure(ex)
    return _verify_loaders(client, transition)


def _pending_moves(
    transition: _Transition,
    connection: ServerConnection,
    shell: ServerShell,
) -> tuple[list[tuple[_Move, str]], _TransitionOutcome | None]:
    """Return moves with fresh output sources and reject missing artifacts."""
    pending: list[tuple[_Move, str]] = []
    for move in transition.moves:
        destination = _destination(move)
        source = shell.newest(connection, COMFY_OUTPUT_DIR, move.prefix, move.suffix)
        if source is not None:
            pending.append((move, source))
        elif not shell.exists(connection, destination):
            return [], _TransitionOutcome(
                CubeOutcomeStatus.RETRY,
                f"в output нет файла {move.prefix}_*{move.suffix}",
            )
    return pending, None


def _destination(move: _Move) -> str:
    """Return the absolute loader path of one move."""
    root = COMFY_EMBEDDINGS_DIR if move.kind == "conditioning" else COMFY_INPUT_DIR
    return f"{root}/{move.destination}"


def _free_client(client: Any) -> _TransitionOutcome | None:
    """Unload ComfyUI models so loader folder listings are rescanned."""
    free = getattr(client, "free", None)
    if not callable(free):
        return _TransitionOutcome(
            CubeOutcomeStatus.FAILED,
            "клиент ComfyUI не умеет освобождать память перед sample",
        )
    try:
        free()
    except Exception as ex:  # noqa: BLE001 — classify freed memory failure
        return _comfy_failure(ex, "освобождение памяти ComfyUI")
    return None


def _wait_ready(
    client: Any,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    timeout: float,
) -> _TransitionOutcome | None:
    """Poll ``/system_stats`` with exponential backoff after a reload."""
    stats = getattr(client, "system_stats", None)
    if not callable(stats):
        return None
    started = clock()
    delay = _RELOAD_BASE_DELAY
    while True:
        try:
            stats()
            return None
        except Exception as ex:  # noqa: BLE001 — classify a health probe failure
            if is_permanent_comfy_error(ex):
                return _comfy_failure(ex, "проверка здоровья после reload")
            elapsed = clock() - started
            if elapsed >= timeout:
                detail = str(ex)[:_ERROR_LIMIT]
                return _TransitionOutcome(
                    CubeOutcomeStatus.RETRY,
                    f"ComfyUI не поднялся после reload за {timeout:g} с: "
                    f"{type(ex).__name__}: {detail}",
                )
        sleep(delay)
        delay = min(delay * 2, _RELOAD_MAX_DELAY)


def _verify_loaders(client: Any, transition: _Transition) -> _TransitionOutcome | None:
    """Check that every loader combo lists the moved destination file."""
    for move in transition.moves:
        _suffix, node_class, input_name = _TRANSITION_KINDS[move.kind]
        try:
            info = client.object_info(node_class)
        except Exception as ex:  # noqa: BLE001 — classify object_info failure
            return _comfy_failure(ex, f"описание узла {node_class}")
        if not isinstance(info, Mapping) or not info:
            return _TransitionOutcome(
                CubeOutcomeStatus.FAILED,
                f"ComfyUI не знает узел {node_class}",
            )
        options = node_combo_options(info, input_name)
        if move.destination not in options:
            return _TransitionOutcome(
                CubeOutcomeStatus.RETRY,
                f"{node_class} не видит {move.destination}",
            )
    return None


def node_combo_options(info: Mapping[str, Any], input_name: str) -> list[str]:
    """Read combo options from old ``INPUT_TYPES`` and V3 node schemas."""
    inputs = info.get("input")
    if not isinstance(inputs, Mapping):
        return []
    for group in ("required", "optional"):
        group_values = inputs.get(group)
        if not isinstance(group_values, Mapping):
            continue
        spec = group_values.get(input_name)
        if isinstance(spec, list) and spec:
            first = spec[0]
            if isinstance(first, list):
                return [str(value) for value in first]
            if first == "COMBO" and len(spec) > 1 and isinstance(spec[1], Mapping):
                options = spec[1].get("options")
                if isinstance(options, list):
                    return [str(value) for value in options]
    return []


def _shell_failure(error: ShellError) -> _TransitionOutcome:
    """Map one SSH failure to a permanent or retryable verdict."""
    permanent = isinstance(error, ShellPermanentError) or is_permanent_comfy_error(error)
    status = CubeOutcomeStatus.FAILED if permanent else CubeOutcomeStatus.RETRY
    return _TransitionOutcome(status, f"переход encode→sample: {error}")


def _comfy_failure(error: BaseException, stage: str) -> _TransitionOutcome:
    """Map one ComfyUI failure to a permanent or retryable verdict."""
    permanent = is_permanent_comfy_error(error)
    status = CubeOutcomeStatus.FAILED if permanent else CubeOutcomeStatus.RETRY
    detail = str(error)[:_ERROR_LIMIT]
    return _TransitionOutcome(status, f"{stage}: {type(error).__name__}: {detail}")


__all__ = [
    "DEFAULT_RELOAD_COMMAND",
    "_TRANSITION_KINDS",
    "_TransitionOutcome",
    "apply_transition",
    "node_combo_options",
]
