"""Health probe of one ComfyUI server rented by the generator."""

from __future__ import annotations

import httpx

from content_factory.schemas.generator.server import ServerConnection

HEALTH_TIMEOUT = 10.0


def _healthy(connection: ServerConnection) -> bool:
    """Return whether ComfyUI answers its health endpoint."""
    try:
        response = httpx.get(
            f"{connection.url()}/system_stats",
            timeout=httpx.Timeout(HEALTH_TIMEOUT),
        )
        response.raise_for_status()
    except httpx.HTTPError:
        return False
    return True
