"""Query generation and validation against a mocked chat client."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

from content_factory.config.settings import QueryGeneratorSettings
from content_factory.exceptions.supplier import LlmError, LlmResponseError
from content_factory.schemas.supplier.query import QueryPerformance, QueryStat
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

    with pytest.raises(LlmResponseError):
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


def _perf(
    query: str,
    *,
    attempts: int,
    stored: int,
    found: int,
    downloaded: int,
    browser_seconds: float,
    rejections: tuple[tuple[str, int], ...] = (),
) -> QueryPerformance:
    """Build one cycle statistic for the funnel prompt."""
    return QueryPerformance(
        language="ru",
        query=query,
        status="active",
        attempts=attempts,
        links=10,
        dups=2,
        stored=stored,
        found=found,
        approved=found,
        downloaded=downloaded,
        rejections=rejections,
        browser_seconds=browser_seconds,
        reward=downloaded / max(browser_seconds / 60.0, 1.0),
        cooldown_until=None,
    )


def test_generate_cycle_queries_returns_queries_and_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(
        monkeypatch,
        {"queries": ["как найти работу", "йога дома"], "analysis": "темы про работу живы"},
    )

    batch = querygen.generate_cycle_queries("ru", 3, [], [], _settings())

    assert batch.queries == ("как найти работу", "йога дома")
    assert batch.analysis == "темы про работу живы"


def test_generate_cycle_queries_prompt_contains_the_funnel_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stats = [
        _perf(
            "работа",
            attempts=2,
            stored=3,
            found=5,
            downloaded=1,
            browser_seconds=41.5,
            rejections=(("views", 2), ("duration", 1)),
        )
    ]
    calls = _capture(monkeypatch, {"queries": ["спорт"], "analysis": "анализ"})

    querygen.generate_cycle_queries("ru", 3, ["старый"], stats, _settings())

    prompt = _prompt(calls[0])
    assert "| query | attempts | links | dups | stored | found | approved |" in prompt
    assert "| работа | 2 | 10 | 2 | 3 | 5 | 5 | 1 | views: 2; duration: 1 | 41.5 |" in prompt
    assert "старый" in prompt
    assert calls[0]["reasoning_effort"] == "max"
    assert calls[0]["max_tokens"] == 4000


def test_generate_cycle_queries_starter_has_no_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"queries": ["дом"], "analysis": ""})

    querygen.generate_cycle_queries("ru", 3, [], [], _settings(), starter=True)

    prompt = _prompt(calls[0])
    assert "starter batch" in prompt
    assert "| query | attempts |" not in prompt


def test_generate_cycle_queries_rejects_a_bad_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, {"analysis": "только анализ"})

    with pytest.raises(LlmResponseError):
        querygen.generate_cycle_queries("ru", 3, [], [], _settings())


def test_generate_queries_keeps_the_old_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"queries": ["дом"]})

    querygen.generate_queries("ru", 1, [], [], _settings())

    assert calls[0]["temperature"] == 0.9
    assert "reasoning_effort" not in calls[0]
    assert "max_tokens" not in calls[0]


def test_query_settings_read_reasoning_and_tokens_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUERIES_REASONING_EFFORT", "low")
    monkeypatch.setenv("QUERIES_MAX_TOKENS", "1234")

    settings = _settings()

    assert settings.reasoning_effort == "low"
    assert settings.max_tokens == 1234
