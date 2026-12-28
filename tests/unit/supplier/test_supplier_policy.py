"""Failure policy of the supplier flows: pause, alert and reason."""

from __future__ import annotations

import pytest

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import (
    BrokenLinkError,
    LlmError,
    LlmResponseError,
    PermanentVideoError,
)
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.supplier.policy import (
    BROKEN_LINK_PAUSE_SECONDS,
    CAPTCHA_PAUSE_SECONDS,
    CAPTCHA_REPEAT_PAUSE_SECONDS,
    EXTERNAL_PAUSE_SECONDS,
    MCP_PAUSE_SECONDS,
    SEARCH_PAUSE_SECONDS,
    broken_link_action,
    captcha_action,
    classify_failure,
    extraction_drift_action,
)


@pytest.mark.parametrize(
    "error",
    [
        SupplierError("connection reset"),
        SupplierError("HTTP 429"),
        SupplierError("HTTP 503"),
        SupplierError("read timeout"),
        SupplierError("таймаут"),
        LlmError("LLM недоступен или не ответил вовремя"),
        LlmError("LLM временно недоступен или не ответил вовремя"),
    ],
)
def test_network_and_rate_limit_retry_without_pause_or_alert(error: SupplierError) -> None:
    action = classify_failure(error)

    assert action.pause_seconds == 0.0
    assert action.alert is None


@pytest.mark.parametrize(
    "error",
    [
        LlmResponseError("LLM вернул пустой ответ"),
        LlmResponseError("LLM вернул битый JSON"),
        LlmResponseError("LLM вернул не объект"),
        LlmResponseError("LLM вернул не JSON"),
        LlmResponseError("LLM не вернул choices"),
        LlmResponseError("LLM вернул неверный choice"),
        LlmResponseError("LLM не вернул сообщение"),
        LlmResponseError("классификатор вернул не объект"),
        LlmResponseError("классификатор не вернул language_ok"),
        LlmResponseError("модель не вернула список запросов"),
        LlmResponseError("модель не вернула accepted"),
    ],
)
def test_unusable_model_answer_retries_without_pause_or_alert(
    error: LlmResponseError,
) -> None:
    action = classify_failure(error)

    assert action.pause_seconds == 0.0
    assert action.alert is None


@pytest.mark.parametrize(
    "error",
    [
        LlmError("ключ LLM содержит недопустимые символы"),
        LlmError("не задана модель LLM"),
    ],
)
def test_broken_llm_configuration_is_not_a_transient_failure(error: LlmError) -> None:
    action = classify_failure(error)

    assert action.alert is AlertKind.SUPPLIER_CRASH


def test_first_captcha_pauses_the_collector_for_an_hour() -> None:
    action = classify_failure(SupplierError("капча на странице"))

    assert action.pause_seconds == CAPTCHA_PAUSE_SECONDS
    assert action.alert is AlertKind.CAPTCHA_STREAK


def test_second_captcha_in_a_row_pauses_for_a_day() -> None:
    action = classify_failure(SupplierError("captcha"), captcha_streak=1)

    assert action.pause_seconds == CAPTCHA_REPEAT_PAUSE_SECONDS
    assert action.alert is AlertKind.CAPTCHA_STREAK


def test_captcha_action_uses_the_stored_streak() -> None:
    assert captcha_action(streak=0).pause_seconds == CAPTCHA_PAUSE_SECONDS
    assert captcha_action(streak=2).pause_seconds == CAPTCHA_REPEAT_PAUSE_SECONDS


def test_unavailable_search_pauses_for_an_hour_with_an_alert() -> None:
    action = classify_failure(SupplierError("поиск недоступен"))

    assert action.pause_seconds == SEARCH_PAUSE_SECONDS
    assert action.alert is AlertKind.NO_QUERIES


def test_unavailable_mcp_pauses_for_fifteen_minutes_with_an_alert() -> None:
    action = classify_failure(SupplierError("MCP call failed"))

    assert action.pause_seconds == MCP_PAUSE_SECONDS
    assert action.alert is AlertKind.BITBROWSER_UNAVAILABLE


def test_empty_balance_pauses_for_a_day_with_an_alert() -> None:
    action = classify_failure(SupplierError("недостаточно средств на балансе"))

    assert action.pause_seconds == EXTERNAL_PAUSE_SECONDS
    assert action.alert is AlertKind.SUPPLIER_CRASH


def test_full_disk_pauses_for_a_day_with_an_alert() -> None:
    action = classify_failure(SupplierError("диск полон"))

    assert action.pause_seconds == EXTERNAL_PAUSE_SECONDS
    assert action.alert is AlertKind.STORAGE_ERROR


def test_missing_permissions_pause_for_a_day_with_an_alert() -> None:
    action = classify_failure(SupplierError("permission denied"))

    assert action.pause_seconds == EXTERNAL_PAUSE_SECONDS
    assert action.alert is AlertKind.STORAGE_ERROR


def test_broken_link_is_silent_until_it_becomes_a_wave() -> None:
    row = classify_failure(PermanentVideoError("HTTP 404"))

    assert row.pause_seconds == 0.0
    assert row.alert is None
    assert broken_link_action(broken=1, wave=100) is None

    wave = broken_link_action(broken=3, wave=100)

    assert wave is not None
    assert wave.pause_seconds == BROKEN_LINK_PAUSE_SECONDS
    assert wave.alert is AlertKind.ALL_DOWNLOADS_FAILED


def test_downloader_broken_link_is_also_a_row_level_rejection() -> None:
    action = classify_failure(BrokenLinkError("Video unavailable"))

    assert action.pause_seconds == 0.0
    assert action.alert is None


def test_broken_link_share_above_twenty_percent_pauses_downloads() -> None:
    action = broken_link_action(broken=2, wave=9)

    assert action is not None
    assert action.pause_seconds == BROKEN_LINK_PAUSE_SECONDS
    assert action.alert is AlertKind.ALL_DOWNLOADS_FAILED


def test_unknown_supplier_error_alerts_without_pause() -> None:
    action = classify_failure(RuntimeError("boom"))

    assert action.pause_seconds == 0.0
    assert action.alert is AlertKind.SUPPLIER_CRASH


def test_extraction_drift_alerts_without_pause() -> None:
    action = extraction_drift_action()

    assert action.pause_seconds == 0.0
    assert action.alert is AlertKind.EXTRACTION_DRIFT
    assert "не извлечены" in action.reason
