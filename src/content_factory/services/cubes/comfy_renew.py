"""Lease renewal of a retained server during a long ComfyUI stage.

A retained lease spans recipe ticks, but one encode or sample stage may run
longer than the idle deadline. The comfy cube renews the lease before every
submit and on each history poll, so a healthy long stage never loses its
server to the idle sweep. A lost or expired lease is not re-rented inside the
same tick: the item returns to the queue and the next tick adopts or rents.
"""

from __future__ import annotations

from collections.abc import Callable

from loguru import logger

from content_factory.schemas.cubes.contract import CubeContext
from content_factory.services.cubes.comfy_stage import _StageLeaseLost
from content_factory.services.cubes.state import allow_renewal

DEFAULT_RENEW_INTERVAL = 600.0
"""Seconds between two lease renewals of one running stage."""


def renew_lease(
    context: CubeContext,
    contract_id: str,
    *,
    ttl: float | None = None,
) -> bool:
    """Extend the retained lease of one contract and report whether it is held."""
    if context.servers is None:
        return True
    held = allow_renewal(context, contract_id, ttl=ttl)
    if not held:
        logger.bind(contract_id=contract_id).warning(
            "Не удалось продлить аренду сервера {} во время стадии",
            contract_id,
        )
    return held


class StageLease:
    """Extend a retained server lease while a ComfyUI stage is running."""

    def __init__(
        self,
        context: CubeContext,
        contract_id: str,
        *,
        clock: Callable[[], float],
        interval: float = DEFAULT_RENEW_INTERVAL,
        ttl: float | None = None,
    ) -> None:
        """Bind the renewal to one contract and a monotonic clock."""
        self._context = context
        self._contract_id = contract_id
        self._clock = clock
        self._interval = max(0.0, float(interval))
        self._ttl = ttl
        self._last: float | None = None

    def renew(self, *, force: bool = False, now: float | None = None) -> bool:
        """Renew the lease when the interval passed and report whether it is held."""
        if self._context.servers is None:
            return True
        moment = self._clock() if now is None else now
        if not force and self._last is not None and moment - self._last < self._interval:
            return True
        self._last = moment
        return renew_lease(self._context, self._contract_id, ttl=self._ttl)

    def on_tick(self) -> None:
        """Stop the stage when the retained lease was lost."""
        if not self.renew():
            raise _StageLeaseLost(f"аренда сервера {self._contract_id} потеряна")


__all__ = ["DEFAULT_RENEW_INTERVAL", "StageLease", "renew_lease"]
