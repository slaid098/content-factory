"""Query generation and validation against a mocked chat client."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

from content_factory.config.settings import QueryGeneratorSettings
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.query import QueryStat
from content_factory.services.supplier import querygen


def _settings() -> QueryGeneratorSettings:
    return QueryGeneratorSettings(
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        timeout_seconds=5,
    )


def _stat(query: str, score: float) -> QueryStat:
    return QueryStat(
        language="ru",
        query=query,
        status="active",
        attempts=1,
        found=1,
        approved=1,
        downloaded=1,
        score=score,
        cooldown_until=None,
    )


def _capture(monkeypatch: pytest.MonkeyPatch, response: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(settings: object, messages: Any, **kwargs: Any) -> Any:
        calls.append({"settings": settings, "messages": messages, **kwargs})
        return response

    monkeypatch.setattr(querygen, "chat_json", fake)
    return calls


def _prompt(call: dict[str, Any]) -> str:
    return "\n".join(str(message["content"]) for message in call["messages"])


def test_generate_queries_returns_lines_and_prompt_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = [f"запрос {index}" for index in range(60)]
    stats = [_stat(f"топ {index}", 1.0 - index / 100) for index in range(10)]
    calls = _capture(monkeypatch, {"queries": ["как найти работу", "йога дома"]})

    result = querygen.generate_queries("ru", 10, recent, stats, _settings())

    assert result == ["как найти работу", "йога дома"]
    call = calls[0]
    assert call["temperature"] == 0.9
    prompt = _prompt(call)
    assert recent[9] not in prompt
    assert recent[10] in prompt
    assert recent[-1] in prompt
    assert "топ 0" in prompt
    assert "топ 9" in prompt
    assert "ru" in prompt


def test_generate_queries_accepts_a_plain_array(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, ["первый запрос", "второй запрос"])

    assert querygen.generate_queries("ru", 2, [], [], _settings()) == [
        "первый запрос",
        "второй запрос",
    ]


def test_generate_queries_rejects_a_bad_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, {"items": []})

    with pytest.raises(LlmError):
        querygen.generate_queries("ru", 2, [], [], _settings())


def test_validate_queries_drops_invalid_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = [
        "как пережить расставание",
        "how to get over a breakup",
        "Как пережить расставание",
        "школа для детей",
        "",
        "a",
        "x" * 81,
        "работа из дома",
        "йога дома",
    ]
    calls = _capture(monkeypatch, {"accepted": accepted, "rejected": []})

    result = querygen.validate_queries(
        "ru",
        accepted,
        ["работа из дома"],
        _settings(),
    )

    assert result == ["как пережить расставание", "йога дома"]
    assert calls[0]["temperature"] == 0.0
    assert "йога дома" in _prompt(calls[0])


def test_validate_queries_accepts_a_queries_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, {"queries": ["спорт дома"]})

    assert querygen.validate_queries("ru", ["спорт дома"], [], _settings()) == ["спорт дома"]


def test_validate_queries_rejects_a_bad_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, {"rejected": []})

    with pytest.raises(LlmError):
        querygen.validate_queries("ru", ["спорт дома"], [], _settings())


def test_validate_queries_skips_the_model_for_no_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> Any:
        raise AssertionError("the model must not be called")

    monkeypatch.setattr(querygen, "chat_json", fail)

    assert querygen.validate_queries("ru", [], [], _settings()) == []


def test_validate_queries_rejects_cyrillic_for_english(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, ["hello world", "привет мир"])

    assert querygen.validate_queries("en", ["hello world", "привет мир"], [], _settings()) == [
        "hello world"
    ]


def test_validate_queries_keeps_short_foreign_scripts_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, ["こんにちは", "hello"])

    assert querygen.validate_queries("ja", ["こんにちは", "hello"], [], _settings()) == [
        "こんにちは"
    ]


def test_validate_queries_prompt_is_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(monkeypatch, {"accepted": []})

    querygen.validate_queries("ru", ["спорт дома"], ["работа"], _settings())

    user = calls[0]["messages"][-1]["content"]
    assert json.loads(user.split("\n")[1]) == ["спорт дома"]
