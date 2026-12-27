"""Синхронный клиент BitBrowser MCP: транспорт, профиль и сессии."""

from __future__ import annotations

from typing import Any

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.browser import (
    BrowserSession,
    OpenedProfile,
    SessionSnapshot,
)
from content_factory.services.supplier.mcp_session import McpSession
from content_factory.services.supplier.mcp_transport import McpTransport


class McpClient:
    """Тонкий синхронный клиент REST API BitBrowser MCP.

    Клиент открывает и закрывает профиль, а действия страницы отдаёт
    ``McpSession``. Произвольный JavaScript не входит в контракт поставщика:
    разрешена только фиксированная read-only проба страницы поиска из
    ``search_probe.py``.
    """

    def __init__(self, base_url: str, timeout: int = 30) -> None:
        """Создать клиент одного MCP-сервера.

        Args:
            base_url: Корень MCP-сервера, например ``http://127.0.0.1:8765``.
            timeout: Таймаут одного запроса в секундах.
        """
        self._transport = McpTransport(base_url, timeout)

    @property
    def base_url(self) -> str:
        """Вернуть настроенный корень MCP-сервера."""
        return self._transport.base_url

    def open_profile(self, profile_id: str, headless: bool = False) -> OpenedProfile:
        """Open a BitBrowser profile and report which session it returned.

        The server answers with the existing session instead of an error when
        the profile is already open. A server that knows the difference also
        reports ``created``; without it the caller cannot prove that this call
        created the session and must not close it later.

        Args:
            profile_id: BitBrowser profile identifier.
            headless: Run the profile without a visible window.

        Returns:
            Session id and the server's statement about its origin.

        Raises:
            SupplierError: The call failed or the response carries no session
                id.
        """
        response = self._transport.request(
            "POST",
            "/api/v1/profiles/open",
            {"profile_id": profile_id, "headless": headless},
        )
        session_id = response.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise SupplierError("MCP open_profile returned no session_id")
        return OpenedProfile(session_id=session_id, created=_created(response.get("created")))

    def list_sessions(self) -> SessionSnapshot:
        """Return the open sessions and the opens still in flight.

        Returns:
            Open sessions in server order and the pending-open counter.

        Raises:
            SupplierError: The call failed or the response is malformed.
        """
        response = self._transport.request("GET", self._transport.sessions_path())
        return _parse_sessions(response)

    def close_profile(self, profile_id: str) -> None:
        """Закрыть профиль BitBrowser."""
        self._transport.request(
            "POST",
            self._transport.profile_path(profile_id, "close"),
        )

    def session(self, profile_id: str) -> McpSession:
        """Вернуть страничную сессию уже открытого профиля.

        Args:
            profile_id: Идентификатор профиля BitBrowser.

        Returns:
            Объект с действиями страницы.
        """
        return McpSession(self._transport, profile_id)


def _parse_sessions(response: dict[str, Any]) -> SessionSnapshot:
    """Parse the open-session list of ``GET /api/v1/sessions``.

    Raises:
        SupplierError: The response has no list, a malformed entry or a
            negative pending-open counter.
    """
    raw = response.get("sessions")
    if not isinstance(raw, list):
        raise SupplierError("MCP sessions response has no sessions list")
    sessions = tuple(_parse_session(item) for item in raw)
    pending = response.get("pending_opens", 0)
    if isinstance(pending, bool) or not isinstance(pending, int) or pending < 0:
        raise SupplierError("MCP sessions response has a malformed pending_opens")
    return SessionSnapshot(sessions=sessions, pending_opens=pending)


def _parse_session(item: object) -> BrowserSession:
    """Build one session from a response entry.

    Raises:
        SupplierError: The entry is not an object or has no profile/session id.
    """
    if not isinstance(item, dict):
        raise SupplierError("MCP sessions response has a malformed entry")
    profile_id = item.get("profile_id")
    session_id = item.get("session_id")
    if not isinstance(profile_id, str) or not profile_id:
        raise SupplierError("MCP sessions response has a malformed entry")
    if not isinstance(session_id, str) or not session_id:
        raise SupplierError("MCP sessions response has a malformed entry")
    return BrowserSession(
        profile_id=profile_id,
        session_id=session_id,
        last_activity=_timestamp(item.get("last_activity")),
        idle_seconds=_idle_seconds(item.get("idle_seconds")),
    )


def _timestamp(value: object) -> float | None:
    """Return a reported epoch timestamp or ``None`` for a missing number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _idle_seconds(value: object) -> float | None:
    """Return a reported idle time or ``None`` for a missing number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _created(value: object) -> bool | None:
    """Return the open response's ownership flag.

    A missing flag is not an error: an older server cannot prove that the
    session is new, so the caller must treat ownership as unproven. A value
    of the wrong type is a malformed response.
    """
    if value is None:
        return None
    if not isinstance(value, bool):
        raise SupplierError("MCP open_profile returned a malformed created flag")
    return value
