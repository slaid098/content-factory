"""Failure policy of the supplier flows: pause, alert and reason.

The policy is a pure mapping from an exception to what the tick must do next.
It never sends an alert and never writes state: the flow applies the returned
action, so the mapping is cheap to test and cannot sleep inside a flow.
"""

from __future__ import annotations

from content_factory.exceptions.supplier import LlmResponseError, PermanentVideoError
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.supplier.policy import FailureAction
from content_factory.services.supplier.alerting import classify_crash

CAPTCHA_PAUSE_SECONDS = 60 * 60
CAPTCHA_REPEAT_PAUSE_SECONDS = 24 * 60 * 60
SEARCH_PAUSE_SECONDS = 60 * 60
MCP_PAUSE_SECONDS = 15 * 60
EXTERNAL_PAUSE_SECONDS = 24 * 60 * 60
BROKEN_LINK_PAUSE_SECONDS = 60 * 60
BROKEN_LINK_SERIES = 3
BROKEN_LINK_WAVE_SHARE = 0.2

_CAPTCHA_MARKERS = ("капча", "captcha")
_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "таймаут",
    "429",
    "500",
    "502",
    "503",
    "504",
    "connection",
    "connect",
    "network",
    "сеть",
    "временно недоступ",
    "llm недоступ",
)
_SEARCH_MARKERS = ("поиск недоступен", "search unavailable", "search is unavailable")
_BALANCE_MARKERS = (
    "баланс",
    "balance",
    "квота",
    "quota",
    "insufficient",
    "недостаточно средств",
    "402",
)


def captcha_action(*, streak: int) -> FailureAction:
    """Return the collector pause for a captcha.

    A captcha pauses the collector for an hour. When the previous captcha is
    still the last stored streak, this one is the second in a row and pauses
    the collector for a day.

    Args:
        streak: Stored captcha streak before this tick.

    Returns:
        The pause, the alert kind and the human-readable reason.
    """
    if streak > 0:
        return FailureAction(
            pause_seconds=CAPTCHA_REPEAT_PAUSE_SECONDS,
            alert=AlertKind.CAPTCHA_STREAK,
            reason="капча второй раз подряд",
        )
    return FailureAction(
        pause_seconds=CAPTCHA_PAUSE_SECONDS,
        alert=AlertKind.CAPTCHA_STREAK,
        reason="капча",
    )


def extraction_drift_action() -> FailureAction:
    """Return the alert of a page whose visible cards were not extracted.

    Drift is a page-shape failure, not an empty result: the step must report
    it and retry on the next tick without pausing the collector or the query
    step. The pause stays zero so three drift cycles cannot trigger the
    24-hour zero-production fuse.
    """
    return FailureAction(
        pause_seconds=0.0,
        alert=AlertKind.EXTRACTION_DRIFT,
        reason="видимые карточки страницы не извлечены",
    )


def broken_link_action(*, broken: int, wave: int) -> FailureAction | None:
    """Return the download pause of a wave of broken links.

    A single broken link is a row-level rejection and stays silent. A series
    of three, or more than a fifth of the wave, means the source is gone on a
    scale that makes further downloads useless for now.

    Args:
        broken: Rows rejected in the tick because their link is gone.
        wave: Rows the tick took.

    Returns:
        The pause and alert of a broken-link wave, or ``None`` for a normal
        rejection rate.
    """
    share = broken / wave if wave > 0 else 0.0
    if broken < BROKEN_LINK_SERIES and share <= BROKEN_LINK_WAVE_SHARE:
        return None
    return FailureAction(
        pause_seconds=BROKEN_LINK_PAUSE_SECONDS,
        alert=AlertKind.ALL_DOWNLOADS_FAILED,
        reason=f"битые ссылки: {broken} из {wave} за тик",
    )


def classify_failure(error: Exception, *, captcha_streak: int = 0) -> FailureAction:
    """Map a failed tick to its pause, alert and reason.

    Network errors, rate limits and timeouts retry on the next tick without a
    pause or an alert. An unusable model answer (``LlmResponseError``) retries
    the same way. A captcha pauses the collector, an unreachable search or MCP
    pauses the failing step, and an external cause such as an empty LLM balance,
    a full disk or missing permissions pauses the step for a day. A broken link
    is a row-level rejection and never alerts.

    Args:
        error: Exception caught by the flow.
        captcha_streak: Stored captcha streak before this tick; a positive
            value makes the current captcha the second one in a row.

    Returns:
        The pause, the alert kind and the human-readable reason.
    """
    if isinstance(error, PermanentVideoError):
        return FailureAction(0.0, None, "битая ссылка")
    if isinstance(error, LlmResponseError):
        return FailureAction(0.0, None, "нечитаемый ответ модели: повтор на следующем тике")

    message = str(error).lower()
    if any(marker in message for marker in _CAPTCHA_MARKERS):
        return captcha_action(streak=captcha_streak)
    if any(marker in message for marker in _TRANSIENT_MARKERS):
        return FailureAction(0.0, None, "сеть, 429 или 5xx: повтор на следующем тике")
    if any(marker in message for marker in _SEARCH_MARKERS):
        return FailureAction(
            SEARCH_PAUSE_SECONDS,
            AlertKind.NO_QUERIES,
            "поиск недоступен",
        )
    if any(marker in message for marker in _BALANCE_MARKERS):
        return FailureAction(
            EXTERNAL_PAUSE_SECONDS,
            AlertKind.SUPPLIER_CRASH,
            "нет баланса LLM или Vast.ai",
        )

    kind = classify_crash(error)
    if kind is AlertKind.BITBROWSER_UNAVAILABLE:
        return FailureAction(MCP_PAUSE_SECONDS, kind, "MCP или BitBrowser недоступен")
    if kind is AlertKind.STORAGE_ERROR:
        return FailureAction(
            EXTERNAL_PAUSE_SECONDS,
            kind,
            "диск полон или нет прав",
        )
    return FailureAction(0.0, kind, "неизвестная ошибка поставщика")


__all__ = [
    "BROKEN_LINK_PAUSE_SECONDS",
    "BROKEN_LINK_SERIES",
    "BROKEN_LINK_WAVE_SHARE",
    "CAPTCHA_PAUSE_SECONDS",
    "CAPTCHA_REPEAT_PAUSE_SECONDS",
    "EXTERNAL_PAUSE_SECONDS",
    "MCP_PAUSE_SECONDS",
    "SEARCH_PAUSE_SECONDS",
    "FailureAction",
    "broken_link_action",
    "captcha_action",
    "classify_failure",
    "extraction_drift_action",
]
