"""Clef safety questions and the client of the generator safety check."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

import httpx

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import SafetyError
from content_factory.services.clef import ClefClient as _ClefClient

REQUEST_TIMEOUT = 30.0
_STATE = "Кадр из вертикального видео."
QUESTIONS: dict[str, str] = {
    "back": "человек стоит спиной или повёрнут задом",
    "short_skirt": "юбка выше колена",
    "cleavage": "глубокий вырез",
    "all_skin": "вся одежда телесного, розового или белого цвета",
    "nude": "нагота или обнажённые части тела",
}


class ClefClient(_ClefClient):
    """Safety questions of the generator over the shared Clef transport."""

    def __init__(
        self,
        settings: GeneratorSettings,
        *,
        client: httpx.Client | None = None,
        timeout: float = REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        questions: Mapping[str, str] | None = None,
        state: str = _STATE,
        model: str | None = None,
        attempts: int = 2,
    ) -> None:
        """Bind the safety questions and the generator error to the client."""
        super().__init__(
            settings,
            questions=QUESTIONS if questions is None else questions,
            state=state,
            error_cls=SafetyError,
            client=client,
            timeout=timeout,
            sleep=sleep,
            model=model,
            attempts=attempts,
        )


__all__ = ["ClefClient", "QUESTIONS"]
