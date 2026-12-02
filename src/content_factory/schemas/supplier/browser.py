"""Open browser sessions reported by the BitBrowser MCP server."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BrowserSession:
    """One session the MCP server currently keeps open.

    ``last_activity`` is the server's epoch timestamp of the last action and
    ``idle_seconds`` its estimate of inactivity. Both are ``None`` when the
    server does not report a usable number.
    """

    profile_id: str
    session_id: str
    last_activity: float | None = None
    idle_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """Open sessions plus the number of opens already in flight.

    ``pending_opens`` counts opens that reserved a server slot but have not
    registered a session yet. A non-zero value means another client is
    opening a profile right now, so a collector must not race it.
    """

    sessions: tuple[BrowserSession, ...] = ()
    pending_opens: int = 0


@dataclass(frozen=True, slots=True)
class OpenedProfile:
    """Result of opening a profile.

    ``created`` is the server's statement that this very call created the
    session. ``True`` means the caller may close it later, ``False`` means
    the server handed back a session that already existed, and ``None``
    means the server did not report the origin, so ownership is unproven.
    """

    session_id: str
    created: bool | None = None


__all__ = ["BrowserSession", "OpenedProfile", "SessionSnapshot"]
