"""LLM checks of a supplier video description and its frames.

The classifier answers one JSON object per call. The prompt, the description,
the frames and the API key never reach the logs; an unusable answer becomes
:class:`LlmError` without the response body.
"""

from __future__ import annotations

from collections.abc import Sequence

from content_factory.config.settings import ClassifierSettings
from content_factory.constants import language_label
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.results import Verdict
from content_factory.services.supplier.llm import chat_json

_FLAGS = ("language_ok", "adult", "children", "off_topic")
_RESPONSE_SHAPE = (
    '{"language_ok": bool, "adult": bool, "children": bool, "off_topic": bool, "reason": "..."}'
)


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
        {"role": "system", "content": _system_prompt(language, frames=False)},
        {"role": "user", "content": _user_prompt(query, text)},
    ]
    payload = chat_json(settings, messages, model=settings.model)
    return _verdict(payload)


def classify_frames(
    language: str,
    query: str,
    frames: Sequence[bytes],
    settings: ClassifierSettings,
) -> Verdict:
    """Check the extracted frames of a downloaded video.

    Args:
        language: Language code the video must be spoken in.
        query: Search query that found the video.
        frames: One to three JPEG frames extracted from the video.
        settings: Classifier settings with the endpoint and the vision model.

    Returns:
        The verdict of the model.

    Raises:
        LlmError: The vision model is not configured, the model failed or it
            returned an unusable answer.
    """
    model = settings.vision_model.strip()
    if not model:
        raise LlmError("не задана модель проверки кадров")
    images = tuple(frames)
    if not images:
        raise LlmError("нет кадров для проверки")
    messages = [
        {"role": "system", "content": _system_prompt(language, frames=True)},
        {"role": "user", "content": _frames_prompt(query)},
    ]
    payload = chat_json(settings, messages, model=model, images=images)
    return _verdict(payload)


def _system_prompt(language: str, *, frames: bool) -> str:
    """Build the system prompt of the description or the frame check."""
    name = language_label(language)
    subject = "the video frames" if frames else "the video description"
    rules = (
        "- children: true only when a child or a minor is clearly visible;\n"
        "- off_topic: true only when the frames clearly show content unrelated "
        "to adult everyday life;\n"
        if frames
        else "- children: true only when a child or a minor is clearly mentioned;\n"
        "- off_topic: true only when the text is clearly unrelated to adult "
        "everyday life;\n"
    )
    return f"""You classify TikTok videos for an adult dating content channel.
Return only a JSON object without markdown:
{_RESPONSE_SHAPE}
Language: {language} ({name}).

Rules:
- language_ok: true only when {subject} is in {language} ({name}); false only
  on an explicit sign of another language;
- adult: true when the topic is adult everyday life, such as relationships,
  dating, work, home, money, health, travel and hobbies; false only when it is
  clearly not meant for an adult audience;
{rules}- Do not reject on a guess: a flag may be negative only on an explicit
  sign in {subject}.
- reason: one short sentence naming the explicit sign, or an empty string.
Return JSON only, with no explanation."""


def _user_prompt(query: str, description: str) -> str:
    """Build the user prompt with the description text."""
    return f"Search query: {query}\nDescription:\n{description}"


def _frames_prompt(query: str) -> str:
    """Build the user prompt whose images are appended by the client."""
    return f"Search query: {query}\nThe video frames follow."


def _verdict(payload: object) -> Verdict:
    """Read the required boolean flags and the optional reason."""
    if not isinstance(payload, dict):
        raise LlmError("классификатор вернул не объект")
    flags = {field: _flag(payload, field) for field in _FLAGS}
    reason = payload.get("reason")
    return Verdict(
        language_ok=flags["language_ok"],
        adult=flags["adult"],
        children=flags["children"],
        off_topic=flags["off_topic"],
        reason=reason.strip() if isinstance(reason, str) else "",
    )


def _flag(payload: dict[str, object], field: str) -> bool:
    """Return one required boolean flag or fail the whole answer."""
    value = payload.get(field)
    if not isinstance(value, bool):
        raise LlmError(f"классификатор не вернул {field}")
    return value


__all__ = ["Verdict", "classify_description", "classify_frames"]
