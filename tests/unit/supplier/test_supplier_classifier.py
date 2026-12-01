from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from content_factory.config.settings import (
    ClassifierSettings,
    load_classifier_settings,
)
from content_factory.exceptions.errors import ConfigError
from content_factory.exceptions.supplier import LlmError
from content_factory.services.supplier import classifier

_NEUTRAL = {
    "language_ok": True,
    "adult": True,
    "children": False,
    "off_topic": False,
    "reason": "",
}


def _settings(*, vision_model: str = "vision-model") -> ClassifierSettings:
    return ClassifierSettings(
        enabled=True,
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        vision_model=vision_model,
    )


@dataclass
class _Call:
    settings: ClassifierSettings
    messages: list[dict[str, Any]]
    model: str | None
    temperature: float
    images: tuple[bytes, ...]


def _fake_chat(monkeypatch: pytest.MonkeyPatch, payload: object) -> list[_Call]:
    calls: list[_Call] = []

    def chat(
        settings: ClassifierSettings,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        images: tuple[bytes, ...] = (),
    ) -> object:
        calls.append(_Call(settings, messages, model, temperature, images))
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(classifier, "chat_json", chat)
    return calls


def _payload(**flags: object) -> dict[str, object]:
    return {**_NEUTRAL, **flags}


def test_empty_description_is_neutral_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    verdict = classifier.classify_description("ru", "query", "   ", _settings())

    assert verdict == classifier.Verdict(True, True, False, False, "")
    assert calls == []


def test_description_prompt_carries_language_query_and_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    classifier.classify_description("ru", "кухня", "рецепт борща", _settings())

    assert len(calls) == 1
    call = calls[0]
    assert call.model == "deepseek-v4.1-flash"
    assert call.temperature == 0.0
    assert call.images == ()
    system = str(call.messages[0]["content"])
    user = str(call.messages[1]["content"])
    assert "ru (Русский)" in system
    assert "language_ok" in system
    assert "кухня" in user
    assert "рецепт борща" in user


def test_description_reads_every_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_chat(
        monkeypatch,
        _payload(language_ok=False, adult=False, children=True, off_topic=True, reason="sign"),
    )

    verdict = classifier.classify_description("ru", "query", "text", _settings())

    assert verdict == classifier.Verdict(
        language_ok=False,
        adult=False,
        children=True,
        off_topic=True,
        reason="sign",
    )


def test_frames_are_sent_to_the_vision_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)
    frames = (b"one", b"two", b"three")

    classifier.classify_frames("ru", "кухня", frames, _settings())

    assert len(calls) == 1
    assert calls[0].model == "vision-model"
    assert calls[0].images == frames
    assert calls[0].messages[0]["role"] == "system"
    assert "video frames" in str(calls[0].messages[0]["content"])


def test_frames_require_a_vision_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    with pytest.raises(LlmError, match="модель"):
        classifier.classify_frames("ru", "query", (b"one",), _settings(vision_model=" "))

    assert calls == []


def test_frames_require_at_least_one_image(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    with pytest.raises(LlmError, match="кадров"):
        classifier.classify_frames("ru", "query", (), _settings())

    assert calls == []


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not a verdict",
        {"language_ok": True, "adult": True, "children": False},
        _payload(language_ok=1),
        _payload(adult="yes"),
    ],
)
def test_unusable_answer_is_an_llm_error(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    _fake_chat(monkeypatch, payload)

    with pytest.raises(LlmError):
        classifier.classify_description("ru", "query", "text", _settings())


def test_missing_reason_becomes_an_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _payload()
    payload.pop("reason")
    _fake_chat(monkeypatch, payload)

    verdict = classifier.classify_description("ru", "query", "text", _settings())

    assert verdict.reason == ""


def _clear_classifier_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CLASSIFIER_ENABLED",
        "CLASSIFIER_MODEL",
        "CLASSIFIER_VISION_MODEL",
        "CLASSIFIER_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)


def test_classifier_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)

    settings = ClassifierSettings()

    assert settings.enabled is False
    assert settings.model == "deepseek-v4.1-flash"
    assert settings.vision_model == ""
    assert settings.timeout_seconds == 60


def test_classifier_settings_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)
    monkeypatch.setenv("CLASSIFIER_ENABLED", "true")
    monkeypatch.setenv("CLASSIFIER_MODEL", "text-model")
    monkeypatch.setenv("CLASSIFIER_VISION_MODEL", "vision-model")
    monkeypatch.setenv("CLASSIFIER_TIMEOUT", "30")

    settings = ClassifierSettings()

    assert settings.enabled is True
    assert settings.model == "text-model"
    assert settings.vision_model == "vision-model"
    assert settings.timeout_seconds == 30


def test_classifier_settings_reject_a_short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)
    monkeypatch.setenv("CLASSIFIER_TIMEOUT", "4")

    with pytest.raises(ValidationError):
        ClassifierSettings()
    with pytest.raises(ConfigError, match="CLASSIFIER_TIMEOUT"):
        load_classifier_settings()
