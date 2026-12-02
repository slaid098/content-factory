"""LLM checks of a supplier video description and its frames.

The description is classified by the text model; the frames are scored by
Clef. The prompt, the description, the frames and the API key never reach the
logs; an unusable answer becomes :class:`LlmResponseError` without the
response body.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from content_factory.config.settings import ClassifierSettings
from content_factory.constants import language_label
from content_factory.exceptions.supplier import LlmError, LlmResponseError
from content_factory.schemas.supplier.results import Verdict
from content_factory.services.supplier.clef import ClefClient
from content_factory.services.supplier.llm import chat_json

_FLAGS = ("language_ok", "adult", "children", "off_topic")
_RESPONSE_SHAPE = (
    '{"language_ok": bool, "adult": bool, "children": bool, "off_topic": bool, "reason": "..."}'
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
        return Verdict(language_ok=True, adult=True, children=False, off_topic=False)
    messages = [
        {"role": "system", "content": _system_prompt(language)},
        {"role": "user", "content": _user_prompt(query, text)},
    ]
    payload = chat_json(settings, messages, model=settings.model)
    return _verdict(payload)


def classify_frames(
    frames: Sequence[bytes],
    settings: ClassifierSettings,
) -> Verdict:
    """Check the extracted frames of a downloaded video with Clef.

    Every frame is sent to Clef; the highest score of a question over all
    frames decides. A score of exactly ``0.5`` rejects the video. Clef sees
    images only and cannot hear the audio, so the frame check never judges the
    language.

    Args:
        frames: One to three JPEG frames extracted from the video.
        settings: Classifier settings with the endpoint and the Clef model.

    Returns:
        The frame verdict: ``language_ok`` always true, ``adult`` the inverse
        of ``off_topic``.

    Raises:
        LlmError: There are no frames, Clef failed or it returned an answer
            that cannot be trusted.
    """
    images = tuple(frames)
    if not images:
        raise LlmError("нет кадров для проверки")
    client = ClefClient(settings)
    children = 0.0
    off_topic = 0.0
    for image in images:
        scores = client.scores(image)
        children = max(children, scores["children"])
        off_topic = max(off_topic, scores["off_topic"])
    return _frame_verdict(children, off_topic)


def _system_prompt(language: str) -> str:
    """Build the system prompt of the description check."""
    name = language_label(language)
    return f"""You classify TikTok videos for an adult dating content channel.
Return only a JSON object without markdown:
{_RESPONSE_SHAPE}
Language: {language} ({name}).

Rules:
- language_ok: true only when the video description is in {language} ({name});
  false only on an explicit sign of another language;
- adult: true when the topic is adult everyday life, such as relationships,
  dating, work, home, money, health, travel and hobbies; false only when it is
  clearly not meant for an adult audience;
- children: true only when a child or a minor is clearly mentioned;
- off_topic: true only when the text is clearly unrelated to adult
  everyday life;
- Do not reject on a guess: a flag may be negative only on an explicit sign
  in the video description.
- reason: one short sentence naming the explicit sign, or an empty string.
Return JSON only, with no explanation."""


def _user_prompt(query: str, description: str) -> str:
    """Build the user prompt with the description text."""
    return f"Search query: {query}\nDescription:\n{description}"


def _frame_verdict(children: float, off_topic: float) -> Verdict:
    """Turn the highest frame scores into the verdict of the video."""
    child = children >= _FRAME_THRESHOLD
    unrelated = off_topic >= _FRAME_THRESHOLD
    return Verdict(
        language_ok=True,
        adult=not unrelated,
        children=child,
        off_topic=unrelated,
        reason=_frame_reason(children, off_topic, child, unrelated),
    )


def _frame_reason(
    children: float,
    off_topic: float,
    child: bool,
    unrelated: bool,
) -> str:
    """Name the first question that rejected the frames."""
    if child:
        return f"children {children:.2f}"
    if unrelated:
        return f"off_topic {off_topic:.2f}"
    return ""


def _verdict(payload: object) -> Verdict:
    """Read the required boolean flags and the optional reason."""
    if not isinstance(payload, Mapping):
        raise LlmResponseError("классификатор вернул не объект")
    flags = {field: _flag(payload, field) for field in _FLAGS}
    reason = payload.get("reason")
    return Verdict(
        language_ok=flags["language_ok"],
        adult=flags["adult"],
        children=flags["children"],
        off_topic=flags["off_topic"],
        reason=reason.strip() if isinstance(reason, str) else "",
    )


def _flag(payload: Mapping[str, object], field: str) -> bool:
    """Return one required boolean flag or fail the whole answer."""
    value = payload.get(field)
    if not isinstance(value, bool):
        raise LlmResponseError(f"классификатор не вернул {field}")
    return value


__all__ = ["Verdict", "classify_description", "classify_frames"]
