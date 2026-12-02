"""Синхронный клиент BitBrowser MCP: транспорт, профиль и сессии."""

from __future__ import annotations

from typing import Any

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.browser import BrowserSession
from content_factory.services.supplier.mcp_session import McpSession
from content_factory.services.supplier.mcp_transport import McpTransport


class McpClient:
    """Тонкий синхронный клиент REST API BitBrowser MCP.

    Клиент открывает и закрывает профиль, а действия страницы отдаёт
    ``McpSession``. Выполнение JavaScript не входит в контракт поставщика.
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

    def open_profile(self, profile_id: str, headless: bool = False) -> str:
        """Open a BitBrowser profile and return the session id it reports.

        The server answers with the existing session instead of an error when
        the profile is already open, so the id is the only way to know which
        session this caller may close later.

        Args:
            profile_id: BitBrowser profile identifier.
            headless: Run the profile without a visible window.

        Returns:
            Session id of the profile.

        Raises:
            SupplierError: The call failed or the response carries no session
                id, so ownership of the session cannot be proven.
        """
        response = self._transport.request(
            "POST",
            "/api/v1/profiles/open",
            {"profile_id": profile_id, "headless": headless},
        )
        session_id = response.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise SupplierError("MCP open_profile returned no session_id")
        return session_id

    def list_sessions(self) -> list[BrowserSession]:
        """Return the sessions the MCP server currently keeps open.

        Returns:
            Open sessions in server order.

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


def _parse_sessions(response: dict[str, Any]) -> list[BrowserSession]:
    """Parse the open-session list of ``GET /api/v1/sessions``.

    Raises:
        SupplierError: The response has no list or an entry without ids.
    """
    raw = response.get("sessions")
    if not isinstance(raw, list):
        raise SupplierError("MCP sessions response has no sessions list")
    sessions: list[BrowserSession] = []
    for item in raw:
        session = _parse_session(item)
        sessions.append(session)
    return sessions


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
    last_activity = item.get("last_activity")
    idle_seconds = item.get("idle_seconds")
    return BrowserSession(
        profile_id=profile_id,
        session_id=session_id,
        last_activity=last_activity if isinstance(last_activity, str) else "",
        idle_seconds=_idle_seconds(idle_seconds),
    )


def _idle_seconds(value: object) -> float | None:
    """Return a reported idle time or ``None`` for a missing number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
