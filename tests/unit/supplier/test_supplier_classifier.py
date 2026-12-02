from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from content_factory.config.settings import (
    ClassifierSettings,
    load_classifier_settings,
)
from content_factory.exceptions.errors import ConfigError
from content_factory.exceptions.supplier import LlmError, LlmResponseError
from content_factory.schemas.supplier.results import Verdict
from content_factory.services.supplier import classifier, descriptions, frames
from content_factory.services.supplier import clef as supplier_clef

_NEUTRAL = {
    "language_ok": True,
    "children": False,
    "teenagers": False,
    "nudity": False,
    "reason": "",
}


def _settings(*, clef_model: str = "clef") -> ClassifierSettings:
    return ClassifierSettings(
        enabled=True,
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        clef_model=clef_model,
    )


@dataclass
class _Call:
    settings: ClassifierSettings
    messages: list[dict[str, Any]]
    model: str | None
    temperature: float


def _fake_chat(monkeypatch: pytest.MonkeyPatch, payload: object) -> list[_Call]:
    calls: list[_Call] = []

    def chat(
        settings: ClassifierSettings,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
    ) -> object:
        calls.append(_Call(settings, messages, model, temperature))
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(classifier, "chat_json", chat)
    return calls


def _fake_clef(
    monkeypatch: pytest.MonkeyPatch,
    scores: dict[str, float] | list[dict[str, float]] | Exception,
) -> list[bytes]:
    frames: list[bytes] = []

    class _Client:
        def __init__(self, settings: ClassifierSettings) -> None:
            self.settings = settings

        def scores(self, png: bytes) -> dict[str, float]:
            frames.append(png)
            if isinstance(scores, Exception):
                raise scores
            if isinstance(scores, list):
                return scores[len(frames) - 1]
            return scores

    monkeypatch.setattr(classifier, "ClefClient", _Client)
    return frames


def _payload(**flags: object) -> dict[str, object]:
    return {**_NEUTRAL, **flags}


def test_empty_description_is_neutral_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    verdict = classifier.classify_description("ru", "query", "   ", _settings())

    assert verdict == classifier.Verdict(True, False, False, False, "")
    assert calls == []


@pytest.mark.parametrize(
    ("language", "language_line"),
    [
        ("ru", "Language: ru (Русский)."),
        ("en", "Language: en (Английский)."),
    ],
)
def test_description_prompt_carries_language_in_both_messages(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    language_line: str,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    classifier.classify_description(language, "кухня", "рецепт борща", _settings())

    assert len(calls) == 1
    call = calls[0]
    assert call.model == "deepseek-v4.1-flash"
    assert call.temperature == 0.0
    system = str(call.messages[0]["content"])
    user = str(call.messages[1]["content"])
    assert language_line in system
    assert language_line in user
    assert "language_ok" in system
    assert "кухня" in user
    assert "рецепт борща" in user


def test_unknown_language_uses_its_upper_code_in_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    classifier.classify_description("xx", "query", "text", _settings())

    system = str(calls[0].messages[0]["content"])
    user = str(calls[0].messages[1]["content"])
    assert "Language: xx (XX)." in system
    assert "Language: xx (XX)." in user


def test_description_prompt_rules_do_not_depend_on_the_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_chat(monkeypatch, _NEUTRAL)

    classifier.classify_description("ru", "кухня", "рецепт борща", _settings())
    classifier.classify_description("en", "kitchen", "borscht recipe", _settings())

    ru_system = str(calls[0].messages[0]["content"])
    en_system = str(calls[1].messages[0]["content"])
    for rule in (
        "children: true only when a child under 13 is clearly mentioned",
        "teenagers: true only when a teenager aged 13-17 is clearly mentioned",
        "nudity: true only when nudity or an explicitly sexual shot is clearly",
    ):
        assert rule in ru_system
        assert rule in en_system
    assert "adult everyday life" not in ru_system
    assert "off_topic" not in ru_system
    assert "adult dating" not in ru_system
    assert "dating content" not in ru_system


def test_system_prompt_instructions_are_identical_between_languages() -> None:
    ru_body = classifier._system_prompt("ru").replace("ru (Русский)", "<language>")
    en_body = classifier._system_prompt("en").replace("en (Английский)", "<language>")

    assert ru_body == en_body


def test_description_reads_every_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_chat(
        monkeypatch,
        _payload(
            language_ok=False,
            children=True,
            teenagers=True,
            nudity=True,
            reason="sign",
        ),
    )

    verdict = classifier.classify_description("ru", "query", "text", _settings())

    assert verdict == classifier.Verdict(
        language_ok=False,
        children=True,
        teenagers=True,
        nudity=True,
        reason="sign",
    )


def test_every_frame_is_sent_to_clef_and_the_maximum_decides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames = (b"one", b"two", b"three")
    scores = [
        {"children": 0.1, "teenagers": 0.2, "nudity": 0.3},
        {"children": 0.7, "teenagers": 0.4, "nudity": 0.9},
        {"children": 0.2, "teenagers": 0.8, "nudity": 0.1},
    ]
    calls = _fake_clef(monkeypatch, scores)

    verdict = classifier.classify_frames(frames, _settings())

    assert calls == list(frames)
    assert verdict.children is True
    assert verdict.teenagers is True
    assert verdict.nudity is True
    assert verdict.language_ok is True
    assert verdict.reason == "children 0.70"


def test_low_scores_keep_an_animal_nature_or_food_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_clef(
        monkeypatch,
        {"children": 0.49, "teenagers": 0.49, "nudity": 0.49},
    )

    verdict = classifier.classify_frames((b"one",), _settings())

    assert calls == [b"one"]
    assert verdict.children is False
    assert verdict.teenagers is False
    assert verdict.nudity is False
    assert verdict.language_ok is True
    assert verdict.reason == ""


@pytest.mark.parametrize(
    ("scores", "reason"),
    [
        ({"children": 0.5, "teenagers": 0.0, "nudity": 0.0}, "frame_children"),
        ({"children": 0.0, "teenagers": 0.5, "nudity": 0.0}, "frame_teenagers"),
        ({"children": 0.0, "teenagers": 0.0, "nudity": 0.5}, "frame_nudity"),
    ],
)
def test_scores_at_the_threshold_reject_the_frames(
    monkeypatch: pytest.MonkeyPatch,
    scores: dict[str, float],
    reason: str,
) -> None:
    _fake_clef(monkeypatch, scores)

    verdict = classifier.classify_frames((b"one",), _settings())

    assert frames.frame_reason(verdict) == reason
    assert verdict.children is (scores["children"] >= 0.5)
    assert verdict.teenagers is (scores["teenagers"] >= 0.5)
    assert verdict.nudity is (scores["nudity"] >= 0.5)
    assert verdict.language_ok is True


def test_frame_reason_follows_the_fixed_order() -> None:
    assert frames.frame_reason(Verdict(True, True, True, True)) == "frame_children"
    assert frames.frame_reason(Verdict(True, False, True, True)) == "frame_teenagers"
    assert frames.frame_reason(Verdict(True, False, False, True)) == "frame_nudity"
    assert frames.frame_reason(Verdict(True, False, False, False)) is None


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [
        (Verdict(False, False, False, False), "classifier_language"),
        (Verdict(False, True, True, True), "classifier_language"),
        (Verdict(True, True, False, False), "classifier_children"),
        (Verdict(True, True, True, True), "classifier_children"),
        (Verdict(True, False, True, False), "classifier_teenagers"),
        (Verdict(True, False, True, True), "classifier_teenagers"),
        (Verdict(True, False, False, True), "classifier_nudity"),
        (Verdict(True, False, False, False), None),
    ],
)
def test_description_reason_names_the_first_ban(verdict: Verdict, reason: str | None) -> None:
    assert descriptions._description_reason(verdict) == reason


def test_empty_frames_are_an_llm_error_without_a_clef_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_clef(
        monkeypatch,
        {"children": 0.0, "teenagers": 0.0, "nudity": 0.0},
    )

    with pytest.raises(LlmError, match="кадров"):
        classifier.classify_frames((), _settings())

    assert calls == []


def test_clef_failure_is_an_llm_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_clef(monkeypatch, LlmError("Clef недоступен"))

    with pytest.raises(LlmError, match="недоступен"):
        classifier.classify_frames((b"one",), _settings())


def _frame_transport(
    handler: Any,
) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_frame_client_rejects_an_unusable_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"answers": {}}, request=request)

    with _frame_transport(handler) as http:
        client = supplier_clef.ClefClient(_settings(), client=http, sleep=lambda _: None)

        with pytest.raises(LlmError, match="число"):
            client.scores(b"png")


def test_frame_client_sends_exactly_three_questions() -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        answers = {name: {"noul": 0.0} for name in ("children", "teenagers", "nudity")}
        return httpx.Response(200, json={"answers": answers}, request=request)

    with _frame_transport(handler) as http:
        client = supplier_clef.ClefClient(_settings(), client=http, sleep=lambda _: None)

        client.scores(b"png")

    assert set(payloads[0]["questions"]) == {"children", "teenagers", "nudity"}
    assert "off_topic" not in payloads[0]["questions"]
    assert payloads[0]["state"] == supplier_clef.STATE


def test_frame_client_retries_a_network_error_then_fails() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("down", request=request)

    with _frame_transport(handler) as http:
        client = supplier_clef.ClefClient(_settings(), client=http, sleep=lambda _: None)

        with pytest.raises(LlmError, match="не ответил"):
            client.scores(b"png")

    assert len(calls) == 2


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not a verdict",
        {"language_ok": True, "children": False, "teenagers": False},
        {"language_ok": True, "children": False, "nudity": False},
        _payload(language_ok=1),
        _payload(children="yes"),
        {"language_ok": True, "adult": True, "children": False, "off_topic": False},
    ],
)
def test_unusable_answer_is_a_response_error(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    _fake_chat(monkeypatch, payload)

    with pytest.raises(LlmResponseError):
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
        "CLASSIFIER_CLEF_MODEL",
        "CLASSIFIER_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)


def test_classifier_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)

    settings = ClassifierSettings()

    assert settings.enabled is False
    assert settings.model == "deepseek-v4.1-flash"
    assert settings.clef_model == "clef"
    assert settings.timeout_seconds == 60
    assert not hasattr(settings, "vision_model")


def test_classifier_settings_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)
    monkeypatch.setenv("CLASSIFIER_ENABLED", "true")
    monkeypatch.setenv("CLASSIFIER_MODEL", "text-model")
    monkeypatch.setenv("CLASSIFIER_CLEF_MODEL", "clef-flash")
    monkeypatch.setenv("CLASSIFIER_TIMEOUT", "30")

    settings = ClassifierSettings()

    assert settings.enabled is True
    assert settings.model == "text-model"
    assert settings.clef_model == "clef-flash"
    assert settings.timeout_seconds == 30


def test_classifier_settings_reject_a_short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_classifier_env(monkeypatch)
    monkeypatch.setenv("CLASSIFIER_TIMEOUT", "4")

    with pytest.raises(ValidationError):
        ClassifierSettings()
    with pytest.raises(ConfigError, match="CLASSIFIER_TIMEOUT"):
        load_classifier_settings()
