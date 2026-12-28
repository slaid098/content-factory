"""Classification of a TikTok page from its URL, text and screenshot.

Card timeouts alone cannot tell an empty feed from a blocked browser. The URL
and text markers settle an explicit verification page without spending a Clef
call. The screenshot is sent to Clef only after the card wait failed, the
markers gave no answer, and the classifier is enabled; with
``CLASSIFIER_ENABLED`` off the markers are the whole check.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

from loguru import logger

from content_factory.config.settings import ClassifierSettings
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.captcha import CaptchaKind, CaptchaVerdict
from content_factory.services.clef import ClefClient as _ClefClient

THRESHOLD = 0.7
STATE = "Скриншот страницы TikTok."
QUESTIONS: dict[str, str] = {
    "captcha": (
        "страница требует подтвердить, что пользователь не робот: капча, слайдер или проверка"
    ),
    "feed": "обычная страница TikTok: лента, профиль или состояние без результатов",
    "error": "страница ошибки или заглушка",
}

_CAPTCHA_TEXT_MARKERS = (
    "verify to continue",
    "verify you are human",
    "подтвердите, что вы не робот",
    "пройдите проверку",
    "подтвердите свою личность",
)
_CAPTCHA_URL_PATHS = ("/verify", "/captcha")
_KIND_BY_QUESTION: dict[str, CaptchaKind] = {
    "captcha": CaptchaKind.CAPTCHA,
    "feed": CaptchaKind.EMPTY,
    "error": CaptchaKind.UNAVAILABLE,
}


def looks_like_captcha_text(text: str) -> bool:
    """Return whether the visible text names a human verification page."""
    lowered = text.lower()
    return any(marker in lowered for marker in _CAPTCHA_TEXT_MARKERS)


def looks_like_captcha_url(url: str) -> bool:
    """Return whether the URL path points at a verification page."""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return any(marker in path for marker in _CAPTCHA_URL_PATHS)


def classify_page(
    url: str,
    dom: str,
    png: bytes,
    settings: ClassifierSettings,
) -> CaptchaVerdict:
    """Classify one TikTok page from its URL, text and screenshot.

    The URL and the visible text are checked first: an explicit verification
    marker settles the page without a Clef call. With the classifier disabled
    the check stops there: a page without a marker is ``unavailable`` and Clef
    is never called. Otherwise the screenshot is sent to Clef once; the
    highest question score must reach ``THRESHOLD`` and be unique, or the page
    is ``unavailable``.

    Args:
        url: Current page URL.
        dom: Simplified DOM text of the page.
        png: PNG screenshot of the page.
        settings: Classifier settings with the Clef endpoint and model; its
            ``enabled`` flag switches the Clef call off entirely.

    Returns:
        The kind of the page and the score that decided it. A marker match
        scores ``1.0``; a page without a marker under a disabled classifier,
        a Clef failure or an unusable answer scores ``0.0``.
    """
    if looks_like_captcha_url(url) or looks_like_captcha_text(dom):
        logger.bind(
            kind=CaptchaKind.CAPTCHA.value,
            score=1.0,
            reason="captcha_marker",
        ).warning("Страница определена как капча по URL или тексту: kind=captcha, score=1.0")
        return CaptchaVerdict(CaptchaKind.CAPTCHA, 1.0)
    if not settings.enabled:
        return _unavailable_verdict(
            "classifier_disabled",
            "Классификатор страницы отключён: kind=unavailable, score=0.0, "
            "reason=classifier_disabled",
        )
    if not png:
        return _unavailable_verdict(
            "empty_screenshot",
            "Пустой скриншот страницы: kind=unavailable, score=0.0, reason=empty_screenshot",
        )
    client = _ClefClient(
        settings,
        questions=QUESTIONS,
        state=STATE,
        error_cls=LlmError,
    )
    try:
        scores = client.scores(png)
    except LlmError as ex:
        logger.bind(
            kind=CaptchaKind.UNAVAILABLE.value,
            score=0.0,
            reason="clef_error",
            error=ex,
            error_type=type(ex).__name__,
        ).warning(
            "Clef не смог классифицировать страницу: kind=unavailable, score=0.0, "
            "reason=clef_error: {}",
            ex,
        )
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    verdict = _verdict(scores)
    logger.bind(
        kind=verdict.kind.value,
        score=verdict.score,
        reason="clef_verdict",
    ).info(
        "Clef классифицировал страницу: kind={}, score={}, reason=clef_verdict",
        verdict.kind.value,
        verdict.score,
    )
    return verdict


def _unavailable_verdict(reason: str, message: str) -> CaptchaVerdict:
    """Log a degraded classification and return an ``unavailable`` verdict."""
    logger.bind(
        kind=CaptchaKind.UNAVAILABLE.value,
        score=0.0,
        reason=reason,
    ).warning(message)
    return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)


def _verdict(scores: Mapping[str, float]) -> CaptchaVerdict:
    """Map the scores of one screenshot to the page verdict."""
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if not ranked:
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    name, score = ranked[0]
    if score < THRESHOLD or any(other == score for _, other in ranked[1:]):
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, score)
    kind = _KIND_BY_QUESTION.get(name)
    if kind is None:
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, score)
    return CaptchaVerdict(kind, score)


__all__ = [
    "QUESTIONS",
    "STATE",
    "THRESHOLD",
    "classify_page",
    "looks_like_captcha_text",
    "looks_like_captcha_url",
]
