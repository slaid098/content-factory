"""Text step: ask the model for a two-block card and parse its answer."""

from __future__ import annotations

import json
import random
import re
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import ProfileError, TextError
from content_factory.schemas.generator.checks import TextCheckVerdict
from content_factory.schemas.generator.jade import JadeVerdict
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE, TextWriter
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.generator.auth import bearer_header
from content_factory.services.generator.profiles import _Profile, text_prompt

# A gated card often needs one rewrite after the judge's feedback, so the
# default leaves room for that without failing the item.
_TEXT_ATTEMPTS = 4
_TEXT_PAUSE = 2.0
_REQUEST_TIMEOUT = 120.0
# Профильный промпт — доверенный текст с жёстким форматом ответа, его нельзя
# обрезать: хвост содержит правила <result><block>. Лимит только от абсурда.
_MAX_DATA_LENGTH = 20000
_RESULT_RE = re.compile(r"<result(?:\s[^>]*)?>\s*(.*?)\s*</result>", re.DOTALL | re.IGNORECASE)
_BLOCK_RE = re.compile(r"<block(?:\s[^>]*)?>\s*(.*?)\s*</block>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*```[^\n]*$", re.MULTILINE)
_MIN_TEXT_LEN = 5


@dataclass(frozen=True, slots=True)
class _TextBlock:
    """One visual block of a card: its wrapped lines."""

    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Overlay:
    """Text card of one video: the main block and the call to action."""

    blocks: tuple[_TextBlock, ...]


@dataclass(frozen=True, slots=True)
class TextOutcome:
    """Accepted card, its first verdict and the writer calls it took."""

    overlay: _Overlay
    verdict: JadeVerdict | TextCheckVerdict | None
    attempts: int
    prompt_text: str | None = None
    check_verdicts: tuple[TextCheckVerdict, ...] = ()


class TextClient:
    """OpenAI-compatible text client of the generator."""

    def __init__(
        self,
        settings: GeneratorSettings,
        *,
        client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        model: str | None = None,
        temperature: float = 0.9,
        reasoning_effort: str | None = None,
    ) -> None:
        """Store settings; the HTTP client is created on the first request.

        Args:
            settings: Endpoint, key and the default model of the generator.
            client: Injected HTTP client; production creates its own.
            timeout: Request timeout in seconds.
            model: Model of this client; defaults to ``settings.model``. The
                judge passes ``settings.judge_model`` here.
            temperature: Sampling temperature. The writer keeps the creative
                default; the judge passes ``0.0`` for a stable verdict.
            reasoning_effort: Optional reasoning effort sent to the model;
                ``None`` or a blank value omits the field from the payload.
        """
        self._settings = settings
        self._client = client
        self._timeout = timeout
        self._model = model if model is not None else settings.model
        self._temperature = temperature
        self._reasoning_effort = reasoning_effort

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        """Ask the model for one answer and return its raw text.

        Args:
            system_prompt: Instruction of the profile (``text_prompt.txt``) or
                of another task such as the profile description.
            user_prompt: User message of the request; the overlay step keeps
                the default.

        Returns:
            Raw answer with the markup the caller expects.

        Raises:
            TextError: The model is unreachable, rejected the request or
                returned an empty answer. The API key is never included.
        """
        headers = {"Content-Type": "application/json"}
        authorization = self._auth_header()
        if authorization is not None:
            headers["Authorization"] = authorization
        url = f"{self._settings.api_url.rstrip('/')}/chat/completions"
        payload = _payload(
            system_prompt,
            self._model,
            user_prompt,
            self._temperature,
            self._reasoning_effort,
        )
        try:
            if self._client is None:
                with httpx.Client(timeout=self._timeout) as http:
                    response = http.post(url, json=payload, headers=headers)
            else:
                response = self._client.post(
                    url, json=payload, headers=headers, timeout=self._timeout
                )
        except (httpx.TransportError, httpx.TimeoutException) as ex:
            raise TextError("текстовая модель недоступна или не ответила вовремя") from ex
        except httpx.InvalidURL as ex:
            raise TextError("неверный адрес текстовой модели") from ex
        if not response.is_success:
            raise TextError(f"текстовая модель вернула ошибку (код {response.status_code})")
        return _content(response)

    def _auth_header(self) -> str | None:
        """Build the Authorization header without exposing a malformed key."""
        if self._settings.api_key is None:
            return None
        return _bearer(self._settings.api_key.get_secret_value())


def _bearer(key: str) -> str:
    """Return the Bearer header value, rejecting non-printable key characters."""
    return bearer_header(key, TextError, "текстовой модели")


_Gate = Callable[[_Overlay], JadeVerdict]


def generate_overlay(
    profile: _Profile,
    writer: TextWriter,
    *,
    gate: _Gate | None = None,
    attempts: int = _TEXT_ATTEMPTS,
    pause: float = _TEXT_PAUSE,
    rng: random.Random | None = None,
    sleep: Callable[[float], None] | None = None,
    prompt: str | None = None,
) -> _Overlay:
    """Generate one card and return it, keeping the old call contract.

    Args:
        profile: _Profile whose text card drives the model.
        writer: Text model port.
        gate: Jade gate that scores a parsed card; a rejected card is
            rewritten with the verdict as feedback. ``None`` skips the gate
            for photo posts and tests.
        attempts: Total attempts before the item fails.
        pause: Seconds between attempts.
        rng: Random source for prompt spin options.
        sleep: Pause function; tests replace it to stay fast.
        prompt: Body of the selected text card; ``None`` uses the primary
            text card of the profile.

    Returns:
        Parsed overlay of one video that passed the gate when it is set.

    Raises:
        TextError: Every attempt failed. Sources on disk are kept, so the
            item can be post-processed again without renting a server.
    """
    return generate_outcome(
        profile,
        writer,
        gate=gate,
        attempts=attempts,
        pause=pause,
        rng=rng,
        sleep=sleep,
        prompt=prompt,
    ).overlay


def generate_outcome(
    profile: _Profile,
    writer: TextWriter,
    *,
    gate: _Gate | None = None,
    checks: Sequence[ProfileCheck] | None = None,
    judge_for: Callable[[str, str | None], TextWriter] | None = None,
    default_effort: str | None = None,
    default_model: str | None = None,
    rules: str | None = None,
    attempts: int = _TEXT_ATTEMPTS,
    pause: float = _TEXT_PAUSE,
    rng: random.Random | None = None,
    sleep: Callable[[float], None] | None = None,
    prompt: str | None = None,
) -> TextOutcome:
    """Generate one card together with its verdict and writer call count.

    Args:
        profile: _Profile whose text card drives the model.
        writer: Text model port.
        gate: Legacy Jade gate; ignored when *checks* is passed explicitly.
        checks: Declarative text checks from the database; an empty sequence
            accepts the card without a judge. ``None`` keeps the legacy gate.
        judge_for: Factory returning a judge model for a model and effort.
        default_effort: Effort used when a check does not override it.
        default_model: Judge model used when a check does not override it.
        rules: Rules sent to the checks; defaults to the prompt text.
        attempts: Total attempts before the item fails.
        pause: Seconds between attempts.
        rng: Random source for prompt spin options.
        sleep: Pause function; tests replace it to stay fast.
        prompt: Body of the selected text card; ``None`` uses the primary
            text card of the profile.

    Returns:
        Accepted overlay, its verdict when a gate or checks ran, and the number
        of writer calls spent on it.

    Raises:
        TextError: Every attempt failed. Sources on disk are kept, so the
            item can be post-processed again without renting a server.
    """
    randomizer = rng or random.Random()  # noqa: S311 — prompt variety, not secrets
    waiter = sleep or time.sleep
    source = (prompt if prompt is not None else text_prompt(profile)).strip()
    rules_text = source if rules is None else rules
    model_prompt = _spin(source, randomizer)
    check_mode = checks is not None
    check_list = tuple(checks or ())
    if check_mode and check_list and judge_for is None:
        raise ProfileError("для текстовых проверок не задана фабрика судьи")
    return _generate_loop(
        profile,
        writer,
        model_prompt=model_prompt,
        check_mode=check_mode,
        check_list=check_list,
        gate=gate,
        judge_for=judge_for,
        rules_text=rules_text,
        default_effort=default_effort,
        default_model=default_model,
        source=source,
        attempts=attempts,
        waiter=waiter,
        pause=pause,
    )


def _generate_loop(
    profile: _Profile,
    writer: TextWriter,
    *,
    model_prompt: str,
    check_mode: bool,
    check_list: tuple[ProfileCheck, ...],
    gate: _Gate | None,
    judge_for: Callable[[str, str | None], TextWriter] | None,
    rules_text: str,
    default_effort: str | None,
    default_model: str | None,
    source: str,
    attempts: int,
    waiter: Callable[[float], None],
    pause: float,
) -> TextOutcome:
    """Run writer attempts until a card is accepted or the budget ends."""
    feedback = ""
    last = "пустой ответ"
    verdict: JadeVerdict | TextCheckVerdict | None
    overlay: _Overlay | None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            raw = writer.write(model_prompt, feedback) if feedback else writer.write(model_prompt)
        except TextError as ex:
            last = str(ex)
        else:
            if check_mode:
                overlay, verdict, feedback, last, verdicts = _candidate_checks(
                    profile,
                    raw,
                    check_list,
                    judge_for=judge_for,
                    rules=rules_text,
                    default_effort=default_effort,
                    default_model=default_model,
                )
            else:
                overlay, verdict, feedback, last = _candidate(profile, raw, gate)
                verdicts = ()
            if overlay is not None:
                return TextOutcome(
                    overlay=overlay,
                    verdict=verdict,
                    attempts=attempt,
                    prompt_text=source,
                    check_verdicts=verdicts,
                )
        logger.bind(profile=profile.name, attempt=attempt, error=last).warning(
            "Текст не получен — повтор"
        )
        if attempt < attempts:
            waiter(pause)
    raise TextError(f"текст для {profile.name} не получен за {attempts} попытки: {last}")


def _candidate(
    profile: _Profile,
    raw: str,
    gate: _Gate | None,
) -> tuple[_Overlay | None, JadeVerdict | None, str, str]:
    """Return an accepted card, its verdict, the next feedback and the reason."""
    overlays = parse_overlays(raw)
    if not overlays:
        return None, None, "", "ответ модели не разобрался"
    overlay = overlays[0]
    if gate is None:
        return overlay, None, "", ""
    try:
        verdict = gate(overlay)
    except TextError as ex:
        reason = f"судья недоступен: {ex}"
        return None, None, reason, reason
    if verdict.passed:
        return overlay, verdict, "", ""
    logger.bind(profile=profile.name, score=verdict.score, failed=verdict.failed).warning(
        "Jade: текст отклонён"
    )
    return None, verdict, verdict.feedback(), verdict.summary()


def _candidate_checks(
    profile: _Profile,
    raw: str,
    checks: tuple[ProfileCheck, ...],
    *,
    judge_for: Callable[[str, str | None], TextWriter] | None,
    rules: str,
    default_effort: str | None,
    default_model: str | None,
) -> tuple[
    _Overlay | None,
    TextCheckVerdict | None,
    str,
    str,
    tuple[TextCheckVerdict, ...],
]:
    """Judge one parsed candidate by every database check in order."""
    overlays = parse_overlays(raw)
    if not overlays:
        return None, None, "", "ответ модели не разобрался", ()
    overlay = overlays[0]
    if not checks:
        return overlay, None, "", "", ()
    if judge_for is None:
        raise ProfileError("для текстовых проверок не задана фабрика судьи")
    from content_factory.services.generator.profile_checks import run_text_checks

    try:
        result = run_text_checks(
            checks,
            text=_render_overlay(overlay),
            rules=rules,
            judge_for=judge_for,
            default_effort=default_effort,
            default_model=default_model,
        )
    except TextError as ex:
        reason = f"судья недоступен: {ex}"
        return None, None, reason, reason, ()
    first = result.verdicts[0] if result.verdicts else None
    if result.passed:
        return overlay, first, "", "", result.verdicts
    failed = [verdict for verdict in result.verdicts if not verdict.passed]
    logger.bind(
        profile=profile.name,
        failed=[verdict.check_id for verdict in failed],
    ).warning("Текст отклонён проверками")
    reason = "; ".join(verdict.summary() for verdict in failed)
    return None, first, result.feedback(), reason, result.verdicts


def _render_overlay(overlay: _Overlay) -> str:
    """Render card blocks the way judges receive them."""
    return "\n".join(f"<block>\n{chr(10).join(block.lines)}\n</block>" for block in overlay.blocks)


def parse_overlays(raw: str) -> tuple[_Overlay, ...]:
    """Parse the ``<result><block>...</block></result>`` answer.

    An answer whose card text holds a Latin, CJK or replacement character is
    rejected as a whole, so the caller asks the model again instead of drawing
    a mixed-language card.

    Args:
        raw: Raw model answer.

    Returns:
        One overlay per ``<result>``; a plain answer without tags becomes a
        single-block overlay. Empty and too short blocks are skipped.
    """
    text = _clean_answer(raw)
    if not text or _foreign_text(text):
        return ()
    results = _RESULT_RE.findall(text)
    if not results:
        single = _parse_single(text)
        return (single,) if single is not None else ()
    overlays = [overlay for part in results if (overlay := _parse_single(part)) is not None]
    return tuple(overlays)


def save_overlay(path: Path, overlay: _Overlay) -> None:
    """Write the card JSON next to the downloaded source.

    Args:
        path: Target ``text/<name>.json``.
        overlay: Parsed card.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(overlay_json(overlay), encoding="utf-8")


def overlay_json(overlay: _Overlay) -> str:
    """Serialize a card exactly as ``text/<stem>.json`` stores it.

    Args:
        overlay: Parsed card.

    Returns:
        JSON document with a trailing newline.
    """
    return json.dumps(asdict(overlay), ensure_ascii=False, indent=2) + "\n"


def load_overlay(path: Path) -> _Overlay | None:
    """Read a saved card, returning ``None`` when the file is unusable.

    A missing file is the normal first post-processing state. A broken file is
    logged as a warning and treated as absent, so the caller regenerates the
    card instead of failing the whole item.

    Args:
        path: Saved ``text/<name>.json``.

    Returns:
        Parsed card, or ``None`` when it is missing or malformed.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as ex:
        _warn_card(path, f"не удалось прочитать файл: {ex}", ex)
        return None
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as ex:
        _warn_card(path, f"битый JSON: {ex}", ex)
        return None
    blocks = payload.get("blocks") if isinstance(payload, dict) else None
    if not isinstance(blocks, list):
        _warn_card(path, "ожидался объект с массивом blocks")
        return None
    parsed: list[_TextBlock] = []
    for block in blocks:
        lines = block.get("lines") if isinstance(block, dict) else None
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            _warn_card(path, "блок карточки должен содержать массив строк lines")
            return None
        parsed.append(_TextBlock(lines=tuple(lines)))
    if not parsed:
        _warn_card(path, "карточка не содержит блоков")
        return None
    return _Overlay(blocks=tuple(parsed))


def _warn_card(path: Path, reason: str, error: Exception | None = None) -> None:
    """Log an unusable saved card with its path and reason."""
    context = logger.bind(path=str(path), reason=reason)
    if error is None:
        context.warning("Сохранённая карточка текста не прочитана")
    else:
        context.bind(error=str(error), error_type=type(error).__name__).warning(
            "Сохранённая карточка текста не прочитана"
        )


def _parse_single(text: str) -> _Overlay | None:
    """Build an overlay from block tags or from plain text."""
    if _BLOCK_RE.search(text):
        blocks = tuple(
            _TextBlock(lines=lines)
            for part in _BLOCK_RE.findall(text)
            if (lines := _lines(part)) and sum(len(line) for line in lines) >= _MIN_TEXT_LEN
        )
        return _Overlay(blocks=blocks) if blocks else None
    lines = _lines(text)
    if lines and sum(len(line) for line in lines) >= _MIN_TEXT_LEN:
        return _Overlay(blocks=(_TextBlock(lines=lines),))
    return None


def _clean_answer(raw: str) -> str:
    """Strip Markdown code fences around the card answer."""
    return _FENCE_RE.sub("", raw).strip()


def _foreign_text(text: str) -> bool:
    """Return whether any extracted card text has a forbidden letter."""
    parts = list(_BLOCK_RE.findall(text))
    parts.extend(_BLOCK_RE.sub(" ", part) for part in _RESULT_RE.findall(text))
    if not parts:
        parts = [text]
    return any(_foreign_lines(_lines(part)) for part in parts)


def _foreign_lines(lines: tuple[str, ...]) -> bool:
    """Return whether a line holds a Latin, CJK or replacement character."""
    return any(_foreign_char(char) for line in lines for char in line)


def _foreign_char(char: str) -> bool:
    """Return whether one character is outside the Cyrillic alphabet.

    Digits, spaces, punctuation, symbols and emoji are allowed; any letter of
    another script and U+FFFD are not.
    """
    if char == "\ufffd":
        return True
    return unicodedata.category(char).startswith("L") and not "\u0400" <= char <= "\u04ff"


def _lines(text: str) -> tuple[str, ...]:
    """Non-empty stripped lines of one block."""
    return tuple(line.strip() for line in text.strip().splitlines() if line.strip())


def _spin(text: str, rng: random.Random) -> str:
    """Expand ``{a|b|c}`` prompt options."""
    return re.sub(
        r"\{([^{}]*\|[^{}]*)\}",
        lambda match: rng.choice(match.group(1).split("|")),
        text,
    )


def _payload(
    system_prompt: str,
    model: str,
    user_prompt: str = DEFAULT_USER_MESSAGE,
    temperature: float = 0.9,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Build the OpenAI-compatible chat-completions payload."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt[:_MAX_DATA_LENGTH]},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "stream": False,
    }
    if reasoning_effort is not None and reasoning_effort.strip():
        payload["reasoning_effort"] = reasoning_effort.strip()
    return payload


def _content(response: httpx.Response) -> str:
    """Extract the non-empty answer text from the chat body."""
    try:
        payload: Any = response.json()
    except ValueError as ex:
        raise TextError("текстовая модель вернула не JSON") from ex
    content = _message_content(payload)
    if not content.strip():
        raise TextError("текстовая модель вернула пустой ответ")
    return content


def _message_content(payload: Any) -> str:
    """Return ``choices[0].message.content`` of the chat body."""
    if not isinstance(payload, Mapping):
        raise TextError("текстовая модель вернула не объект")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise TextError("текстовая модель не вернула choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, Mapping) else None
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise TextError("текстовая модель не вернула текст")
    return content
