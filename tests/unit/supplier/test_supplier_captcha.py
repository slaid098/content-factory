"""The screenshot page classifier of the supplier against mocked Clef answers."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from loguru import logger
from pydantic import SecretStr

from content_factory.config.settings import ClassifierSettings
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.captcha import CaptchaKind, CaptchaVerdict
from content_factory.services.supplier import captcha
from content_factory.services.supplier.captcha import classify_page

_URL = "https://www.tiktok.com/search?q=test"
_DOM = "<div>лента</div>"
_PNG = b"\x89PNG\r\n\x1a\n"


def _settings(*, enabled: bool = True) -> ClassifierSettings:
    return ClassifierSettings(
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        enabled=enabled,
    )


def _logs(action: Callable[[], object]) -> list[str]:
    """Run a classifier call and return the log messages it wrote."""
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        action()
    finally:
        logger.remove(sink)
    return messages


def _forbid_clef(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("Clef must not be created while the classifier is off")

    monkeypatch.setattr(captcha, "_ClefClient", _Client)


def _fake_scores(
    monkeypatch: pytest.MonkeyPatch,
    scores: dict[str, float] | Exception,
) -> list[bytes]:
    images: list[bytes] = []

    class _Client:
        def __init__(
            self,
            settings: ClassifierSettings,
            *,
            questions: dict[str, str],
            state: str,
            error_cls: type[Exception],
        ) -> None:
            self.questions = questions
            self.state = state
            self.error_cls = error_cls

        def scores(self, png: bytes) -> dict[str, float]:
            images.append(png)
            if isinstance(scores, Exception):
                raise scores
            return scores

    monkeypatch.setattr(captcha, "_ClefClient", _Client)
    return images


@pytest.mark.parametrize(
    ("scores", "kind"),
    [
        ({"captcha": 0.9, "feed": 0.1, "error": 0.2}, CaptchaKind.CAPTCHA),
        ({"captcha": 0.1, "feed": 0.9, "error": 0.2}, CaptchaKind.EMPTY),
        ({"captcha": 0.1, "feed": 0.2, "error": 0.9}, CaptchaKind.UNAVAILABLE),
    ],
)
def test_the_winning_question_decides_the_page(
    monkeypatch: pytest.MonkeyPatch,
    scores: dict[str, float],
    kind: CaptchaKind,
) -> None:
    images = _fake_scores(monkeypatch, scores)

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(kind, 0.9)
    assert images == [_PNG]


def test_a_score_at_the_threshold_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, {"captcha": 0.7, "feed": 0.2, "error": 0.1})

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.CAPTCHA, 0.7)


def test_a_score_below_the_threshold_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, {"captcha": 0.69, "feed": 0.2, "error": 0.1})

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.69)


def test_a_tied_maximum_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, {"captcha": 0.8, "feed": 0.8, "error": 0.1})

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.8)


def test_a_clef_error_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, LlmError("Clef недоступен"))

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)


def test_a_captcha_url_settles_the_page_without_clef(monkeypatch: pytest.MonkeyPatch) -> None:
    images = _fake_scores(monkeypatch, {"captcha": 0.1, "feed": 0.9, "error": 0.0})

    verdict = classify_page("https://www.tiktok.com/verify", _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.CAPTCHA, 1.0)
    assert images == []


def test_a_captcha_text_settles_the_page_without_clef(monkeypatch: pytest.MonkeyPatch) -> None:
    images = _fake_scores(monkeypatch, {"captcha": 0.1, "feed": 0.9, "error": 0.0})

    verdict = classify_page(_URL, "Пожалуйста, подтвердите, что вы не робот", _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.CAPTCHA, 1.0)
    assert images == []


@pytest.mark.parametrize(
    ("url", "dom"),
    [
        ("https://www.tiktok.com/verify", _DOM),
        (_URL, "Пожалуйста, подтвердите, что вы не робот"),
    ],
)
def test_the_disabled_classifier_still_catches_a_captcha(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    dom: str,
) -> None:
    _forbid_clef(monkeypatch)

    verdict = classify_page(url, dom, _PNG, _settings(enabled=False))

    assert verdict == CaptchaVerdict(CaptchaKind.CAPTCHA, 1.0)


def test_the_disabled_classifier_does_not_block_a_normal_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_clef(monkeypatch)

    verdict = classify_page(_URL, _DOM, _PNG, _settings(enabled=False))

    assert verdict == CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)


def test_an_empty_screenshot_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    images = _fake_scores(monkeypatch, {"captcha": 0.1, "feed": 0.9, "error": 0.0})

    verdict = classify_page(_URL, _DOM, b"", _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    assert images == []


def test_a_malformed_url_still_reaches_clef(monkeypatch: pytest.MonkeyPatch) -> None:
    images = _fake_scores(monkeypatch, {"captcha": 0.1, "feed": 0.9, "error": 0.0})

    verdict = classify_page("http://[::1", _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.EMPTY, 0.9)
    assert images == [_PNG]


def test_classify_page_uses_the_page_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[dict[str, str], str, type[Exception]]] = []

    class _Client:
        def __init__(
            self,
            settings: ClassifierSettings,
            *,
            questions: dict[str, str],
            state: str,
            error_cls: type[Exception],
        ) -> None:
            seen.append((questions, state, error_cls))

        def scores(self, png: bytes) -> dict[str, float]:
            return {"captcha": 0.1, "feed": 0.9, "error": 0.0}

    monkeypatch.setattr(captcha, "_ClefClient", _Client)

    verdict = classify_page(_URL, _DOM, _PNG, _settings())

    assert verdict == CaptchaVerdict(CaptchaKind.EMPTY, 0.9)
    questions, state, error_cls = seen[0]
    assert questions == captcha.QUESTIONS
    assert set(questions) == {"captcha", "feed", "error"}
    assert state == captcha.STATE
    assert error_cls is LlmError


def test_disabled_classifier_logs_the_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_clef(monkeypatch)

    messages = _logs(lambda: classify_page(_URL, _DOM, _PNG, _settings(enabled=False)))

    assert any(
        "reason=classifier_disabled" in message and "kind=unavailable" in message
        for message in messages
    )


def test_an_empty_screenshot_logs_the_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, {"captcha": 0.1, "feed": 0.9, "error": 0.0})

    messages = _logs(lambda: classify_page(_URL, _DOM, b"", _settings()))

    assert any(
        "reason=empty_screenshot" in message and "kind=unavailable" in message
        for message in messages
    )


def test_a_clef_error_logs_the_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scores(monkeypatch, LlmError("Clef недоступен"))

    messages = _logs(lambda: classify_page(_URL, _DOM, _PNG, _settings()))

    assert any(
        "reason=clef_error" in message and "kind=unavailable" in message for message in messages
    )


def test_a_clef_verdict_logs_its_kind_score_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_scores(monkeypatch, {"captcha": 0.9, "feed": 0.1, "error": 0.2})

    messages = _logs(lambda: classify_page(_URL, _DOM, _PNG, _settings()))

    assert any(
        "reason=clef_verdict" in message and "kind=captcha" in message and "score=0.9" in message
        for message in messages
    )
