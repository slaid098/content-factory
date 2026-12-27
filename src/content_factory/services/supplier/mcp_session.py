"""Действия страницы в открытой сессии BitBrowser MCP."""

from __future__ import annotations

import base64
import binascii

from content_factory.exceptions.errors import SupplierError
from content_factory.services.supplier.mcp_transport import McpTransport


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


class McpSession:
    """Одна открытая сессия профиля BitBrowser."""

    def __init__(self, transport: McpTransport, profile_id: str) -> None:
        """Создать сессию поверх готового транспорта.

        Args:
            transport: Транспорт MCP-сервера.
            profile_id: Идентификатор открытого профиля.
        """
        self._transport = transport
        self._profile_id = profile_id

    def _path(self, action: str) -> str:
        return self._transport.session_path(self._profile_id, action)

    def navigate(
        self,
        url: str,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
    ) -> None:
        """Перейти в сессии по ссылке."""
        payload: dict[str, object] = {"url": url, "wait_until": wait_until}
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        self._transport.request("POST", self._path("navigate"), payload)

    def find_by_text(self, text: str) -> str | None:
        """Вернуть ref видимого текста или None, если текст не найден."""
        response = self._transport.request(
            "POST",
            self._path("find_by_text"),
            {"text": text, "exact": False},
        )
        if not response.get("found"):
            return None
        ref = response.get("ref")
        return ref if isinstance(ref, str) and ref else None

    def click(
        self,
        ref: str | None = None,
        selector: str | None = None,
    ) -> None:
        """Кликнуть по элементу через ref или CSS-селектор."""
        if ref is None and selector is None:
            raise ValueError("click requires ref or selector")
        payload: dict[str, object] = {}
        if ref is not None:
            payload["ref"] = ref
        if selector is not None:
            payload["selector"] = selector
        response = self._transport.request("POST", self._path("click"), payload)
        if response.get("success") is False:
            raise SupplierError(f"MCP click failed: {selector or ref}")

    def type_text(
        self,
        text: str,
        *,
        selector: str | None = None,
        ref: str | None = None,
        clear: bool = True,
    ) -> None:
        """Ввести текст в поле, заданное через selector или ref."""
        if selector is None and ref is None:
            raise ValueError("type_text requires ref or selector")
        payload: dict[str, object] = {"text": text, "clear": clear}
        if selector is not None:
            payload["selector"] = selector
        if ref is not None:
            payload["ref"] = ref
        response = self._transport.request("POST", self._path("type"), payload)
        if response.get("success") is False:
            raise SupplierError(f"MCP type failed: {selector or ref}")

    def press_key(self, key: str) -> None:
        """Нажать клавишу в сессии."""
        self._transport.request("POST", self._path("press_key"), {"key": key})

    def execute_js(self, script: str, timeout_ms: int | None = None) -> object:
        """Run the fixed read-only search probe in the page.

        The supplier contract allows exactly one JavaScript call: the fixed
        snapshot from :mod:`content_factory.services.supplier.search_probe`.
        The caller never builds a script from page data or user input.

        Args:
            script: Fixed probe source from ``search_probe.py``.
            timeout_ms: Optional execution timeout in milliseconds.

        Returns:
            The value the script returned.

        Raises:
            SupplierError: The call failed or the response carries no value.
        """
        payload: dict[str, object] = {"script": script}
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        response = self._transport.request(
            "POST",
            self._path("execute_js"),
            payload,
        )
        for key in ("result", "value"):
            if key in response:
                return response[key]
        raise SupplierError("MCP execute_js returned no result")

    def get_dom(
        self,
        *,
        max_depth: int = 15,
        max_children: int = 100,
        max_output_chars: int = 500_000,
        skip_hidden: bool = True,
        text_max_length: int = 200,
    ) -> str:
        """Вернуть упрощённое DOM-дерево текущей страницы."""
        response = self._transport.request(
            "POST",
            self._path("dom"),
            {
                "max_depth": max_depth,
                "max_children": max_children,
                "max_output_chars": max_output_chars,
                "skip_hidden": skip_hidden,
                "text_max_length": text_max_length,
            },
        )
        return _as_text(response.get("dom"))

    def get_attribute(
        self,
        attribute: str,
        ref: str | None = None,
        selector: str | None = None,
    ) -> str | None:
        """Вернуть атрибут элемента, заданного через ref или CSS-селектор."""
        if ref is None and selector is None:
            raise ValueError("get_attribute requires ref or selector")
        payload: dict[str, object] = {"attribute": attribute}
        if ref is not None:
            payload["ref"] = ref
        if selector is not None:
            payload["selector"] = selector
        response = self._transport.request("POST", self._path("attribute"), payload)
        value = response.get("value")
        return value if isinstance(value, str) else None

    def wait_for_selector(
        self,
        selector: str,
        timeout_ms: int | None = None,
    ) -> None:
        """Дождаться появления подходящего элемента на странице."""
        payload: dict[str, object] = {"selector": selector}
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        response = self._transport.request(
            "POST",
            self._path("wait_for_selector"),
            payload,
        )
        if response.get("found") is False:
            raise SupplierError(f"MCP wait_for_selector not found: {selector}")

    def text(self, selector: str) -> str:
        """Вернуть текст первого подходящего элемента."""
        response = self._transport.request(
            "POST",
            self._path("text"),
            {"selector": selector},
        )
        return _as_text(response.get("text"))

    def scroll(self, direction: str = "down", amount: int = 700) -> None:
        """Прокрутить сессию на заданное число пикселей."""
        self._transport.request(
            "POST",
            self._path("scroll"),
            {"direction": direction, "amount": amount},
        )

    def human_idle(self, duration_ms: int) -> None:
        """Выдержать паузу, похожую на человеческую."""
        self._transport.request(
            "POST",
            self._path("human_idle"),
            {"duration_ms": duration_ms},
        )

    def back(self) -> None:
        """Вернуться назад по истории браузера."""
        self._transport.request(
            "POST",
            self._path("back"),
            {"wait_until": "domcontentloaded", "timeout_ms": 30000},
        )

    def url(self) -> str:
        """Вернуть текущий URL страницы."""
        response = self._transport.request("GET", self._path("url"))
        return _as_text(response.get("url"))

    def title(self) -> str:
        """Вернуть заголовок текущей страницы."""
        response = self._transport.request("GET", self._path("title"))
        return _as_text(response.get("title"))

    def screenshot(
        self,
        full_page: bool = False,
        ref: str | None = None,
    ) -> bytes:
        """Return a PNG screenshot of the page or of one element.

        Args:
            full_page: Capture the whole page instead of the viewport.
            ref: Element reference to capture instead of the page.

        Returns:
            Decoded PNG bytes.

        Raises:
            SupplierError: The action failed, the MIME type is not
                ``image/png``, the base64 payload is invalid or the image is
                empty. The payload never reaches the message.
        """
        response = self._transport.request(
            "POST",
            self._path("screenshot"),
            {"full_page": full_page, "ref": ref},
        )
        mime_type = response.get("mime_type")
        if mime_type != "image/png":
            raise SupplierError(f"MCP screenshot returned unsupported MIME type: {mime_type!r}")
        encoded = response.get("base64")
        if not isinstance(encoded, str) or not encoded:
            raise SupplierError("MCP screenshot returned no image")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as ex:
            raise SupplierError("MCP screenshot returned invalid base64") from ex
        if not raw:
            raise SupplierError("MCP screenshot returned an empty image")
        return raw

    def status(self) -> dict[str, object]:
        """Вернуть payload статуса сессии."""
        return self._transport.request("GET", self._path("status"))
