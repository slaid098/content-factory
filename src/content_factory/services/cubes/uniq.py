"""Local ``uniq`` cube: one render of the external uniqueization engine.

The cube never re-encodes or writes into the raw pool. It runs the engine in
a per-attempt directory under ``work_dir``, validates the result document and
the output hash, and checkpoints the attempt in the durable item state so a
crashed pass resumes with the next attempt instead of reusing a directory.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
from content_factory.services.cubes._local import InputPathError, resolve_input_path
from content_factory.services.cubes._shared import _ArtifactError, resolve_work_destination
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.state import checkpoint, load_state
from content_factory.services.cubes.validation import validate_unique_items

_CONFIG_KEYS = frozenset({"engine_profile", "engine_bin", "timeout_s", "max_attempts"})
_DEFAULT_ENGINE = "video-uniq-engine"
_DEFAULT_TIMEOUT_S = 1800.0
_DEFAULT_MAX_ATTEMPTS = 3
_SUPPORTED_SCHEMA_VERSIONS = frozenset({1, "1", 2, "2"})
_PERMANENT_CODES = frozenset(
    {
        "incompatible_schema",
        "invalid_job",
        "invalid_recipe",
        "unknown_effect",
        "unknown_profile",
        "unsupported_schema_version",
    }
)
_COMPLETED_FIELDS = (
    "engine_version",
    "recipe_version",
    "output_sha256",
    "seed",
    "effects",
    "params",
    "timings_ms",
)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_OUTPUT_NAME = "output.mp4"
_RESULT_NAME = "result.json"
_MAX_STDERR = 500
_DIR_MODE = 0o755

_UNIQ_PASSPORT = CubePassport(
    name="uniq",
    work_type=WorkType.LOCAL,
    description="Уникализация видео внешним движком с попытками и durable state.",
)


class _RetryFailure(Exception):
    """One attempt failed for a temporary reason and may repeat."""


@dataclass(frozen=True, slots=True)
class _UniqConfig:
    """Validated ``uniq`` cube config."""

    engine_profile: Path
    engine_bin: str
    timeout_s: float
    max_attempts: int


@dataclass(frozen=True, slots=True)
class _Completed:
    """Validated payload of a completed engine result."""

    output_sha256: str
    engine_version: str
    recipe_version: str
    seed: Any
    effects: Any
    params: Any
    qc: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _Attempt:
    """One prepared render attempt of a stable copy identity."""

    directory: Path
    output: Path
    result: Path
    source: Path
    source_sha256: str
    copy_id: str
    copy_index: int
    raw_id: str | None
    attempt: int


def _parse_config(config: Mapping[str, Any], context: CubeContext) -> _UniqConfig:
    """Validate the whole cube config before any item is rendered."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика uniq должен быть словарём")
    unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config.uniq: неизвестные ключи {', '.join(unknown)}")
    profile = _engine_profile(config.get("engine_profile"), context.data_dir)
    return _UniqConfig(
        engine_profile=profile,
        engine_bin=_engine_bin(config.get("engine_bin"), context.data_dir),
        timeout_s=_timeout_s(config.get("timeout_s")),
        max_attempts=_max_attempts(config.get("max_attempts")),
    )


def _engine_profile(raw: object, data_dir: Path) -> Path:
    """Resolve the optional engine profile YAML as a plain regular file."""
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError("config.engine_profile должен быть непустым путём")
    text = raw.strip()
    if "\x00" in text:
        raise CubePermanentError("config.engine_profile содержит NUL")
    base = data_dir.resolve(strict=False)
    candidate = Path(text)
    absolute = candidate.is_absolute()
    if not absolute:
        candidate = base / candidate
    if candidate.is_symlink():
        raise CubePermanentError("config.engine_profile не может быть symlink")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as ex:
        raise CubePermanentError(f"config.engine_profile недоступен: {ex}") from ex
    if not absolute and not resolved.is_relative_to(base):
        raise CubePermanentError("config.engine_profile выходит за data_dir")
    if not resolved.is_file():
        raise CubePermanentError("config.engine_profile должен быть обычным файлом")
    return resolved


def _engine_bin(raw: object, data_dir: Path) -> str:
    """Resolve the engine executable from config, env or the default name."""
    if raw is None:
        value = os.environ.get("GENERATOR_UNIQ_EXECUTABLE", "").strip() or _DEFAULT_ENGINE
    else:
        if not isinstance(raw, str) or not raw.strip():
            raise CubePermanentError("config.engine_bin должен быть непустой строкой")
        value = raw.strip()
    if "\x00" in value:
        raise CubePermanentError("config.engine_bin содержит NUL")
    if "/" not in value and os.sep not in value:
        found = shutil.which(value)
        if found is None:
            raise CubePermanentError(f"движок uniq недоступен: {value}")
        return found
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = data_dir.resolve(strict=False) / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as ex:
        raise CubePermanentError(f"движок uniq недоступен: {value}") from ex
    if not resolved.is_file():
        raise CubePermanentError(f"движок uniq недоступен: {value}")
    return str(resolved)


def _timeout_s(raw: object) -> float:
    """Read a positive finite subprocess timeout."""
    if raw is None:
        return _DEFAULT_TIMEOUT_S
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise CubePermanentError("config.timeout_s должен быть числом")
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise CubePermanentError("config.timeout_s должен быть положительным числом")
    return value


def _max_attempts(raw: object) -> int:
    """Read the attempt budget as an integer of at least one."""
    if raw is None:
        return _DEFAULT_MAX_ATTEMPTS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise CubePermanentError("config.max_attempts должен быть целым >= 1")
    return raw


def _copy_index(raw: object) -> int:
    """Read the optional one-based copy index input."""
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise CubePermanentError("вход copy_index должен быть целым >= 1")
    return raw


def _raw_id(raw: object) -> str | None:
    """Read the optional raw pool identifier of the claim input."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError("вход raw_id должен быть непустой строкой")
    return raw.strip()


def _copy_id(context: CubeContext, item_key: str, copy_index: int) -> str:
    """Return the stable identity of one logical copy of an item."""
    text = f"{context.owner_id}:{context.variant_id}:{item_key}:{copy_index}"
    return hashlib.sha256(text.encode()).hexdigest()


def _attempt(raw: object) -> int:
    """Read a persisted attempt counter, treating a broken value as zero."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 of one file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_sha256(value: object) -> str | None:
    """Return a normalized SHA-256 or ``None`` when the value is malformed."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _SHA256_RE.fullmatch(text) else None


def _require_schema_version(value: object) -> None:
    """Accept only the integer 1/2 and their string forms as schema versions."""
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise CubePermanentError(f"несовместимая schema_version result: {value!r}")
    if value not in _SUPPORTED_SCHEMA_VERSIONS:
        raise CubePermanentError(f"несовместимая schema_version result: {value!r}")


def _read_result(path: Path) -> Mapping[str, Any]:
    """Read and schema-check the engine result document.

    Raises:
        CubePermanentError: The schema version is not one this cube reads.
        _RetryFailure: The document is missing, unreadable or not an object.
    """
    try:
        raw = path.read_bytes()
    except OSError as ex:
        raise _RetryFailure(f"движок uniq не записал result.json: {ex}") from ex
    try:
        data: Any = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as ex:
        raise _RetryFailure(f"result.json движка uniq не JSON: {ex}") from ex
    if not isinstance(data, Mapping):
        raise _RetryFailure("result.json движка uniq не объект")
    _require_schema_version(data.get("schema_version"))
    return data


def _error_reason(data: Mapping[str, Any]) -> str:
    """Return the log-safe reason of a failed result in v1 or v2 schema."""
    error = data.get("error")
    code = ""
    message = ""
    if isinstance(error, str):
        message = error.strip()
    elif isinstance(error, Mapping):
        raw_code = error.get("code")
        raw_message = error.get("message")
        code = raw_code.strip().lower() if isinstance(raw_code, str) else ""
        message = raw_message.strip() if isinstance(raw_message, str) else ""
    if not code:
        extra = data.get("error_code")
        code = extra.strip().lower() if isinstance(extra, str) else ""
    if code and message and code not in message:
        return f"{code}: {message}"
    return message or code or "движок uniq вернул failed без error"


def _error_code(data: Mapping[str, Any]) -> str:
    """Return the lowercase engine error code of a failed result."""
    error = data.get("error")
    if isinstance(error, str):
        text = error.strip().lower()
        if text in _PERMANENT_CODES:
            return text
    if isinstance(error, Mapping):
        raw = error.get("code")
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    extra = data.get("error_code")
    return extra.strip().lower() if isinstance(extra, str) else ""


def _classify_failed(data: Mapping[str, Any]) -> _RetryFailure:
    """Raise a permanent error for a permanent engine code, else return retry."""
    if _error_code(data) in _PERMANENT_CODES:
        raise CubePermanentError(_error_reason(data))
    return _RetryFailure(_error_reason(data))


def _completed(data: Mapping[str, Any], output: Path) -> _Completed:
    """Validate a completed result against its rendered output file."""
    missing = [name for name in _COMPLETED_FIELDS if data.get(name) is None]
    if missing:
        raise _RetryFailure(f"result completed без полей: {', '.join(missing)}")
    qc = data.get("qc")
    if not isinstance(qc, Mapping) or qc.get("passed") is not True:
        raise _RetryFailure("QC движка uniq не пройден")
    expected = _normalized_sha256(data.get("output_sha256"))
    if expected is None:
        raise _RetryFailure("result completed без корректного output_sha256")
    try:
        if not output.is_file():
            raise _RetryFailure("движок uniq не создал output.mp4")
        size = output.stat().st_size
    except OSError as ex:
        raise _RetryFailure(f"движок uniq не создал output.mp4: {ex}") from ex
    if size <= 0:
        raise _RetryFailure("движок uniq создал пустой output.mp4")
    try:
        digest = _sha256_file(output)
    except OSError as ex:
        raise _RetryFailure(f"не удалось прочитать output.mp4: {ex}") from ex
    if digest != expected:
        raise _RetryFailure("output_sha256 не совпадает с output.mp4")
    return _Completed(
        output_sha256=digest,
        engine_version=_text_field(data, "engine_version"),
        recipe_version=_text_field(data, "recipe_version"),
        seed=data.get("seed"),
        effects=data.get("effects"),
        params=data.get("params"),
        qc=qc,
    )


def _text_field(data: Mapping[str, Any], name: str) -> str:
    """Return a non-empty text field of a completed result."""
    raw = data.get(name)
    if not isinstance(raw, str) or not raw.strip():
        raise _RetryFailure(f"result completed без непустого {name}")
    return raw.strip()


def _process_failure_text(process: subprocess.CompletedProcess[bytes]) -> str:
    """Return a short, log-safe description of a non-zero engine exit."""
    stderr = process.stderr.decode("utf-8", errors="replace").strip()
    stdout = process.stdout.decode("utf-8", errors="replace").strip()
    detail = stderr or stdout or "нет вывода"
    return f"exit={process.returncode}: {detail[-_MAX_STDERR:]}"


def _process_failure(
    process: subprocess.CompletedProcess[bytes],
    result: Path,
) -> _RetryFailure:
    """Classify a non-zero exit through a result file the engine managed to write."""
    if result.is_file():
        try:
            data = _read_result(result)
        except CubePermanentError:
            raise
        except _RetryFailure as ex:
            raise _RetryFailure(f"{_process_failure_text(process)}; result: {ex}") from ex
        status = data.get("status")
        if status == "failed":
            raise _classify_failed(data)
        if status == "qc_failed":
            raise _RetryFailure("QC движка uniq не пройден")
    return _RetryFailure(_process_failure_text(process))


def _evaluate(
    process: subprocess.CompletedProcess[bytes],
    attempt: _Attempt,
) -> _Completed:
    """Validate one finished engine process and its result document."""
    if process.returncode != 0:
        raise _process_failure(process, attempt.result)
    data = _read_result(attempt.result)
    status = data.get("status")
    if status == "failed":
        raise _classify_failed(data)
    if status == "qc_failed":
        raise _RetryFailure("QC движка uniq не пройден")
    if status != "completed":
        raise _RetryFailure(f"движок uniq вернул неизвестный статус: {status!r}")
    return _completed(data, attempt.output)


def _metadata(
    config: _UniqConfig,
    attempt: _Attempt,
    completed: _Completed,
) -> dict[str, Any]:
    """Build the provenance mapping shared with the next pipeline steps."""
    return {
        "source": str(attempt.source),
        "copy_id": attempt.copy_id,
        "copy_index": attempt.copy_index,
        "source_sha256": attempt.source_sha256,
        "copy_sha256": completed.output_sha256,
        "engine_profile": str(config.engine_profile),
        "engine_version": completed.engine_version,
        "recipe_version": completed.recipe_version,
        "seed": completed.seed,
        "effects": completed.effects,
        "params": completed.params,
        "qc": dict(completed.qc),
        "status": "completed",
    }


def _outputs(
    attempt: _Attempt,
    completed: _Completed,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the absolute outputs of a completed render attempt."""
    outputs: dict[str, Any] = {
        "media": str(attempt.output),
        "result": str(attempt.result),
        "source": str(attempt.source),
        "source_sha256": attempt.source_sha256,
        "copy_id": attempt.copy_id,
        "copy_index": attempt.copy_index,
        "attempt": attempt.attempt,
        "output_sha256": completed.output_sha256,
        "engine_version": completed.engine_version,
        "recipe_version": completed.recipe_version,
        "seed": completed.seed,
        "effects": completed.effects,
        "params": completed.params,
        "qc_passed": True,
        "metadata": dict(metadata),
    }
    if attempt.raw_id is not None:
        outputs["raw_id"] = attempt.raw_id
    return outputs


class UniqCube:
    """Local uniqueization cube backed by the external render engine."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the local uniq cube."""
        return _UNIQ_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Render every item once and map failures to cube outcomes."""
        validate_unique_items(items)
        parsed = _parse_config(config, context)
        return CubeResult(outcomes=tuple(self._item(item, parsed, context) for item in items))

    def _item(
        self,
        item: CubeItem,
        config: _UniqConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Render one item with the next attempt of its stable copy identity."""
        try:
            source = resolve_input_path(item.inputs.get("media"), context)
        except InputPathError as ex:
            raise CubePermanentError(f"media uniq: {ex}") from ex
        copy_index = _copy_index(item.inputs.get("copy_index"))
        raw_id = _raw_id(item.inputs.get("raw_id"))
        copy_id = _copy_id(context, item.key, copy_index)
        state = load_state(item)
        record = _record(state)
        previous = _attempt(record.get("attempt"))
        if previous >= config.max_attempts:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason=f"исчерпаны попытки uniq: {previous} из {config.max_attempts}",
            )
        try:
            source_sha256 = _sha256_file(source)
        except OSError as ex:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=f"нет доступа к media: {ex}")
        attempt = previous + 1
        prepared = self._prepare(
            item,
            context,
            copy_id=copy_id,
            attempt=attempt,
            source=source,
            source_sha256=source_sha256,
            copy_index=copy_index,
            raw_id=raw_id,
        )
        if isinstance(prepared, CubeOutcome):
            return prepared
        started = self._start(
            item,
            context,
            state=state,
            record=record,
            prepared=prepared,
            source_sha256=source_sha256,
        )
        if started is not None:
            return started
        return self._render(
            item,
            config,
            prepared,
            state=state,
            record=record,
            context=context,
        )

    def _start(
        self,
        item: CubeItem,
        context: CubeContext,
        *,
        state: dict[str, Any],
        record: dict[str, Any],
        prepared: _Attempt,
        source_sha256: str,
    ) -> CubeOutcome | None:
        """Checkpoint the incremented attempt before the engine starts."""
        record.update(
            {
                "copy_id": prepared.copy_id,
                "copy_index": prepared.copy_index,
                "attempt": prepared.attempt,
                "source_sha256": source_sha256,
                "output_path": str(prepared.output),
                "result_path": str(prepared.result),
                "status": "running",
            }
        )
        state["uniq"] = record
        saved = checkpoint(
            context,
            item.key,
            state,
            reason="запуск попытки uniq",
            data={"copy_id": prepared.copy_id, "attempt": prepared.attempt},
        )
        if saved is False:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="не удалось сохранить состояние попытки uniq",
            )
        return None

    def _render(
        self,
        item: CubeItem,
        config: _UniqConfig,
        prepared: _Attempt,
        *,
        state: dict[str, Any],
        record: dict[str, Any],
        context: CubeContext,
    ) -> CubeOutcome:
        """Run one attempt and map its temporary failure to retry or reject."""
        try:
            process = self._run(config, prepared)
            completed = _evaluate(process, prepared)
        except _RetryFailure as ex:
            return self._failed_item(item, prepared.attempt, config.max_attempts, str(ex))
        return self._success(
            item,
            state=state,
            record=record,
            context=context,
            config=config,
            attempt=prepared,
            completed=completed,
        )

    def _prepare(
        self,
        item: CubeItem,
        context: CubeContext,
        *,
        copy_id: str,
        attempt: int,
        source: Path,
        source_sha256: str,
        copy_index: int,
        raw_id: str | None,
    ) -> _Attempt | CubeOutcome:
        """Create the attempt directory safely and clear its stale artifacts."""
        try:
            directory = resolve_work_destination(
                context.work_dir,
                f"uniq/{copy_id[:16]}/attempt-{attempt}",
            )
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        output = directory / _OUTPUT_NAME
        result = directory / _RESULT_NAME
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
            for stale in (output, result):
                if stale.is_symlink() or stale.is_file():
                    stale.unlink(missing_ok=True)
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"не удалось подготовить каталог попытки uniq: {ex}",
            )
        return _Attempt(
            directory=directory,
            output=output,
            result=result,
            source=source,
            source_sha256=source_sha256,
            copy_id=copy_id,
            copy_index=copy_index,
            raw_id=raw_id,
            attempt=attempt,
        )

    def _run(
        self,
        config: _UniqConfig,
        attempt: _Attempt,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run one engine render without a shell in the attempt directory."""
        argv = [
            config.engine_bin,
            "render",
            "--input",
            str(attempt.source),
            "--output",
            str(attempt.output),
            "--profile",
            str(config.engine_profile),
            "--copy-index",
            str(attempt.copy_index),
            "--attempt",
            str(attempt.attempt),
            "--result",
            str(attempt.result),
        ]
        try:
            return subprocess.run(
                argv,
                cwd=str(attempt.directory),
                capture_output=True,
                timeout=config.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as ex:
            raise _RetryFailure(f"движок uniq не уложился в {config.timeout_s:g} с") from ex
        except (FileNotFoundError, PermissionError) as ex:
            raise CubePermanentError(f"движок uniq недоступен: {config.engine_bin}: {ex}") from ex
        except OSError as ex:
            raise _RetryFailure(f"движок uniq не запустился: {ex}") from ex

    def _failed_item(
        self,
        item: CubeItem,
        attempt: int,
        max_attempts: int,
        reason: str,
    ) -> CubeOutcome:
        """Repeat a temporary failure until the attempt budget is spent."""
        status = CubeOutcomeStatus.RETRY if attempt < max_attempts else CubeOutcomeStatus.REJECTED
        return _outcome(item, status, reason=reason)

    def _success(
        self,
        item: CubeItem,
        *,
        state: dict[str, Any],
        record: dict[str, Any],
        context: CubeContext,
        config: _UniqConfig,
        attempt: _Attempt,
        completed: _Completed,
    ) -> CubeOutcome:
        """Checkpoint the completed attempt and build its outputs and metadata."""
        metadata = _metadata(config, attempt, completed)
        record.update(
            {
                "status": "completed",
                "output_sha256": completed.output_sha256,
                "engine_version": completed.engine_version,
                "recipe_version": completed.recipe_version,
                "seed": completed.seed,
                "effects": completed.effects,
                "params": completed.params,
                "qc": dict(completed.qc),
            }
        )
        state["uniq"] = record
        saved = checkpoint(
            context,
            item.key,
            state,
            reason="uniq завершён",
            data={"copy_id": attempt.copy_id, "attempt": attempt.attempt},
        )
        if saved is False:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="не удалось сохранить завершённое состояние uniq",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_outputs(attempt, completed, metadata),
        )


def _record(state: dict[str, Any]) -> dict[str, Any]:
    """Return the mutable uniq record of a detached durable state."""
    raw = state.get("uniq")
    return dict(raw) if isinstance(raw, Mapping) else {}


__all__ = ["UniqCube"]
