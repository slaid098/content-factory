"""Per-pass ownership tracker and teardown of rented or adopted GPU servers.

The generate worker creates one tracker per pass and passes it through
``CubeContext.servers``. Cubes register every server they rent or adopt; the
worker teardown calls :meth:`PassServerTracker.destroy_all` in ``finally`` so
an opened or adopted server is always verified gone after the pass.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from loguru import logger

WORKER_RUN_ID = "generate-worker"
"""Journal ``run_id`` marker of rentals created by the generic generate worker."""

_GONE_MARKERS = (
    "not found",
    "notfound",
    "does not exist",
    "no such instance",
    "already destroyed",
    "already deleted",
    "already gone",
    "no longer exists",
    "не найден",
)


@dataclass(slots=True)
class TrackedServer:
    """One server owned by the current pass and its teardown handles."""

    link: dict[str, Any]
    provider: Any = None
    journal: Any = None
    session: Any = None
    adopted: bool = True
    server_id: str | None = None
    validated: bool = False


class PassServerTracker:
    """Remember the servers of one pass, enforce one rental and tear down."""

    def __init__(
        self,
        *,
        sleep: Callable[[float], None] | None = None,
        run_id: str = WORKER_RUN_ID,
        provider: Any = None,
        journal: Any = None,
    ) -> None:
        """Create an empty tracker for one worker pass."""
        self._sleep = sleep or time.sleep
        self._run_id = run_id
        self._provider = provider
        self._journal = journal
        self._servers: dict[str, TrackedServer] = {}
        self._order: list[str] = []
        self._pending_sessions: list[Any] = []
        self._current: str | None = None
        self._candidates: list[tuple[TrackedServer, str | None]] = []
        self._rent_blocked = False
        self._rented_once = False
        self._lost: set[str] = set()

    def run_id(self) -> str:
        """Return the journal run id marker used by this worker."""
        return self._run_id

    def configure(self, *, provider: Any = None, journal: Any = None) -> None:
        """Set pass-level external ports used for adoption and teardown."""
        if provider is not None:
            self._provider = provider
        if journal is not None:
            self._journal = journal

    def provider_for(self, contract_id: str) -> Any:
        """Return a provider able to check and destroy *contract_id*."""
        entry = self._servers.get(contract_id)
        if entry is not None and entry.provider is not None:
            return entry.provider
        if self._provider is not None:
            return self._provider
        for tracked in self._servers.values():
            if tracked.provider is not None:
                return tracked.provider
        return None

    def journal_for(self, contract_id: str) -> Any:
        """Return the journal writer bound to *contract_id*, when known."""
        entry = self._servers.get(contract_id)
        if entry is not None and entry.journal is not None:
            return entry.journal
        if self._journal is not None:
            return self._journal
        for tracked in self._servers.values():
            if tracked.journal is not None:
                return tracked.journal
        return None

    def tracked(self, contract_id: str) -> TrackedServer | None:
        """Return the tracked entry of *contract_id* when present."""
        return self._servers.get(contract_id)

    def rent_allowed(self, profile: str | None = None) -> bool:
        """Return whether a new server may still be rented in this pass."""
        if self._rent_blocked or self._rented_once:
            return False
        return not any(
            _profile_matches(candidate_profile, profile)
            for _candidate, candidate_profile in self._candidates
        )

    def block_rent(self) -> None:
        """Forbid a new rental in this pass after a failed adoption."""
        self._rent_blocked = True

    def current_ref(self) -> dict[str, Any] | None:
        """Return the primary validated server link of this pass, if any."""
        if self._current is None:
            return None
        entry = self._servers.get(self._current)
        return None if entry is None else dict(entry.link)

    def current_entry(self) -> TrackedServer | None:
        """Return the tracked primary server entry for direct inspection."""
        if self._current is None:
            return None
        return self._servers.get(self._current)

    def set_candidate(
        self,
        link: Mapping[str, Any],
        *,
        provider: Any = None,
        journal: Any = None,
        server_id: str | None = None,
        profile: str | None = None,
    ) -> None:
        """Offer a journal leftover as an adoption candidate of this pass."""
        payload = dict(link)
        if server_id is not None:
            payload.setdefault("server_id", server_id)
        entry = TrackedServer(
            link=payload,
            provider=provider,
            journal=journal,
            adopted=True,
            server_id=server_id or _text(payload.get("server_id")),
            validated=False,
        )
        self._candidates = [
            (existing, existing_profile)
            for existing, existing_profile in self._candidates
            if _text(existing.link.get("contract_id")) != _text(payload.get("contract_id"))
        ]
        self._candidates.append((entry, profile))

    def take_candidate(self, *, profile: str | None = None) -> TrackedServer | None:
        """Return and clear the journal adoption candidate matching *profile*."""
        for index, (candidate, candidate_profile) in enumerate(self._candidates):
            if not _profile_matches(candidate_profile, profile):
                continue
            self._candidates.pop(index)
            return candidate
        return None

    def track_teardown(
        self,
        link: Mapping[str, Any],
        *,
        provider: Any = None,
        journal: Any = None,
        server_id: str | None = None,
    ) -> None:
        """Track an unfinished own server only for verified teardown."""
        contract_id = _text(link.get("contract_id"))
        if contract_id is None:
            return
        payload = dict(link)
        if server_id is not None:
            payload.setdefault("server_id", server_id)
        self._servers.setdefault(
            contract_id,
            TrackedServer(
                link=payload,
                provider=provider or self._provider,
                journal=journal or self._journal,
                adopted=True,
                server_id=server_id or _text(payload.get("server_id")),
                validated=False,
            ),
        )
        if contract_id not in self._order:
            self._order.append(contract_id)
        self._rent_blocked = True

    def record_session(self, session: Any) -> None:
        """Track a session before it opens so a failed open is still torn down."""
        if session is None:
            return
        self._rented_once = True
        if session not in self._pending_sessions:
            self._pending_sessions.append(session)

    def record_link(
        self,
        link: Mapping[str, Any],
        *,
        provider: Any = None,
        journal: Any = None,
        session: Any = None,
        adopted: bool = True,
        server_id: str | None = None,
        primary: bool = True,
        validated: bool = True,
    ) -> None:
        """Register a rented or adopted server of this pass.

        ``validated`` is false for a server recorded only so ``finally`` tears
        it down after a failed ownership or health check; such an entry is
        never reused by later cubes as the pass server.
        """
        contract_id = _text(link.get("contract_id"))
        if contract_id is None:
            return
        if session is not None:
            with contextlib.suppress(ValueError):
                self._pending_sessions.remove(session)
        existing = self._servers.get(contract_id)
        if existing is None:
            entry = TrackedServer(
                link=dict(link),
                provider=provider,
                journal=journal,
                session=session,
                adopted=adopted,
                server_id=server_id or _text(link.get("server_id")),
                validated=validated,
            )
            self._servers[contract_id] = entry
            self._order.append(contract_id)
        else:
            existing.link = {**existing.link, **dict(link)}
            existing.provider = provider or existing.provider
            existing.journal = journal or existing.journal
            existing.session = session or existing.session
            existing.adopted = adopted
            existing.server_id = server_id or existing.server_id
            existing.validated = existing.validated or validated
        self._rented_once = True
        if validated and primary and (self._current is None or self._current in self._lost):
            self._current = contract_id

    def forget(self, contract_id: str) -> None:
        """Drop a server that must not be reused or torn down any more."""
        self._servers.pop(contract_id, None)
        if self._current == contract_id:
            self._current = None
        with contextlib.suppress(ValueError):
            self._order.remove(contract_id)

    def mark_lost(
        self,
        contract_id: str,
        reason: str,
        *,
        journal: Any = None,
    ) -> bool:
        """Mark an own vanished server lost, block new rents and forget it."""
        entry = self._servers.get(contract_id)
        target_journal = journal or (None if entry is None else entry.journal) or self._journal
        changed = _journal_lost(target_journal, contract_id, reason)
        self._lost.add(contract_id)
        self._rent_blocked = True
        self.forget(contract_id)
        return changed

    def is_gone(self, contract_id: str) -> bool:
        """Ask the stored provider whether *contract_id* already vanished."""
        if contract_id in self._lost:
            return True
        provider = self._provider_of(contract_id)
        if provider is None:
            return False
        show = getattr(provider, "show_instance", None)
        if not callable(show):
            return False
        try:
            shown = show(contract_id)
        except Exception as ex:  # noqa: BLE001 — provider error is classified below
            return any(marker in str(ex).lower() for marker in _GONE_MARKERS)
        return shown is None

    def destroy_all(self) -> None:
        """Tear down every server and pending session of the pass in order."""
        for contract_id in list(self._order):
            entry = self._servers.pop(contract_id, None)
            if entry is not None:
                self._destroy_entry(contract_id, entry)
        self._order.clear()
        self._servers.clear()
        self._current = None
        for session in list(self._pending_sessions):
            with contextlib.suppress(ValueError):
                self._pending_sessions.remove(session)
            self._destroy_session(session)
        self._candidates.clear()

    def _provider_of(self, contract_id: str) -> Any:
        """Return the provider that owns *contract_id*, when known."""
        entry = self._servers.get(contract_id)
        if entry is not None and entry.provider is not None:
            return entry.provider
        if self._provider is not None:
            return self._provider
        for tracked in self._servers.values():
            if tracked.provider is not None:
                return tracked.provider
        return None

    def _destroy_entry(self, contract_id: str, entry: TrackedServer) -> None:
        """Destroy one tracked server through its session or adopted path."""
        if entry.session is not None:
            self._destroy_rented(contract_id, entry)
            return
        self._destroy_adopted(contract_id, entry)

    def _destroy_rented(self, contract_id: str, entry: TrackedServer) -> None:
        """Destroy a rented session and journal a failed verified teardown."""
        session = entry.session
        destroy = getattr(session, "destroy", None)
        if not callable(destroy):
            return
        try:
            destroy()
        except Exception as ex:  # noqa: BLE001 — journal keeps state for retry
            server_id = (
                entry.server_id
                or _session_row_id(session, contract_id)
                or _journal_row_id(entry.journal, contract_id)
            )
            _journal_destroying(entry.journal or self._journal, server_id, str(ex))
            logger.bind(contract_id=contract_id, error=str(ex), error_type=type(ex).__name__).error(
                "Сессия аренды не уничтожена подтверждённо: {}", ex
            )

    def _destroy_session(self, session: Any) -> None:
        """Destroy a pending VastSession, logging a failed verified teardown."""
        destroy = getattr(session, "destroy", None)
        if not callable(destroy):
            return
        try:
            destroy()
        except Exception as ex:  # noqa: BLE001 — journal keeps state for retry
            logger.bind(error=str(ex), error_type=type(ex).__name__).error(
                "Сессия аренды не уничтожена подтверждённо: {}", ex
            )

    def _destroy_adopted(self, contract_id: str, entry: TrackedServer) -> None:
        """Destroy an adopted server with verified teardown and journal trail."""
        journal = entry.journal or self._journal
        server_id = entry.server_id or _journal_row_id(journal, contract_id)
        provider = entry.provider or self._provider
        if provider is None:
            from content_factory.services.cubes.adoption import resolve_default_provider

            provider = resolve_default_provider()
        if provider is None:
            reason = "нет провайдера Vast.ai для уничтожения сервера"
            _journal_destroying(journal, server_id, reason)
            logger.bind(contract_id=contract_id).warning(
                "Провайдер неизвестен: сервер {} оставлен для recovery", contract_id
            )
            return
        owner = _adopted_owner(provider, contract_id)
        if owner is not None and owner[0] != "ok":
            status, reason = owner
            if status == "lost":
                _journal_destroyed(journal, server_id)
                logger.bind(contract_id=contract_id).info(
                    "Сервер {} уже отсутствует в аккаунте", contract_id
                )
            else:
                _journal_destroying(journal, server_id, reason)
                logger.bind(contract_id=contract_id, reason=reason).warning(
                    "Сервер {} не уничтожен: владение не подтверждено", contract_id
                )
            return
        _journal_destroying(journal, server_id, None)
        try:
            _destroy_verified(provider, contract_id, self._sleep)
        except Exception as ex:  # noqa: BLE001 — failed destroy stays retryable
            _journal_destroying(journal, server_id, str(ex))
            logger.bind(contract_id=contract_id, error=str(ex)).error(
                "Сервер {} не уничтожен подтверждённо: {}", contract_id, ex
            )
            return
        _journal_destroyed(journal, server_id)
        logger.bind(contract_id=contract_id).info("Сервер {} уничтожен и проверен", contract_id)


def _text(value: object) -> str | None:
    """Return a stripped non-empty string or ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _session_row_id(session: Any, contract_id: str) -> str | None:
    """Return the journal row id tracked by a rental session, when present."""
    lookup = getattr(session, "server_id_for", None)
    if not callable(lookup):
        return None
    try:
        value = lookup(contract_id)
    except Exception:  # noqa: BLE001 — missing session metadata is harmless
        return None
    return _text(value)


def _journal_row_id(journal: Any, contract_id: str) -> str | None:
    """Look up the journal row id bound to *contract_id* when possible."""
    lookup = getattr(journal, "get_by_contract", None)
    if not callable(lookup):
        return None
    try:
        row = lookup(contract_id)
    except Exception:  # noqa: BLE001 — missing journal must not stop teardown
        return None
    if isinstance(row, Mapping):
        return _text(row.get("id"))
    return _text(getattr(row, "id", None))


def _journal_lost(journal: Any, contract_id: str, reason: str) -> bool:
    """Mark the journal row bound to *contract_id* lost, when supported."""
    by_contract = getattr(journal, "lost_by_contract", None)
    if callable(by_contract):
        try:
            by_contract(contract_id, reason)
            return True
        except Exception as ex:  # noqa: BLE001 — item outcome stays retry
            logger.bind(contract_id=contract_id, error=str(ex)).warning(
                "Не удалось записать lost сервера {}", contract_id
            )
            return False
    return False


def _journal_destroying(journal: Any, server_id: str | None, error: str | None) -> None:
    """Mark the journal row destroying, best effort."""
    if server_id is None:
        return
    method = getattr(journal, "destroying", None)
    if not callable(method):
        return
    with contextlib.suppress(Exception):
        method(server_id, error)


def _journal_destroyed(journal: Any, server_id: str | None) -> None:
    """Mark the journal row destroyed after verified teardown."""
    if server_id is None:
        return
    method = getattr(journal, "destroyed", None)
    if callable(method):
        with contextlib.suppress(Exception):
            method(server_id)


def _profile_matches(candidate: str | None, wanted: str | None) -> bool:
    """Return whether a candidate journal profile fits the requested profile."""
    if candidate is None or wanted is None:
        return True
    if candidate == wanted:
        return True
    return candidate.endswith(f"/{wanted}") or wanted.endswith(f"/{candidate}")


def _adopted_owner(provider: Any, contract_id: str) -> tuple[str, str] | None:
    """Check the provider-confirmed owner label before destroying adopted server."""
    if not (
        callable(getattr(provider, "show_instance", None))
        or callable(getattr(provider, "list_instances", None))
    ):
        return None
    from content_factory.services.cubes._shared import _ServerRef
    from content_factory.services.cubes.ownership import check_owner

    status, _instance, reason = check_owner(provider, _ServerRef(contract_id=contract_id))
    return status, reason


def _destroy_verified(provider: Any, contract_id: str, sleep: Callable[[float], None]) -> None:
    """Run verified destroy with the tracker's sleep function."""
    from content_factory.services.generator.vast import destroy_verified

    try:
        destroy_verified(provider, contract_id, sleep=sleep)
    except TypeError:
        destroy_verified(provider, contract_id)


__all__ = [
    "WORKER_RUN_ID",
    "PassServerTracker",
    "TrackedServer",
]
