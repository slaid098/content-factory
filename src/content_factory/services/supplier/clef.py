"""Clef questions about the frames of a supplier video."""

from __future__ import annotations

import time
from collections.abc import Callable

import httpx

from content_factory.config.settings import ClassifierSettings
from content_factory.exceptions.supplier import LlmError
from content_factory.services.clef import ClefClient as _ClefClient

REQUEST_TIMEOUT = 30.0
STATE = "Кадр из вертикального видео."
QUESTIONS: dict[str, str] = {
    "children": "в кадре есть ребёнок или несовершеннолетний",
    "off_topic": (
        "кадр не относится ко взрослой повседневной жизни: отношения, дом, "
        "работа, деньги, здоровье, путешествия, хобби"
    ),
}


class ClefClient(_ClefClient):
    """Frame questions of the supplier over the shared Clef transport."""

    def __init__(
        self,
        settings: ClassifierSettings,
        *,
        client: httpx.Client | None = None,
        timeout: float = REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Bind the frame questions and the supplier error to the client."""
        super().__init__(
            settings,
            questions=QUESTIONS,
            state=STATE,
            error_cls=LlmError,
            client=client,
            timeout=timeout,
            sleep=sleep,
        )


__all__ = ["ClefClient", "QUESTIONS", "STATE"]
