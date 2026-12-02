"""Open browser sessions reported by the BitBrowser MCP server."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BrowserSession:
    """One session the MCP server currently keeps open.

    ``idle_seconds`` is the server's estimate of inactivity; it is ``None``
    when the server does not report a usable number.
    """

    profile_id: str
    session_id: str
    last_activity: str = ""
    idle_seconds: float | None = None


__all__ = ["BrowserSession"]
