"""LLM checks of a supplier video description and its frames.

The description is classified by the text model; the frames are scored by
Clef. The prompt, the description, the frames and the API key never reach the
logs; an unusable answer becomes :class:`LlmResponseError` without the
response body. The prompt text is one language; only the target language code
and its label change with the profile. Machine JSON keys and rejection reasons
stay English.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from content_factory.config.settings import ClassifierSettings
from content_factory.constants import language_label
from content_factory.exceptions.supplier import LlmError, LlmResponseError
from content_factory.schemas.supplier.results import Verdict
from content_factory.services.supplier.clef import (
    QUESTIONS as CLEF_QUESTIONS,
)
from content_factory.services.supplier.clef import (
    ClefClient,
)
from content_factory.services.supplier.llm import chat_json

_FLAGS = ("language_ok", "children", "teenagers", "nudity")
_QUESTIONS = tuple(CLEF_QUESTIONS)
_RESPONSE_SHAPE = (
    '{"language_ok": bool, "children": bool, "teenagers": bool, "nudity": bool, "reason": "..."}'
)
_FRAME_THRESHOLD = 0.5


def classify_description(
    language: str,
    query: str,
    description: str,
    settings: ClassifierSettings,
) -> Verdict:
    """Check the description of a video before it is downloaded.

    An empty description is neutral: the video stays, because there is no
    explicit sign to reject it.

    Args:
        language: Language code the video must be written in.
        query: Search query that found the video.
        description: Video description from the page metadata.
        settings: Classifier settings with the endpoint and the text model.

    Returns:
        The verdict of the model, or neutral flags for an empty description.

    Raises:
        LlmError: The model failed or returned an unusable answer.
    """
    text = description.strip()
    if not text:
        return Verdict(language_ok=True, children=False, teenagers=False, nudity=False)
    messages = [
        {"role": "system", "content": _system_prompt(language)},
        {"role": "user", "content": _user_prompt(language, query, text)},
    ]
    payload = chat_json(settings, messages, model=settings.model)
    return _verdict(payload)


def classify_frames(
    frames: Sequence[bytes],
    settings: ClassifierSettings,
) -> Verdict:
    """Check the extracted frames of a downloaded video with Clef.

    Every frame is sent to Clef; the highest score of each question over all
    frames decides. A score of exactly ``0.5`` rejects the video. Clef sees
    images only and cannot hear the audio, so the frame check never judges the
    language.

    Args:
        frames: One to three JPEG frames extracted from the video.
        settings: Classifier settings with the endpoint and the Clef model.

    Returns:
        The frame verdict: ``language_ok`` always true and the three content
        bans by their highest scores.

    Raises:
        LlmError: There are no frames, Clef failed or it returned an answer
            that cannot be trusted.
    """
    images = tuple(frames)
    if not images:
        raise LlmError("нет кадров для проверки")
    client = ClefClient(settings)
    scores: dict[str, float] = dict.fromkeys(_QUESTIONS, 0.0)
    for image in images:
        frame_scores = client.scores(image)
        for question in _QUESTIONS:
            scores[question] = max(scores[question], frame_scores[question])
    return _frame_verdict(scores["children"], scores["teenagers"], scores["nudity"])


def _system_prompt(language: str) -> str:
    """Build the system prompt of the description check."""
    name = language_label(language)
    return f"""You classify TikTok videos for a short-form video channel.
Return only a JSON object without markdown:
{_RESPONSE_SHAPE}
Language: {language} ({name}).

Rules:
- language_ok: true only when the video description is in {language} ({name});
  false only on an explicit sign of another language;
- children: true only when a child under 13 is clearly mentioned;
- teenagers: true only when a teenager aged 13-17 is clearly mentioned;
- nudity: true only when nudity or an explicitly sexual shot is clearly
  mentioned;
- Do not reject on a guess: children, teenagers and nudity may be true only
  on an explicit sign in the video description.
- reason: one short sentence naming the explicit sign, or an empty string.
Return JSON only, with no explanation."""


def _user_prompt(language: str, query: str, description: str) -> str:
    """Build the user prompt with the language and the description text."""
    name = language_label(language)
    return f"Language: {language} ({name}).\nSearch query: {query}\nDescription:\n{description}"


def _frame_verdict(children: float, teenagers: float, nudity: float) -> Verdict:
    """Turn the highest frame scores into the verdict of the video."""
    child = children >= _FRAME_THRESHOLD
    teenager = teenagers >= _FRAME_THRESHOLD
    nude = nudity >= _FRAME_THRESHOLD
    return Verdict(
        language_ok=True,
        children=child,
        teenagers=teenager,
        nudity=nude,
        reason=_frame_reason(children, teenagers, nudity, child, teenager, nude),
    )


def _frame_reason(
    children: float,
    teenagers: float,
    nudity: float,
    child: bool,
    teenager: bool,
    nude: bool,
) -> str:
    """Name the first question that rejected the frames."""
    if child:
        return f"children {children:.2f}"
    if teenager:
        return f"teenagers {teenagers:.2f}"
    if nude:
        return f"nudity {nudity:.2f}"
    return ""


def _verdict(payload: object) -> Verdict:
    """Read the required boolean flags and the optional reason."""
    if not isinstance(payload, Mapping):
        raise LlmResponseError("классификатор вернул не объект")
    flags = {field: _flag(payload, field) for field in _FLAGS}
    reason = payload.get("reason")
    return Verdict(
        language_ok=flags["language_ok"],
        children=flags["children"],
        teenagers=flags["teenagers"],
        nudity=flags["nudity"],
        reason=reason.strip() if isinstance(reason, str) else "",
    )


def _flag(payload: Mapping[str, object], field: str) -> bool:
    """Return one required boolean flag or fail the whole answer."""
    value = payload.get(field)
    if not isinstance(value, bool):
        raise LlmResponseError(f"классификатор не вернул {field}")
    return value


__all__ = ["Verdict", "classify_description", "classify_frames"]
