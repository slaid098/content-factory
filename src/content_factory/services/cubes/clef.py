"""Universal Clef cube: checks arbitrary media with configured questions."""

from __future__ import annotations

import base64
import inspect
import io
import json
import math
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
from PIL import Image

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.cubes.clef import ClefCubeConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes.validation import validate_unique_items

_ATTEMPTS = 2
_PAUSE = 1.0
_REQUEST_TIMEOUT = 30.0
_RETRY_STATUSES = frozenset({408, 425, 429})
_FIRST_FRAME_RATIO = 0.02
_LAST_FRAME_RATIO = 0.98
_LAST_FRAME_GAP = 0.05
_SHORT_DURATION = 0.5
_PRINTABLE_KEY_RANGE = range(33, 127)
_STATE = "Кадр из медиа."


class _ClefRetryable(Exception):
    """Temporary Clef failure: the next tick may succeed."""


class _ClefRequestError(Exception):
    """Permanent Clef request failure: auth, other 4xx or bad URL."""


class _ClefInvalidAnswer(Exception):
    """Clef returned an empty or malformed answer."""


class _MediaToolError(Exception):
    """ffprobe/ffmpeg is unavailable or timed out."""


class _MediaSourceError(Exception):
    """The media source is broken or unreadable."""


class _ImageError(Exception):
    """The image cannot be decoded as PNG/JPEG."""


class _ClefTransport(Protocol):
    """Port that returns Clef scores for one PNG and a question mapping."""

    def scores(
        self,
        png: bytes,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        """Return the raw ``noul`` scores keyed by question name."""
        ...


class _MediaExtractor(Protocol):
    """Port that probes video duration and extracts PNG frames."""

    def probe(self, path: Path, *, timeout: float) -> float:
        """Return the video duration in seconds."""
        ...

    def frame_png(self, path: Path, seconds: float, *, timeout: float) -> bytes:
        """Extract one frame at *seconds* as PNG bytes."""
        ...


class _ClefHttpAdapter:
    """HTTP adapter of the Clef ``/systemone`` endpoint."""

    def __init__(
        self,
        *,
        url: str,
        key: str,
        model: str,
        client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        sleep: Callable[[float], None] | None = None,
        attempts: int = _ATTEMPTS,
        state: str = _STATE,
    ) -> None:
        """Store endpoint, credentials and retry policy without logging them."""
        self._url = url
        self._key = key
        self._model = model
        self._client = client
        self._timeout = timeout
        self._sleep = sleep
        self._attempts = max(1, attempts)
        self._state = state

    def scores(
        self,
        png: bytes,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, float]:
        """Ask Clef about one frame with the configured questions."""
        payload = {
            "model": self._model,
            "state": self._state,
            "images": [base64.b64encode(png).decode("ascii")],
            "questions": {key: dict(question) for key, question in questions.items()},
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._key}",
        }
        last = "нет ответа"
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._post(payload, headers)
            except httpx.InvalidURL as ex:
                raise _ClefRequestError("неверный адрес Clef") from ex
            except httpx.RequestError:
                last = "Clef недоступен или не ответил вовремя"
            else:
                if response.is_success:
                    return _parse_response(response, tuple(questions))
                code = response.status_code
                if code < 500 and code not in _RETRY_STATUSES:
                    raise _ClefRequestError(f"Clef вернул ошибку (код {code})")
                last = f"Clef вернул ошибку (код {code})"
            if attempt < self._attempts:
                (self._sleep or time.sleep)(_PAUSE)
        raise _ClefRetryable(f"Clef не ответил за {self._attempts} попытки: {last}")

    def _post(
        self,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> httpx.Response:
        """Send one request, reusing an injected HTTP client when present."""
        if self._client is None:
            with httpx.Client(timeout=self._timeout) as http:
                return http.post(self._url, json=payload, headers=headers)
        return self._client.post(
            self._url,
            json=payload,
            headers=headers,
            timeout=self._timeout,
        )


class _FfmpegExtractor:
    """Default media adapter backed by ffprobe and ffmpeg subprocesses."""

    def probe(self, path: Path, *, timeout: float) -> float:
        """Read the video duration via ffprobe."""
        command = [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "mp4",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as ex:
            raise _MediaToolError("ffprobe недоступен или не ответил вовремя") from ex
        if completed.returncode != 0:
            raise _MediaSourceError("не удалось прочитать видео")
        try:
            payload: Any = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError) as ex:
            raise _MediaSourceError("ffprobe вернул нечитаемый ответ") from ex
        duration = _duration_from_probe(payload)
        if duration is None:
            raise _MediaSourceError("не удалось определить длительность видео")
        return duration

    def frame_png(self, path: Path, seconds: float, *, timeout: float) -> bytes:
        """Extract one PNG frame via ffmpeg."""
        moment = max(0.0, seconds)
        command = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{moment:.3f}",
            "-protocol_whitelist",
            "file",
            "-f",
            "mp4",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as ex:
            raise _MediaToolError("ffmpeg недоступен или не ответил вовремя") from ex
        if completed.returncode != 0:
            raise _MediaSourceError("ffmpeg не смог извлечь кадр")
        if not completed.stdout:
            raise _MediaSourceError("ffmpeg не вернул кадр")
        return completed.stdout


def _duration_from_probe(payload: Any) -> float | None:
    """Read a positive finite duration from ffprobe JSON."""
    if not isinstance(payload, Mapping):
        return None
    candidates: list[Any] = []
    container = payload.get("format")
    if isinstance(container, Mapping):
        candidates.append(container.get("duration"))
    streams = payload.get("streams")
    if isinstance(streams, list):
        for stream in streams:
            if isinstance(stream, Mapping) and stream.get("codec_type") == "video":
                candidates.append(stream.get("duration"))
                break
    for raw in candidates:
        if isinstance(raw, bool):
            continue
        try:
            duration = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return duration
    return None


def _parse_response(response: httpx.Response, keys: tuple[str, ...]) -> dict[str, float]:
    """Parse and validate every ``answers[key].noul`` of one response."""
    try:
        payload: Any = response.json()
    except ValueError as ex:
        raise _ClefInvalidAnswer("Clef вернул не JSON") from ex
    if not isinstance(payload, Mapping):
        raise _ClefInvalidAnswer("Clef вернул не объект")
    answers = payload.get("answers")
    if not isinstance(answers, Mapping):
        raise _ClefInvalidAnswer("Clef не вернул answers")
    scores: dict[str, float] = {}
    for key in keys:
        answer = answers.get(key)
        if not isinstance(answer, Mapping):
            raise _ClefInvalidAnswer(f"Clef не вернул объект ответа для вопроса {key}")
        value = answer.get("noul")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise _ClefInvalidAnswer(f"Clef не вернул число для вопроса {key}")
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise _ClefInvalidAnswer(f"Clef вернул оценку вне 0..1 для вопроса {key}")
        scores[key] = number
    return scores


def _validated_scores(raw: object, keys: Sequence[str]) -> dict[str, float]:
    """Validate a mapping of question scores."""
    if not isinstance(raw, Mapping):
        raise _ClefInvalidAnswer("Clef вернул не объект оценок")
    scores: dict[str, float] = {}
    for key in keys:
        answer: Any = raw.get(key)
        value = answer.get("noul") if isinstance(answer, Mapping) else answer
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise _ClefInvalidAnswer(f"Clef не вернул число для вопроса {key}")
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise _ClefInvalidAnswer(f"Clef вернул оценку вне 0..1 для вопроса {key}")
        scores[key] = number
    return scores


def _frame_points(duration: float, count: int) -> tuple[float, ...]:
    """Return frame timestamps from 2% to 98% plus the tail frame."""
    if not math.isfinite(duration) or duration <= 0:
        raise _MediaSourceError("длительность видео должна быть положительной")
    last = max(0.0, duration - _LAST_FRAME_GAP)
    if duration < _SHORT_DURATION or count <= 1:
        return (last,)
    step = (_LAST_FRAME_RATIO - _FIRST_FRAME_RATIO) / (count - 1)
    points = [duration * (_FIRST_FRAME_RATIO + step * index) for index in range(count)]
    points[-1] = last
    return tuple(points)


def _image_to_png(path: Path) -> bytes:
    """Decode PNG/JPEG and re-encode it as PNG for Clef."""
    try:
        with Image.open(path) as image:
            if image.format not in {"PNG", "JPEG"}:
                raise _ImageError("поддерживаются только PNG и JPEG")
            image.load()
            bands = image.getbands()
            converted = image.convert("RGBA" if "A" in bands else "RGB")
            buffer = io.BytesIO()
            converted.save(buffer, format="PNG")
            return buffer.getvalue()
    except PermissionError:
        raise
    except _ImageError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError) as ex:
        raise _ImageError("не удалось прочитать изображение") from ex


def _parse_config(config: Mapping[str, Any]) -> ClefCubeConfig:
    """Validate cube config before any request or media operation."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика clef должен быть словарём")
    raw_questions = config.get("questions")
    if not isinstance(raw_questions, Mapping) or not raw_questions:
        raise CubePermanentError("config.questions кубика clef должен быть непустым словарём")
    questions: dict[str, dict[str, Any]] = {}
    for key, raw in raw_questions.items():
        if not isinstance(key, str) or not key.strip():
            raise CubePermanentError("ключ вопроса Clef должен быть непустой строкой")
        if not isinstance(raw, Mapping) or not raw:
            raise CubePermanentError(f"вопрос {key!r} должен быть непустым объектом")
        questions[key] = dict(raw)
    raw_thresholds = config.get("thresholds")
    if not isinstance(raw_thresholds, Mapping) or not raw_thresholds:
        raise CubePermanentError("config.thresholds кубика clef должен быть непустым словарём")
    if set(raw_thresholds) != set(questions):
        raise CubePermanentError("config.thresholds и config.questions должны иметь одни ключи")
    thresholds: dict[str, float] = {}
    for key, value in raw_thresholds.items():
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise CubePermanentError(f"порог вопроса {key!r} должен быть числом")
        limit = float(value)
        if not math.isfinite(limit) or not 0 < limit <= 1:
            raise CubePermanentError(f"порог вопроса {key!r} должен быть в (0, 1]")
        thresholds[key] = limit
    frames = config.get("frames", 12)
    if isinstance(frames, bool) or not isinstance(frames, int) or frames <= 0:
        raise CubePermanentError("config.frames кубика clef должен быть целым > 0")
    return ClefCubeConfig(questions=questions, thresholds=thresholds, frames=frames)


def _load_settings(settings: GeneratorSettings | None) -> GeneratorSettings:
    """Use explicit settings or read the environment safely."""
    if settings is not None:
        return settings
    try:
        return load_generator_settings()
    except ConfigError as ex:
        raise CubePermanentError(str(ex)) from ex


def _secret_text(raw: object) -> str | None:
    """Return the secret text of a SecretStr or plain string."""
    if raw is None:
        return None
    getter = getattr(raw, "get_secret_value", None)
    value = getter() if callable(getter) else raw
    if not isinstance(value, str) or not value:
        return None
    return value


def _require_key(settings: GeneratorSettings) -> str:
    """Return the validated OpenAI API key or raise a permanent config error."""
    value = _secret_text(settings.api_key)
    if value is None:
        raise CubePermanentError("не задан OPENAI_API_KEY")
    if any(ord(char) not in _PRINTABLE_KEY_RANGE for char in value):
        raise CubePermanentError("ключ OpenAI содержит недопустимые символы")
    return value


def _base_url(settings: GeneratorSettings) -> str:
    """Return the validated OpenAI-compatible base URL without a trailing slash."""
    url = getattr(settings, "api_url", None)
    if not isinstance(url, str) or not url.strip():
        raise CubePermanentError("не задан OPENAI_BASE_URL")
    return url.rstrip("/")


def _call_scores(
    transport: _ClefTransport,
    png: bytes,
    questions: Mapping[str, Mapping[str, Any]],
) -> object:
    """Call a transport that accepts either ``(png)`` or ``(png, questions)``."""
    method = cast(Any, transport.scores)
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        result: object = method(png, questions)
        return result
    positional = 0
    accepts_any = False
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            accepts_any = True
        elif parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return method(png, questions) if accepts_any or positional >= 2 else method(png)


def _accepts_keyword(method: object, name: str) -> bool:
    """Return whether a callable accepts a keyword argument *name*."""
    try:
        signature = inspect.signature(method)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return name in signature.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


def _call_probe(extractor: _MediaExtractor, path: Path, timeout: float) -> object:
    """Call an extractor probe with or without the timeout keyword."""
    method = cast(Any, extractor.probe)
    if _accepts_keyword(method, "timeout"):
        return method(path, timeout=timeout)
    return method(path)


def _call_frame_png(
    extractor: _MediaExtractor,
    path: Path,
    seconds: float,
    timeout: float,
) -> object:
    """Call an extractor frame method with or without the timeout keyword."""
    method = cast(Any, extractor.frame_png)
    if _accepts_keyword(method, "timeout"):
        return method(path, seconds, timeout=timeout)
    return method(path, seconds)


_PASSPORT = CubePassport(
    name="clef",
    work_type=WorkType.LLM,
    description="Проверка изображений и видео произвольными вопросами Clef и порогами конфига.",
)


class ClefCube:
    """Universal Clef check cube with injectable transport and media adapter."""

    def __init__(
        self,
        settings: GeneratorSettings | None = None,
        *,
        transport: _ClefTransport | None = None,
        client: Any = None,
        extractor: _MediaExtractor | None = None,
        media: _MediaExtractor | None = None,
        sleep: Callable[[float], None] | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        attempts: int = _ATTEMPTS,
    ) -> None:
        """Store settings and optional injected adapters.

        ``client`` may be either a fake score transport (with ``scores``) or
        an ``httpx.Client`` used by the default HTTP adapter.
        """
        self._settings = settings
        self._transport = transport
        self._http_client: httpx.Client | None = None
        if client is not None:
            if transport is None and hasattr(client, "scores"):
                self._transport = client
            else:
                self._http_client = client
        self._extractor = extractor if extractor is not None else media
        self._sleep = sleep
        self._timeout = timeout
        self._attempts = attempts

    @property
    def passport(self) -> CubePassport:
        """Passport of the universal Clef cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config, then check every media item against thresholds."""
        validate_unique_items(items)
        parsed = _parse_config(config)
        transport = self._resolve_transport()
        extractor = self._extractor if self._extractor is not None else _FfmpegExtractor()
        outcomes = [self._check_item(item, parsed, transport, extractor) for item in items]
        return CubeResult(outcomes=tuple(outcomes))

    def _resolve_transport(self) -> _ClefTransport:
        """Build the default HTTP adapter lazily so fake transports need no env."""
        if self._transport is not None:
            return self._transport
        settings = _load_settings(self._settings)
        key = _require_key(settings)
        url = _base_url(settings)
        model = getattr(settings, "clef_model", "clef")
        if not isinstance(model, str) or not model.strip():
            raise CubePermanentError("не задана модель Clef")
        return _ClefHttpAdapter(
            url=f"{url}/systemone",
            key=key,
            model=model.strip(),
            client=self._http_client,
            timeout=self._timeout,
            sleep=self._sleep,
            attempts=self._attempts,
        )

    def _check_item(
        self,
        item: CubeItem,
        config: ClefCubeConfig,
        transport: _ClefTransport,
        extractor: _MediaExtractor,
    ) -> CubeOutcome:
        """Check one media item and map every failure to its cube status."""
        raw_media = item.inputs.get("media")
        if isinstance(raw_media, Path):
            path = raw_media
        elif isinstance(raw_media, str) and raw_media.strip():
            path = Path(raw_media)
        else:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="не задан путь к медиа")
        kind = item.inputs.get("kind")
        if not isinstance(kind, str) or kind not in {"image", "video"}:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="kind должен быть image или video",
            )
        if not path.is_file():
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="файл не найден")
        if kind == "image":
            return self._check_image(item, path, config, transport)
        return self._check_video(item, path, config, transport, extractor)

    def _check_image(
        self,
        item: CubeItem,
        path: Path,
        config: ClefCubeConfig,
        transport: _ClefTransport,
    ) -> CubeOutcome:
        """Convert one image to PNG and check it as a single frame."""
        try:
            png = _image_to_png(path)
        except PermissionError:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="нет доступа к файлу")
        except _ImageError as ex:
            return _outcome(item, CubeOutcomeStatus.REJECTED, reason=str(ex))
        if not png:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason="не удалось получить кадр изображения",
            )
        max_scores: dict[str, float] = {}
        rejected = self._score_frame(
            item,
            config,
            transport,
            png,
            max_scores,
            index=0,
            total=1,
            seconds=None,
            video=False,
        )
        if rejected is not None:
            return rejected
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"scores": dict(max_scores), "verdict": True},
        )

    def _check_video(
        self,
        item: CubeItem,
        path: Path,
        config: ClefCubeConfig,
        transport: _ClefTransport,
        extractor: _MediaExtractor,
    ) -> CubeOutcome:
        """Probe a video, extract configured frames and check each one."""
        try:
            raw_duration = _call_probe(extractor, path, self._timeout)
        except (_MediaToolError, TimeoutError, FileNotFoundError) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=str(ex) or "ffprobe недоступен",
            )
        except PermissionError:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="нет доступа к файлу")
        except (_MediaSourceError, OSError, ValueError) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason=str(ex) or "не удалось прочитать видео",
            )
        duration: object = raw_duration
        if not isinstance(duration, int | float) or isinstance(duration, bool):
            duration = getattr(raw_duration, "duration", None)
        if not isinstance(duration, int | float) or isinstance(duration, bool):
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason="не удалось определить длительность видео",
            )
        try:
            points = _frame_points(float(duration), config.frames)
        except _MediaSourceError as ex:
            return _outcome(item, CubeOutcomeStatus.REJECTED, reason=str(ex))
        if not points:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason="нет кадров для проверки",
            )
        total = len(points)
        max_scores: dict[str, float] = {}
        for index, seconds in enumerate(points, start=1):
            try:
                png = _call_frame_png(extractor, path, seconds, self._timeout)
            except (_MediaToolError, TimeoutError, FileNotFoundError) as ex:
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason=str(ex) or "ffmpeg недоступен",
                )
            except PermissionError:
                return _outcome(
                    item,
                    CubeOutcomeStatus.FAILED,
                    reason="нет доступа к файлу",
                )
            except (_MediaSourceError, OSError, ValueError) as ex:
                return _outcome(
                    item,
                    CubeOutcomeStatus.REJECTED,
                    reason=str(ex) or f"кадр {index}/{total} не извлечён",
                )
            if not isinstance(png, bytes) or not png:
                return _outcome(
                    item,
                    CubeOutcomeStatus.REJECTED,
                    reason=f"кадр {index}/{total} пуст",
                )
            rejected = self._score_frame(
                item,
                config,
                transport,
                png,
                max_scores,
                index=index,
                total=total,
                seconds=seconds,
                video=True,
            )
            if rejected is not None:
                return rejected
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"scores": dict(max_scores), "verdict": True},
        )

    def _score_frame(
        self,
        item: CubeItem,
        config: ClefCubeConfig,
        transport: _ClefTransport,
        png: bytes,
        max_scores: dict[str, float],
        *,
        index: int,
        total: int,
        seconds: float | None,
        video: bool,
    ) -> CubeOutcome | None:
        """Ask Clef about one frame and apply thresholds; return failure or None."""
        try:
            raw = _call_scores(transport, png, config.questions)
            scores = _validated_scores(raw, tuple(config.questions))
        except _ClefRequestError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except (
            _ClefRetryable,
            _ClefInvalidAnswer,
            httpx.InvalidURL,
            httpx.RequestError,
            TimeoutError,
            ConnectionError,
        ) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=str(ex) or "Clef недоступен",
            )
        for key, value in scores.items():
            if value > max_scores.get(key, -1.0):
                max_scores[key] = value
        for key, limit in config.thresholds.items():
            value = scores[key]
            if value >= limit:
                prefix = (
                    f"кадр {index}/{total} ({seconds:.2f} с): "
                    if video and seconds is not None
                    else ""
                )
                reason = f"{prefix}вопрос {key}: {value:.2f} >= порог {limit:g}"
                return _outcome(
                    item,
                    CubeOutcomeStatus.REJECTED,
                    outputs={"scores": dict(max_scores), "verdict": False},
                    reason=reason,
                )
        return None


def _outcome(
    item: CubeItem,
    status: CubeOutcomeStatus,
    *,
    outputs: Mapping[str, Any] | None = None,
    reason: str | None = None,
) -> CubeOutcome:
    """Build one cube outcome with optional outputs and reason."""
    return CubeOutcome(
        key=item.key,
        status=status,
        outputs=outputs or {},
        reason=reason,
    )


__all__ = ["ClefCube"]
