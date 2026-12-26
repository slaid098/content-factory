"""Re-rent a lost GPU server for durable ComfyUI items.

A retained lease normally spans the recipe ticks, but the provider may lose an
instance between them. The server step already saved its normalized rent
profile in item state; the comfy cube uses it to rent a replacement in the
same tick, clears the stale link and lets the stage fingerprints re-run the
encode on the new contract.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from loguru import logger

from content_factory.schemas.cubes.contract import CubeContext, CubeItem, CubeOutcomeStatus
from content_factory.services.cubes._shared import _ArtifactError, _ServerRef, parse_server_ref
from content_factory.services.cubes.state import checkpoint, clear_server_state, load_state

_SERVER_KEYS = (
    "server",
    "server_ref",
    "contract_id",
    "ip",
    "port",
    "gpu",
    "image",
    "ssh_host",
    "ssh_port",
    "ssh_key",
    "retain",
)


@dataclass(frozen=True, slots=True)
class _Renewed:
    """Result of one attempt to rent a replacement for a lost server."""

    ok: bool
    items: tuple[CubeItem, ...] = ()
    ref: _ServerRef | None = None
    reason: str = ""
    failed: bool = False


def renew_server(
    context: CubeContext,
    items: Sequence[CubeItem],
    *,
    settings: Any,
    provider: Any,
    journal: Any,
    transport: Any,
    client_factory: Any,
    sleep: Any,
    clock: Any,
) -> _Renewed:
    """Rent a replacement server from the profile saved by the server step."""
    profile = _saved_profile(items)
    if profile is None:
        return _Renewed(False, reason="нет сохранённого профиля аренды для переаренды")
    _allow_rent(context)
    from content_factory.services.cubes.server import ServerCube

    cube = ServerCube(
        settings,
        provider=provider,
        journal=journal,
        transport=transport,
        client_factory=client_factory,
        sleep=sleep,
        clock=clock,
    )
    result = cube.run(
        tuple(_fresh_item(item) for item in items),
        {"profile": profile},
        context=context,
    )
    first = result.outcomes[0] if result.outcomes else None
    if first is None or first.status is not CubeOutcomeStatus.OK:
        return _Renewed(
            False,
            reason=(first.reason if first is not None else "переаренда не дала результата") or "",
            failed=first is not None and first.status is CubeOutcomeStatus.FAILED,
        )
    try:
        ref = _link_ref(first.outputs.get("server"))
    except _ArtifactError as ex:
        return _Renewed(False, reason=str(ex))
    return _persist(context, items, ref, profile)


def _saved_profile(items: Sequence[CubeItem]) -> Mapping[str, Any] | None:
    """Return the shared saved rent profile of every item, if present."""
    profiles: list[Mapping[str, Any]] = []
    for item in items:
        raw = load_state(item).get("server_profile")
        if not isinstance(raw, Mapping) or not raw:
            return None
        profiles.append(raw)
    if not profiles:
        return None
    first = profiles[0]
    return first if all(profile == first for profile in profiles) else None


def _fresh_item(item: CubeItem) -> CubeItem:
    """Return a copy without the stale server link in inputs or state."""
    inputs = {key: value for key, value in item.inputs.items() if key not in _SERVER_KEYS}
    state = _clean_state(load_state(item))
    return item.model_copy(update={"inputs": inputs, "state": state})


def _clean_state(state: dict[str, Any]) -> dict[str, Any]:
    """Drop a stale link and its loss marker but keep the saved profile."""
    clear_server_state(state)
    bucket = state.get("comfy")
    if isinstance(bucket, dict):
        bucket.pop("server_lost", None)
    return state


def _allow_rent(context: CubeContext) -> None:
    """Lift the lost-server rent block for one replacement rental."""
    method = getattr(context.servers, "allow_renewal", None)
    if callable(method):
        method()


def _link_ref(raw: object) -> _ServerRef:
    """Parse the server link returned by the rental cube."""
    ref = parse_server_ref(raw)
    if ref is None:
        raise _ArtifactError("переаренда не вернула ссылку на сервер")
    return ref


def _persist(
    context: CubeContext,
    items: Sequence[CubeItem],
    ref: _ServerRef,
    profile: Mapping[str, Any],
) -> _Renewed:
    """Save the replacement link into every item and return updated copies."""
    link = ref.link(full=True)
    renewed: list[CubeItem] = []
    for item in items:
        state = _clean_state(load_state(item))
        state["server"] = dict(link)
        state["server_profile"] = dict(profile)
        try:
            saved = checkpoint(
                context,
                item.key,
                state,
                reason="сервер переарендован",
                data={"server": dict(link), "contract_id": ref.contract_id},
            )
        except Exception as ex:  # noqa: BLE001 — a lost checkpoint is a retry
            return _Renewed(False, reason=f"не удалось сохранить новую аренду: {ex}")
        if not saved:
            return _Renewed(False, reason="состояние элемента не сохранено после переаренды")
        renewed.append(item.model_copy(update={"state": state}))
    logger.bind(contract_id=ref.contract_id).info(
        "Потерянный сервер заменён арендой {}", ref.contract_id
    )
    return _Renewed(True, items=tuple(renewed), ref=ref)


__all__ = ["_Renewed", "renew_server"]
