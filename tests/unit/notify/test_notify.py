from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from loguru import logger

from content_factory.config.settings import Settings
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.notify import client as notify_client


def _settings(**overrides: object) -> Settings:
    base = Settings(
        data_dir=Path("unused"),
        telegram_bot_token="token",
        telegram_chat_id="42",
    )
    return base.model_copy(update=overrides)


class _Response:
    def raise_for_status(self) -> None:
        return None


class _BrokenResponse:
    def raise_for_status(self) -> None:
        request = httpx.Request("POST", "https://api.telegram.org")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("bad", request=request, response=response)


def _patch_post(
    monkeypatch: pytest.MonkeyPatch,
    *,
    response: object | None = None,
    error: Exception | None = None,
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake_post(
        url: str,
        *,
        json: dict[str, object],
        timeout: float,
    ) -> object:
        calls.append({"url": url, "json": json, "timeout": timeout})
        if error is not None:
            raise error
        return response if response is not None else _Response()

    monkeypatch.setattr(notify_client.httpx, "post", fake_post)
    return calls


def test_client_posts_alert_message(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_post(monkeypatch)

    result = notify_client.send_message(_settings(), AlertKind.CAPTCHA_STREAK, "капча")

    assert result is True
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.telegram.org/bottoken/sendMessage"
    assert calls[0]["timeout"] == 10.0
    payload = calls[0]["json"]
    assert isinstance(payload, dict)
    assert payload == {
        "chat_id": "42",
        "text": "[content-factory] captcha_streak: капча",
        "disable_web_page_preview": True,
    }


def test_client_http_error_returns_false_and_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_post(monkeypatch, response=_BrokenResponse())
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")

    try:
        result = notify_client.send_message(_settings(), AlertKind.SUPPLIER_CRASH, "boom")
    finally:
        logger.remove(sink)

    assert result is False
    assert messages == ["Не удалось отправить алерт supplier_crash"]


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("unreachable"), httpx.TimeoutException("timeout")],
    ids=["connect", "timeout"],
)
def test_client_transport_error_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    _patch_post(monkeypatch, error=error)

    result = notify_client.send_message(_settings(), AlertKind.SUPPLIER_CRASH, "boom")

    assert result is False


def test_client_unexpected_error_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_post(monkeypatch, error=ValueError("invalid token"))

    result = notify_client.send_message(_settings(), AlertKind.SUPPLIER_CRASH, "boom")

    assert result is False
