"""Leases of retained GPU servers of one worker pass.

:class:`~content_factory.services.cubes.server_tracker.PassServerTracker`
owns the registry of the servers of a pass; this helper owns the lifetime
rules of a retained entry: renewal between steps, explicit release after the
last output and the idle sweep of expired leases.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, MutableMapping, MutableSequence

from loguru import logger

from content_factory.schemas.cubes.durable import TrackedServer

DEFAULT_LEASE_SECONDS = 1800.0
"""Idle time after which a retained server may be released."""


class ServerLease:
    """Renew, release and sweep the leases of one pass tracker."""

    def __init__(
        self,
        *,
        servers: MutableMapping[str, TrackedServer],
        order: MutableSequence[str],
        clock: Callable[[], float],
        destroy: Callable[[str, TrackedServer], None],
        released: Callable[[str], None],
        hold: Callable[[], bool] | None = None,
    ) -> None:
        """Bind the lease helper to the registry of its tracker."""
        self._servers = servers
        self._order = order
        self._clock = clock
        self._destroy = destroy
        self._released = released
        self._hold = hold

    def held(self) -> bool:
        """Return whether the owner holds every lease until its own teardown."""
        return self._hold is not None and self._hold()

    def deadline(self) -> float:
        """Return the wall-clock moment of a fresh lease deadline."""
        return self._clock() + DEFAULT_LEASE_SECONDS

    def allow_renewal(
        self,
        contract_id: str,
        *,
        now: float | None = None,
        ttl: float | None = None,
    ) -> bool:
        """Extend the lease of a tracked server and return whether it is held."""
        entry = self._servers.get(contract_id)
        if entry is None:
            return False
        moment = self._clock() if now is None else now
        entry.lease_until = moment + (DEFAULT_LEASE_SECONDS if ttl is None else ttl)
        return True

    def retained(self) -> tuple[str, ...]:
        """Return the tracked contracts whose lease survives this pass."""
        return tuple(
            contract_id
            for contract_id in self._order
            if (entry := self._servers.get(contract_id)) is not None and entry.retain
        )

    def release(self, contract_id: str, *, reason: str = "", force: bool = False) -> bool:
        """Release the lease of one tracked server with verified teardown.

        A session tracker owns its servers for the whole worker run: a recipe
        step that has saved its outputs must not tear the server down between
        two items. ``force`` is used by the session teardown in
        :meth:`PassServerTracker.destroy_all`.
        """
        if not force and self.held():
            logger.bind(contract_id=contract_id, reason=reason).debug(
                "Аренда сервера {} оставлена сессии до её завершения", contract_id
            )
            return False
        entry = self._servers.pop(contract_id, None)
        if entry is None:
            return False
        with contextlib.suppress(ValueError):
            self._order.remove(contract_id)
        self._released(contract_id)
        entry.retain = False
        entry.lease_until = None
        self._destroy(contract_id, entry)
        logger.bind(contract_id=contract_id, reason=reason).info(
            "Аренда сервера {} освобождена", contract_id
        )
        return True

    def release_idle(
        self,
        *,
        now: float | None = None,
        protected: Iterable[str] = (),
    ) -> tuple[str, ...]:
        """Release retained servers whose lease deadline has passed."""
        if self.held():
            return ()
        moment = self._clock() if now is None else now
        guarded = set(protected)
        expired = [
            contract_id
            for contract_id, entry in self._servers.items()
            if entry.retain
            and entry.lease_until is not None
            and entry.lease_until <= moment
            and contract_id not in guarded
        ]
        for contract_id in expired:
            self.release(contract_id, reason="простой аренды")
        return tuple(expired)


__all__ = ["DEFAULT_LEASE_SECONDS", "ServerLease"]
