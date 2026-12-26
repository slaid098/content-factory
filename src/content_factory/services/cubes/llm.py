"""Universal LLM cube: text generation and configurable judge verdicts."""

from __future__ import annotations

import base64
import io
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx
from PIL import Image

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.cubes.llm import (
    LlmCubeConfig,
    _BatchSpec,
    _SchemaFieldSpec,
    _SchemaSpec,
    _VerdictRules,
    _VerdictScoreSpec,
)
from content_factory.services.cubes.cube_support import (
    _base_url,
    _load_settings,
    _outcome,
    _require_key,
)
from content_factory.services.cubes.validation import _is_json_value, validate_unique_items

_REQUEST_TIMEOUT = 120.0
_RETRY_STATUSES = frozenset({408, 425, 429})
_SCHEMA_TYPES = frozenset({"string", "number", "integer", "boolean", "array", "object"})
_PLACEHOLDER_RE = re.compile(r"\{([\w.-]+)\}")
_BATCH_SIZE_MAX = 100
_ITEMS_PLACEHOLDER = "items"
_BATCH_ATTEMPTS = 2


class _LlmRetryable(Exception):
    """Temporary LLM failure or invalid model answer."""


class _LlmRequestError(Exception):
    """Permanent LLM request failure such as 4xx auth or bad URL."""


class _InputError(Exception):
    """Item-level input or template failure."""


class _LlmTransport(Protocol):
    """Port that sends one chat-completions payload and returns raw content."""

    def complete(self, payload: Mapping[str, Any]) -> str:
        """Send *payload* and return the non-empty message content."""
        ...


class _LlmHttpAdapter:
    """HTTP adapter of the OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(
        self,
        *,
        url: str,
        key: str | None,
        client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> None:
        """Store endpoint, optional key and timeout without logging secrets."""
        self._url = url
        self._key = key
        self._client = client
        self._timeout = timeout

    def complete(self, payload: Mapping[str, Any]) -> str:
        """Send one non-streaming request and return the answer text."""
        headers = {"Content-Type": "application/json"}
        if self._key is not None:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            if self._client is None:
                with httpx.Client(timeout=self._timeout) as http:
                    response = http.post(self._url, json=payload, headers=headers)
            else:
                response = self._client.post(
                    self._url,
                    json=payload,
                    headers=headers,
                    timeout=self._timeout,
                )
        except httpx.InvalidURL as ex:
            raise _LlmRequestError("неверный адрес текстовой модели") from ex
        except httpx.RequestError as ex:
            raise _LlmRetryable("текстовая модель недоступна или не ответила вовремя") from ex
        if not response.is_success:
            code = response.status_code
            if code < 500 and code not in _RETRY_STATUSES:
                raise _LlmRequestError(f"текстовая модель вернула ошибку (код {code})")
            raise _LlmRetryable(f"текстовая модель вернула ошибку (код {code})")
        try:
            body: Any = response.json()
        except ValueError as ex:
            raise _LlmRetryable("текстовая модель вернула не JSON") from ex
        content = _message_content(body)
        if not content.strip():
            raise _LlmRetryable("текстовая модель вернула пустой ответ")
        return content


def _message_content(payload: Any) -> str:
    """Extract ``choices[0].message.content`` or raise a retryable error."""
    if not isinstance(payload, Mapping):
        raise _LlmRetryable("текстовая модель вернула не объект")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise _LlmRetryable("текстовая модель не вернула choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, Mapping) else None
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise _LlmRetryable("текстовая модель не вернула текст")
    return content


def _as_number(value: object) -> float | None:
    """Return *value* as a finite non-bool number, or ``None``."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def _is_number(value: object) -> bool:
    """Return whether *value* is a finite non-bool number."""
    return _as_number(value) is not None


def _parse_schema(raw: object) -> _SchemaSpec:
    """Validate declarative JSON-object schema config."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config.schema кубика llm должен быть словарём")
    fields: dict[str, _SchemaFieldSpec] = {}
    for name, raw_spec in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise CubePermanentError("имя поля schema должно быть непустой строкой")
        if not isinstance(raw_spec, Mapping):
            raise CubePermanentError(f"поле schema {name!r} должно быть объектом")
        field_type = raw_spec.get("type")
        if not isinstance(field_type, str) or field_type not in _SCHEMA_TYPES:
            raise CubePermanentError(f"поле schema {name!r} имеет неизвестный type")
        required = raw_spec.get("required", True)
        if not isinstance(required, bool):
            raise CubePermanentError(f"required поля schema {name!r} должен быть bool")
        raw_min = raw_spec.get("min")
        raw_max = raw_spec.get("max")
        minimum: float | None = None
        maximum: float | None = None
        if raw_min is not None:
            number_min = _as_number(raw_min)
            if number_min is None:
                raise CubePermanentError(f"min поля schema {name!r} должен быть числом")
            if field_type not in {"number", "integer"}:
                raise CubePermanentError(f"min допустим только для number/integer поля {name!r}")
            minimum = number_min
        if raw_max is not None:
            number_max = _as_number(raw_max)
            if number_max is None:
                raise CubePermanentError(f"max поля schema {name!r} должен быть числом")
            if field_type not in {"number", "integer"}:
                raise CubePermanentError(f"max допустим только для number/integer поля {name!r}")
            maximum = number_max
        if minimum is not None and maximum is not None and minimum > maximum:
            raise CubePermanentError(f"поле schema {name!r}: min больше max")
        raw_enum = raw_spec.get("enum")
        options: tuple[Any, ...] | None = None
        if raw_enum is not None:
            if not isinstance(raw_enum, list | tuple) or not raw_enum:
                raise CubePermanentError(f"enum поля schema {name!r} должен быть непустым списком")
            if not all(_is_json_value(option) for option in raw_enum):
                raise CubePermanentError(f"enum поля schema {name!r} содержит не-JSON значение")
            options = tuple(raw_enum)
        fields[name] = _SchemaFieldSpec(
            type=field_type,  # type: ignore[arg-type]
            required=required,
            min=minimum,
            max=maximum,
            enum=options,
        )
    return _SchemaSpec(fields=fields)


def _parse_verdict(raw: object) -> _VerdictRules:
    """Validate judge score rules, floors and pass score."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config.verdict кубика llm должен быть словарём")
    raw_scores = raw.get("scores")
    if not isinstance(raw_scores, Mapping) or not raw_scores:
        raise CubePermanentError("config.verdict.scores должен быть непустым словарём")
    raw_pass_score = raw.get("pass_score")
    pass_number = _as_number(raw_pass_score)
    if pass_number is None:
        raise CubePermanentError("config.verdict.pass_score должен быть числом")
    if not 0 <= pass_number <= 100:
        raise CubePermanentError("config.verdict.pass_score должен быть в диапазоне 0..100")
    scores: dict[str, _VerdictScoreSpec] = {}
    for name, raw_spec in raw_scores.items():
        if not isinstance(name, str) or not name.strip():
            raise CubePermanentError("имя поля verdict.scores должно быть непустой строкой")
        if not isinstance(raw_spec, Mapping):
            raise CubePermanentError(f"правило verdict.scores {name!r} должно быть объектом")
        raw_max = raw_spec.get("max")
        max_number = _as_number(raw_max)
        if max_number is None or max_number <= 0:
            raise CubePermanentError(f"max поля verdict {name!r} должен быть числом > 0")
        raw_floor = raw_spec.get("floor")
        floor: float | None = None
        if raw_floor is not None:
            floor_number = _as_number(raw_floor)
            if floor_number is None:
                raise CubePermanentError(f"floor поля verdict {name!r} должен быть числом")
            if floor_number < 0 or floor_number > max_number:
                raise CubePermanentError(f"floor поля verdict {name!r} вне диапазона 0..max")
            floor = floor_number
        scores[name] = _VerdictScoreSpec(max=max_number, floor=floor)
    return _VerdictRules(scores=scores, pass_score=pass_number)


def _parse_batch(raw: object) -> _BatchSpec:
    """Validate the optional batch block and its chunk size."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config.batch кубика llm должен быть словарём")
    raw_size = raw.get("size", _BatchSpec().size)
    if isinstance(raw_size, bool) or not isinstance(raw_size, int):
        raise CubePermanentError("config.batch.size кубика llm должен быть целым числом")
    if not 1 <= raw_size <= _BATCH_SIZE_MAX:
        raise CubePermanentError(
            f"config.batch.size кубика llm должен быть в диапазоне 1..{_BATCH_SIZE_MAX}"
        )
    return _BatchSpec(size=raw_size)


def _parse_batch_config(
    config: Mapping[str, Any],
    *,
    verdict: _VerdictRules | None,
    image_input: str | None,
    prompt: str | None,
) -> _BatchSpec | None:
    """Validate the batch block and reject incompatible neighbour keys."""
    raw_batch = config.get("batch")
    if raw_batch is None:
        return None
    batch = _parse_batch(raw_batch)
    if verdict is not None:
        raise CubePermanentError("batch кубика llm несовместим с verdict")
    if image_input is not None:
        raise CubePermanentError("batch кубика llm несовместим с image_input")
    if prompt is None:
        raise CubePermanentError("batch кубика llm требует prompt в конфиге")
    return batch


def _parse_config(config: Mapping[str, Any]) -> LlmCubeConfig:
    """Validate cube config before any request."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика llm должен быть словарём")
    role = config.get("role", "generate")
    if not isinstance(role, str) or role not in {"generate", "judge"}:
        raise CubePermanentError("role кубика llm должен быть generate или judge")
    raw_model = config.get("model")
    model: str | None = None
    if raw_model is not None:
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise CubePermanentError("model кубика llm должен быть непустой строкой")
        model = raw_model.strip()
    raw_temperature = config.get("temperature")
    default_temperature = 0.9 if role == "generate" else 0.0
    if raw_temperature is None:
        temperature = default_temperature
    else:
        if not _is_number(raw_temperature):
            raise CubePermanentError("temperature кубика llm должен быть числом")
        temperature = float(raw_temperature)
    raw_system = config.get("system")
    system: str | None = None
    if raw_system is not None:
        if not isinstance(raw_system, str) or not raw_system.strip():
            raise CubePermanentError("system кубика llm должен быть непустой строкой")
        system = raw_system
    raw_prompt = config.get("prompt")
    prompt: str | None = None
    if raw_prompt is not None:
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise CubePermanentError("prompt кубика llm должен быть непустой строкой")
        prompt = raw_prompt
    raw_image_input = config.get("image_input")
    image_input: str | None = None
    if raw_image_input is not None:
        if not isinstance(raw_image_input, str) or not raw_image_input.strip():
            raise CubePermanentError("image_input кубика llm должен быть непустой строкой")
        image_input = raw_image_input.strip()
    raw_schema = config.get("schema")
    schema_spec = _parse_schema(raw_schema) if raw_schema is not None else None
    raw_verdict = config.get("verdict")
    verdict = _parse_verdict(raw_verdict) if raw_verdict is not None else None
    batch = _parse_batch_config(config, verdict=verdict, image_input=image_input, prompt=prompt)
    return LlmCubeConfig(
        role=role,
        model=model,
        temperature=temperature,
        system=system,
        prompt=prompt,
        image_input=image_input,
        schema_spec=schema_spec,
        verdict=verdict,
        batch=batch,
    )


def _render_template(template: str, inputs: Mapping[str, Any]) -> str:
    """Substitute ``{name}`` placeholders from item inputs."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in inputs:
            raise _InputError(f"нет значения для плейсхолдера {name!r}")
        return str(inputs[name])

    return _PLACEHOLDER_RE.sub(replace, template)


def _image_mime(data: bytes) -> str | None:
    """Decode PNG/JPEG with Pillow and return the MIME type of its actual format."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image_format = image.format
            if image_format not in {"PNG", "JPEG"}:
                return None
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    if image_format == "PNG":
        return "image/png"
    return "image/jpeg"


def _image_data_url(raw_path: object) -> str:
    """Read an image input and build an OpenAI data URL."""
    if isinstance(raw_path, Path):
        path = raw_path
    elif isinstance(raw_path, str) and raw_path.strip():
        path = Path(raw_path)
    else:
        raise _InputError("не задан путь к изображению")
    if not path.is_file():
        raise _InputError("файл изображения не найден")
    try:
        data = path.read_bytes()
    except OSError as ex:
        raise _InputError("не удалось прочитать изображение") from ex
    if not data:
        raise _InputError("файл изображения пуст")
    mime = _image_mime(data)
    if mime is None:
        raise _InputError("поддерживаются только PNG и JPEG")
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _shared_inputs(items: Sequence[CubeItem]) -> dict[str, Any]:
    """Return input values every item of the batch agrees on."""
    if not items:
        return {}
    shared: dict[str, Any] = {}
    common = set(items[0].inputs)
    for item in items[1:]:
        common &= set(item.inputs)
    for name in common:
        first = items[0].inputs[name]
        if all(_json_equal(first, item.inputs[name]) for item in items[1:]):
            shared[name] = first
    return shared


def _batch_elements(items: Sequence[CubeItem]) -> list[dict[str, Any]]:
    """Build the JSON-ready element list of one batched prompt."""
    elements: list[dict[str, Any]] = []
    for item in items:
        element: dict[str, Any] = {"id": item.key}
        element.update(item.inputs)
        elements.append(element)
    return elements


def _json_text(value: Any, what: str) -> str:
    """Serialize a batch value or fail the chunk with an input error."""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as ex:
        raise _InputError(f"{what} нельзя передать в JSON") from ex


def _prepare_batch_messages(
    items: Sequence[CubeItem],
    config: LlmCubeConfig,
) -> list[dict[str, Any]]:
    """Render one prompt for the whole chunk with its element list attached."""
    if config.prompt is None:
        raise _InputError("prompt не задан в конфиге пачки")
    values = _shared_inputs(items)
    values[_ITEMS_PLACEHOLDER] = _json_text(_batch_elements(items), "список элементов пачки")
    prompt = _render_template(config.prompt, values)
    system = _render_template(config.system, values) if config.system is not None else None
    if not prompt.strip():
        raise _InputError("prompt пуст")
    if system is not None and not system.strip():
        raise _InputError("system пуст")
    messages: list[dict[str, Any]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def _prepare_messages(
    item: CubeItem,
    config: LlmCubeConfig,
) -> list[dict[str, Any]]:
    """Render system/prompt templates and attach the optional image."""
    if config.prompt is not None:
        template = config.prompt
    else:
        candidate = item.inputs.get("prompt")
        if not isinstance(candidate, str) or not candidate.strip():
            raise _InputError("prompt не задан во входе и конфиге")
        template = candidate
    try:
        prompt = _render_template(template, item.inputs)
        system = _render_template(config.system, item.inputs) if config.system is not None else None
    except _InputError:
        raise
    if not prompt.strip():
        raise _InputError("prompt пуст")
    if system is not None and not system.strip():
        raise _InputError("system пуст")
    content: Any = prompt
    if config.image_input is not None:
        image_url = _image_data_url(item.inputs.get(config.image_input))
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    messages: list[dict[str, Any]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})
    return messages


def _payload(
    messages: Sequence[Mapping[str, Any]],
    *,
    model: str,
    temperature: float,
    require_json: bool,
) -> dict[str, Any]:
    """Build the non-streaming OpenAI-compatible chat payload."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "stream": False,
    }
    if require_json:
        payload["response_format"] = {"type": "json_object"}
    return payload


def _reject_constant(value: str) -> Any:
    """Reject NaN/Infinity constants in model JSON answers."""
    raise ValueError(f"недопустимая JSON-константа {value!r}")


def _loads_json(raw: str) -> Any:
    """Parse strict JSON without NaN/Infinity constants."""
    return json.loads(raw, parse_constant=_reject_constant)


def _matches_type(value: object, expected: str) -> bool:
    """Return whether *value* matches one declared schema type."""
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return _is_number(value)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, Mapping)
    return False


def _json_equal(left: object, right: object) -> bool:
    """Compare JSON values with strict bool/number distinction."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    left_number = _as_number(left)
    right_number = _as_number(right)
    if left_number is not None and right_number is not None:
        return left_number == right_number
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(_json_equal(left[key], right[key]) for key in left)
    return type(left) is type(right) and left == right


def _schema_error(data: Mapping[str, Any], schema: _SchemaSpec) -> str | None:
    """Validate *data* against the schema and return the first violation."""
    for name, rule in schema.fields.items():
        if name not in data:
            if rule.required:
                return f"нет обязательного поля {name}"
            continue
        value = data[name]
        if not _matches_type(value, rule.type):
            return f"поле {name} должно быть типа {rule.type}"
        number = _as_number(value)
        if rule.type in {"number", "integer"} and number is not None:
            if rule.min is not None and number < rule.min:
                return f"поле {name} меньше min"
            if rule.max is not None and number > rule.max:
                return f"поле {name} больше max"
        if rule.enum is not None and not any(_json_equal(value, option) for option in rule.enum):
            return f"поле {name} не входит в enum"
    return None


def _evaluate_verdict(
    data: Mapping[str, Any],
    rules: _VerdictRules,
) -> tuple[dict[str, Any], list[str]]:
    """Apply score rules, floors and pass score to the JSON answer."""
    raw_scores = data.get("scores")
    if not isinstance(raw_scores, Mapping):
        raise _LlmRetryable("модель не вернула объект scores")
    scores: dict[str, float] = {}
    for field, spec in rules.scores.items():
        if field not in raw_scores:
            raise _LlmRetryable(f"модель не вернула оценку {field}")
        number = _as_number(raw_scores[field])
        if number is None:
            raise _LlmRetryable(f"модель вернула не число для оценки {field}")
        if not 0 <= number <= spec.max:
            raise _LlmRetryable(f"оценка {field} вне диапазона 0..max")
        scores[field] = number
    total = (
        100.0
        * math.fsum(scores[field] / rules.scores[field].max for field in rules.scores)
        / len(scores)
    )
    total = round(total, 10)
    failed: list[str] = []
    reasons: list[str] = []
    for field, spec in rules.scores.items():
        if spec.floor is not None and scores[field] < spec.floor:
            failed.append(field)
            reasons.append(f"{field} {scores[field]:g} < floor {spec.floor:g}")
    if total < rules.pass_score:
        failed.append("total")
        reasons.append(f"total {total:.2f} < pass_score {rules.pass_score:g}")
    verdict = {
        "passed": not failed,
        "total": total,
        "scores": scores,
        "failed": failed,
    }
    return verdict, reasons


def _call_complete(transport: _LlmTransport, payload: Mapping[str, Any]) -> object:
    """Call an injected transport supporting complete/chat or callable protocols."""
    method = getattr(transport, "complete", None)
    if method is None:
        method = getattr(transport, "chat", None)
    if method is not None:
        return method(payload)
    if callable(transport):
        return transport(payload)
    raise _LlmRequestError("адаптер llm не поддерживает complete")


def _chunk_outcomes(
    items: Sequence[CubeItem],
    status: CubeOutcomeStatus,
    reason: str,
) -> list[CubeOutcome]:
    """Build one identical outcome per pending element of a chunk."""
    return [_outcome(item, status, reason=reason) for item in items]


_PASSPORT = CubePassport(
    name="llm",
    work_type=WorkType.LLM,
    description="Генерация текста и судейство с шаблонами, схемой JSON и правилами вердикта.",
)


class LlmCube:
    """Universal LLM cube for generation and configurable judge verdicts."""

    def __init__(
        self,
        settings: GeneratorSettings | None = None,
        *,
        transport: _LlmTransport | None = None,
        client: Any = None,
        http_client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        """Store settings and optional injected transport or HTTP client.

        ``client`` may be either a fake LLM transport (with ``complete`` or
        ``chat``) or an ``httpx.Client`` for the default HTTP adapter.
        """
        self._settings = settings
        self._transport = transport
        self._http_client = http_client
        if client is not None:
            if transport is None and (
                callable(client) or hasattr(client, "complete") or hasattr(client, "chat")
            ):
                self._transport = client
            elif self._http_client is None:
                self._http_client = client
        self._timeout = timeout
        self._sleep = sleep

    @property
    def passport(self) -> CubePassport:
        """Passport of the universal LLM cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and process items one request each or in batches."""
        validate_unique_items(items)
        parsed = _parse_config(config)
        settings = _load_settings(self._settings)
        model = self._resolve_model(parsed, settings)
        transport = self._resolve_transport(settings)
        if parsed.batch is None:
            outcomes = [self._check_item(item, parsed, model, transport) for item in items]
        else:
            outcomes = self._run_batched(items, parsed, model, transport)
        return CubeResult(outcomes=tuple(outcomes))

    def _run_batched(
        self,
        items: Sequence[CubeItem],
        config: LlmCubeConfig,
        model: str,
        transport: _LlmTransport,
    ) -> list[CubeOutcome]:
        """Split items into chunks and send one request per chunk."""
        batch = config.batch
        if batch is None:
            raise CubePermanentError("batch кубика llm не настроен")
        outcomes: list[CubeOutcome] = []
        for start in range(0, len(items), batch.size):
            chunk = list(items[start : start + batch.size])
            outcomes.extend(self._check_chunk(chunk, config, model, transport))
        return outcomes

    def _check_chunk(
        self,
        items: Sequence[CubeItem],
        config: LlmCubeConfig,
        model: str,
        transport: _LlmTransport,
    ) -> list[CubeOutcome]:
        """Send one chunk and retry only the elements whose answers failed."""
        results: dict[str, CubeOutcome] = {}
        pending = list(items)
        for attempt in range(_BATCH_ATTEMPTS):
            if not pending:
                break
            try:
                messages = _prepare_batch_messages(pending, config)
            except _InputError as ex:
                input_failures = _chunk_outcomes(pending, CubeOutcomeStatus.FAILED, str(ex))
                results.update({outcome.key: outcome for outcome in input_failures})
                break
            payload = _payload(
                messages,
                model=model,
                temperature=config.temperature,
                require_json=False,
            )
            raw, terminal = self._request_chunk(transport, payload, pending)
            if terminal is not None:
                results.update({outcome.key: outcome for outcome in terminal})
                break
            assert raw is not None
            answered, failed = self._parse_batch_answer(raw, pending, config, model)
            results.update(answered)
            if not failed:
                break
            if attempt + 1 >= _BATCH_ATTEMPTS:
                for item, reason in failed:
                    results[item.key] = _outcome(item, CubeOutcomeStatus.RETRY, reason=reason)
                break
            pending = [item for item, _ in failed]
        return [results[item.key] for item in items]

    def _request_chunk(
        self,
        transport: _LlmTransport,
        payload: Mapping[str, Any],
        pending: Sequence[CubeItem],
    ) -> tuple[str | None, list[CubeOutcome] | None]:
        """Call the model for one chunk and map transport failures to outcomes."""
        try:
            raw = _call_complete(transport, payload)
        except _LlmRequestError as ex:
            return None, _chunk_outcomes(pending, CubeOutcomeStatus.FAILED, str(ex))
        except httpx.InvalidURL:
            return None, _chunk_outcomes(
                pending,
                CubeOutcomeStatus.FAILED,
                "неверный адрес текстовой модели",
            )
        except (
            _LlmRetryable,
            httpx.RequestError,
            TimeoutError,
            ConnectionError,
        ) as ex:
            return None, _chunk_outcomes(
                pending,
                CubeOutcomeStatus.RETRY,
                str(ex) or "текстовая модель недоступна",
            )
        if not isinstance(raw, str) or not raw.strip():
            return None, _chunk_outcomes(
                pending,
                CubeOutcomeStatus.RETRY,
                "текстовая модель вернула пустой ответ",
            )
        return raw, None

    def _parse_batch_answer(
        self,
        raw: str,
        items: Sequence[CubeItem],
        config: LlmCubeConfig,
        model: str,
    ) -> tuple[dict[str, CubeOutcome], list[tuple[CubeItem, str]]]:
        """Map one JSON array answer to items and collect per-element failures."""
        try:
            parsed = _loads_json(raw)
        except ValueError:
            return {}, [(item, "модель вернула невалидный JSON") for item in items]
        if not isinstance(parsed, list):
            return {}, [(item, "модель вернула JSON не в виде массива") for item in items]
        outcomes: dict[str, CubeOutcome] = {}
        failed: list[tuple[CubeItem, str]] = []
        for index, item in enumerate(items):
            if index >= len(parsed):
                failed.append((item, "в ответе модели меньше элементов, чем в пачке"))
                continue
            element = parsed[index]
            if not isinstance(element, Mapping):
                failed.append((item, f"элемент {index + 1} ответа модели не объект"))
                continue
            data = dict(element)
            if config.schema_spec is not None:
                violation = _schema_error(data, config.schema_spec)
                if violation is not None:
                    failed.append(
                        (item, f"элемент {index + 1} не соответствует схеме: {violation}")
                    )
                    continue
            outcomes[item.key] = _outcome(
                item,
                CubeOutcomeStatus.OK,
                outputs={
                    "text": json.dumps(data, ensure_ascii=False),
                    "data": data,
                    "model": model,
                },
            )
        return outcomes, failed

    def _resolve_model(self, config: LlmCubeConfig, settings: GeneratorSettings) -> str:
        """Pick the configured model or the role-specific generator model."""
        if config.model is not None:
            return config.model
        attribute = "judge_model" if config.role == "judge" else "model"
        raw = getattr(settings, attribute, None)
        if not isinstance(raw, str) or not raw.strip():
            raw = "deepseek-v4.1-flash"
        return raw.strip()

    def _resolve_transport(self, settings: GeneratorSettings) -> _LlmTransport:
        """Build the HTTP adapter lazily so fake transports need no API key."""
        if self._transport is not None:
            return self._transport
        key = _require_key(settings)
        url = _base_url(settings)
        return _LlmHttpAdapter(
            url=f"{url}/chat/completions",
            key=key,
            client=self._http_client,
            timeout=self._timeout,
        )

    def _check_item(
        self,
        item: CubeItem,
        config: LlmCubeConfig,
        model: str,
        transport: _LlmTransport,
    ) -> CubeOutcome:
        """Prepare one request, call the model and apply schema/verdict."""
        try:
            messages = _prepare_messages(item, config)
        except _InputError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        require_json = config.schema_spec is not None or config.verdict is not None
        payload = _payload(
            messages,
            model=model,
            temperature=config.temperature,
            require_json=require_json,
        )
        try:
            raw = _call_complete(transport, payload)
        except _LlmRequestError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except httpx.InvalidURL:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="неверный адрес текстовой модели",
            )
        except (
            _LlmRetryable,
            httpx.RequestError,
            TimeoutError,
            ConnectionError,
        ) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=str(ex) or "текстовая модель недоступна",
            )
        if not isinstance(raw, str) or not raw.strip():
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="текстовая модель вернула пустой ответ",
            )
        return self._parse_answer(item, raw, config, model)

    def _parse_answer(
        self,
        item: CubeItem,
        raw: str,
        config: LlmCubeConfig,
        model: str,
    ) -> CubeOutcome:
        """Parse JSON, validate schema and evaluate the optional verdict."""
        require_json = config.schema_spec is not None or config.verdict is not None
        data: Any
        if require_json:
            try:
                parsed = _loads_json(raw)
            except ValueError:
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason="модель вернула невалидный JSON",
                )
            if not isinstance(parsed, Mapping):
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason="модель вернула JSON не в виде объекта",
                )
            data = dict(parsed)
            if config.schema_spec is not None:
                violation = _schema_error(data, config.schema_spec)
                if violation is not None:
                    return _outcome(
                        item,
                        CubeOutcomeStatus.RETRY,
                        reason=f"ответ не соответствует схеме: {violation}",
                    )
        else:
            try:
                data = _loads_json(raw)
            except ValueError:
                data = None
        base_outputs: dict[str, Any] = {"text": raw, "data": data, "model": model}
        if config.verdict is None:
            return _outcome(item, CubeOutcomeStatus.OK, outputs=base_outputs)
        try:
            verdict, failures = _evaluate_verdict(data, config.verdict)
        except _LlmRetryable as ex:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=str(ex))
        outputs = {
            "text": raw,
            "data": data,
            "verdict": verdict,
            "model": model,
        }
        if not verdict["passed"]:
            reason = "вердикт не пройден: " + "; ".join(failures)
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                outputs=outputs,
                reason=reason or "вердикт не пройден",
            )
        return _outcome(item, CubeOutcomeStatus.OK, outputs=outputs)


__all__ = ["LlmCube"]
