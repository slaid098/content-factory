"""Durable state checkpointing shared by generator cubes.

The GPU worker puts an optional :class:`ItemStatePort` and a per-pass server
tracker into :class:`~content_factory.schemas.cubes.contract.CubeContext`.
Cubes use the helpers here to write an intent before an external call and to
register a server they rent or adopt. Without those ports the cubes stay
stateless for direct tests and non-GPU recipes.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from loguru import logger

from content_factory.db import audio_rotation as audio_rotation_db
from content_factory.db import production_items as queue
from content_factory.db import production_state
from content_factory.db import text_bank as text_bank_db
from content_factory.db.item_store import EVENT_STATE
from content_factory.exceptions.cubes import CubeTransientError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.schemas.database.port import Connection
from content_factory.services.cubes._shared import (
    _ServerRef,
    extract_server_ref,
    parse_server_ref,
)

STATE_SAVE_EVENT = EVENT_STATE
DEFAULT_REASON = "сохранение состояния элемента"


class ItemStatePort:
    """Checkpoint durable state of the currently claimed batch of one pass."""

    __slots__ = ("_connection", "_now", "_owner", "_rows")

    def __init__(
        self,
        *,
        _connection: Connection | None = None,
        _rows: Mapping[str, queue.ProductionItem] | None = None,
        _owner: str = "",
        _now: datetime | None = None,
    ) -> None:
        """Create an unbound state port; bind binds it to one claimed batch."""
        self._connection = _connection
        self._rows = {} if _rows is None else dict(_rows)
        self._owner = _owner
        self._now = _now

    def bind(
        self,
        connection: Connection,
        rows: Sequence[queue.ProductionItem],
        *,
        owner: str,
        now: datetime,
    ) -> None:
        """Bind the port to the claimed rows of the cube batch."""
        self._connection = connection
        self._rows = {row.item_key: row for row in rows}
        self._owner = owner
        self._now = now

    @property
    def connection(self) -> Connection | None:
        """Return the connection bound to the current batch, if any."""
        return self._connection

    @property
    def now(self) -> datetime | None:
        """Return the pass timestamp bound to the current batch, if any."""
        return self._now

    @property
    def text_bank(self) -> text_bank_db.TextBankStore | None:
        """Return the text bank adapter bound to the current batch, if any."""
        connection = self._connection
        return None if connection is None else text_bank_db.TextBankStore(connection)

    @property
    def audio_rotation(self) -> audio_rotation_db.AudioRotationStore | None:
        """Return the music rotation adapter bound to the current batch, if any."""
        connection = self._connection
        return None if connection is None else audio_rotation_db.AudioRotationStore(connection)

    def release(self) -> None:
        """Drop the binding after the cube batch finishes."""
        self._connection = None
        self._rows = {}
        self._owner = ""
        self._now = None

    def contract_busy(self, contract_id: str) -> bool:
        """Return whether another unfinished item still references the server."""
        connection = self._connection
        if connection is None:
            return False
        exclude = {(row.profile_id, row.variant_id, row.item_key) for row in self._rows.values()}
        return production_state.contract_in_use(connection, contract_id, exclude=exclude)

    def rewind_contract(self, contract_id: str, *, reason: str = DEFAULT_REASON) -> int:
        """Return completed rows that produced *contract_id* to the queue."""
        connection = self._connection
        now = self._now
        if connection is None or now is None:
            return 0
        total = 0
        try:
            for row in self._rows.values():
                total += queue.rewind_contract(
                    connection,
                    profile_id=row.profile_id,
                    variant_id=row.variant_id,
                    item_key=row.item_key,
                    contract_id=contract_id,
                    now=now,
                    reason=reason,
                )
            if total:
                connection.commit()
        except Exception:
            with contextlib.suppress(Exception):
                connection.rollback()
            raise
        return total

    def checkpoint(
        self,
        item_key: str,
        state: Mapping[str, Any],
        *,
        reason: str = DEFAULT_REASON,
        event: str = STATE_SAVE_EVENT,
        data: Mapping[str, Any] | None = None,
    ) -> bool:
        """Persist *state* of one claimed item and commit it immediately."""
        row = self._rows.get(item_key)
        connection = self._connection
        now = self._now
        if row is None or connection is None or now is None:
            return False
        payload = {"state": copy.deepcopy(dict(state))}
        if data is not None:
            payload.update(dict(data))
        try:
            changed = queue.update_state(
                connection,
                profile_id=row.profile_id,
                variant_id=row.variant_id,
                item_key=row.item_key,
                step_id=row.step_id,
                owner=self._owner,
                now=now,
                state=state,
                reason=reason or DEFAULT_REASON,
                event=event,
                data=payload,
            )
            if changed:
                connection.commit()
            else:
                connection.rollback()
        except Exception as ex:  # noqa: BLE001 — DB errors are transient for the item
            with contextlib.suppress(Exception):
                connection.rollback()
            raise CubeTransientError(
                f"не удалось сохранить состояние элемента {item_key!r}: {ex}"
            ) from ex
        return bool(changed)


def load_state(item: CubeItem) -> dict[str, Any]:
    """Return a mutable detached copy of the durable state of *item*."""
    state = getattr(item, "state", None)
    if isinstance(state, Mapping):
        return copy.deepcopy({str(key): value for key, value in state.items()})
    return {}


def checkpoint(
    context: CubeContext,
    item_key: str,
    state: Mapping[str, Any],
    *,
    reason: str,
    event: str = STATE_SAVE_EVENT,
    data: Mapping[str, Any] | None = None,
) -> bool:
    """Persist *state* for one item through the optional context port."""
    port = context.state
    if port is None:
        return True
    method = getattr(port, "checkpoint", None)
    if callable(method):
        result = method(
            item_key,
            state,
            reason=reason,
            event=event,
            data=None if data is None else dict(data),
        )
    elif callable(port):
        result = port(item_key, state, reason=reason, event=event, data=data)
    else:
        return False
    return result is not False


def item_server_ref(item: CubeItem) -> _ServerRef | None:
    """Read a server reference from item inputs first, then from its state."""
    ref = extract_server_ref(item.inputs)
    if ref is not None:
        return ref
    state = getattr(item, "state", None)
    if isinstance(state, Mapping):
        return extract_server_ref(state)
    return None


def current_server_ref(context: CubeContext) -> _ServerRef | None:
    """Return the pass server registered in the context tracker, if any."""
    tracker = context.servers
    if tracker is None:
        return None
    current = getattr(tracker, "current_ref", None)
    if not callable(current):
        return None
    try:
        raw = current()
    except Exception:  # noqa: BLE001 — tracking is best-effort for pure cubes
        return None
    if raw is None:
        return None
    if isinstance(raw, _ServerRef):
        return raw
    try:
        return parse_server_ref(raw)
    except Exception:  # noqa: BLE001 — a broken tracker link behaves as absent
        return None


def record_server(
    context: CubeContext,
    ref: _ServerRef | Mapping[str, Any],
    *,
    provider: Any = None,
    journal: Any = None,
    session: Any = None,
    adopted: bool = True,
    server_id: str | None = None,
    link: Mapping[str, Any] | None = None,
    primary: bool = True,
    validated: bool = True,
    retain: bool | None = None,
) -> None:
    """Register a rented or adopted server in the per-pass tracker."""
    tracker = context.servers
    if tracker is None:
        return
    configure = getattr(tracker, "_configure", None)
    if callable(configure):
        with contextlib.suppress(Exception):
            configure(provider=provider, journal=journal)
    method = getattr(tracker, "record_link", None)
    if not callable(method):
        return
    payload = dict(link) if link is not None else None
    if payload is None:
        parsed = ref if isinstance(ref, _ServerRef) else parse_server_ref(ref)
        if parsed is None:
            return
        payload = parsed.link(full=True)
        if server_id is not None:
            payload["server_id"] = server_id
    method(
        payload,
        provider=provider,
        journal=journal,
        session=session,
        adopted=adopted,
        server_id=server_id,
        primary=primary,
        validated=validated,
        retain=retain,
    )


def record_session(context: CubeContext, session: Any) -> None:
    """Register a rental session before it opens so a failed open is torn down."""
    tracker = context.servers
    if tracker is None or session is None:
        return
    method = getattr(tracker, "record_session", None)
    if callable(method):
        method(session)


def block_rent(context: CubeContext) -> None:
    """Forbid another server rental during the current pass."""
    tracker = context.servers
    if tracker is None:
        return
    method = getattr(tracker, "block_rent", None)
    if callable(method):
        method()


def forget_server(context: CubeContext, contract_id: str) -> None:
    """Drop a lost server from the pass tracker so it is not reused."""
    tracker = context.servers
    if tracker is None:
        return
    method = getattr(tracker, "forget", None)
    if callable(method):
        method(contract_id)


def _lease_of(tracker: Any) -> Any:
    """Return the lease helper of a pass tracker, when present."""
    return getattr(tracker, "lease", None)


def allow_renewal(
    context: CubeContext,
    contract_id: str,
    *,
    ttl: float | None = None,
) -> bool:
    """Extend the lease of a tracked server and return whether it is held."""
    tracker = context.servers
    if tracker is None:
        return False
    method = getattr(_lease_of(tracker), "allow_renewal", None)
    if not callable(method):
        return False
    try:
        return bool(method(contract_id) if ttl is None else method(contract_id, ttl=ttl))
    except Exception:  # noqa: BLE001 — a broken tracker never holds a lease
        return False


def release_server(context: CubeContext, contract_id: str, *, reason: str = "") -> bool:
    """Release the lease of one server after its work is saved."""
    tracker = context.servers
    if tracker is None:
        return False
    method = getattr(_lease_of(tracker), "release", None)
    if not callable(method):
        return False
    try:
        return bool(method(contract_id, reason=reason))
    except Exception:  # noqa: BLE001 — a failed release stays for the idle sweep
        return False


def server_busy(context: CubeContext, contract_id: str) -> bool:
    """Return whether another unfinished item still needs *contract_id*."""
    port = context.state
    method = getattr(port, "contract_busy", None)
    if not callable(method):
        return False
    try:
        return bool(method(contract_id))
    except Exception:  # noqa: BLE001 — unknown references must keep the lease
        return True


def retire_server(context: CubeContext, contract_id: str, *, reason: str = "") -> bool:
    """Release a dead server and return its completed steps to the queue."""
    released = release_server(context, contract_id, reason=reason)
    port = context.state
    method = getattr(port, "rewind_contract", None)
    if callable(method):
        try:
            method(contract_id, reason=reason or DEFAULT_REASON)
        except Exception as ex:  # noqa: BLE001 — retry stays queued for the next tick
            logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
                "Не удалось вернуть шаги сервера {} в очередь: {}", contract_id, ex
            )
    return released


def release_idle(
    context: CubeContext,
    *,
    protected: Iterable[str] = (),
) -> tuple[str, ...]:
    """Release retained servers whose lease expired, sparing active recipes."""
    tracker = context.servers
    if tracker is None:
        return ()
    method = getattr(_lease_of(tracker), "release_idle", None)
    if not callable(method):
        return ()
    try:
        return tuple(method(protected=protected))
    except Exception:  # noqa: BLE001 — an unswept lease is retried next tick
        return ()


def server_gone(context: CubeContext, contract_id: str) -> bool:
    """Return whether the tracker proves the instance is already absent."""
    tracker = context.servers
    if tracker is None:
        return False
    method = getattr(tracker, "is_gone", None)
    if not callable(method):
        return False
    try:
        return bool(method(contract_id))
    except Exception:  # noqa: BLE001 — provider check failure is not proof of loss
        return False


def mark_server_lost(context: CubeContext, contract_id: str, reason: str) -> bool:
    """Mark a lost server in the journal and drop it from the pass tracker."""
    tracker = context.servers
    if tracker is None:
        return False
    method = getattr(tracker, "mark_lost", None)
    if not callable(method):
        return False
    try:
        changed = bool(method(contract_id, reason))
    except Exception:  # noqa: BLE001 — journal failure must not lose retry outcome
        changed = False
    forget_server(context, contract_id)
    return changed


def clear_server_state(state: dict[str, Any]) -> dict[str, Any]:
    """Remove own server links from an item state copy after loss."""
    for key in ("server", "server_ref"):
        state.pop(key, None)
    if "contract_id" in state:
        for key in (
            "contract_id",
            "ip",
            "port",
            "gpu",
            "image",
            "server_id",
            "label",
            "ssh_host",
            "ssh_port",
            "ssh_user",
            "ssh_key",
            "retain",
        ):
            state.pop(key, None)
    return state


__all__ = [
    "DEFAULT_REASON",
    "STATE_SAVE_EVENT",
    "ItemStatePort",
    "allow_renewal",
    "checkpoint",
    "block_rent",
    "clear_server_state",
    "current_server_ref",
    "forget_server",
    "item_server_ref",
    "load_state",
    "mark_server_lost",
    "record_server",
    "record_session",
    "release_idle",
    "release_server",
    "retire_server",
    "server_busy",
    "server_gone",
]
