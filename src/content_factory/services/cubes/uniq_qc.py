"""Local ``uniq_qc`` cube: thin acceptance gate after the uniqueization engine.

The cube trusts nothing the engine says about its own run: it re-reads the
result document, the provenance mapping and both files, and recomputes the
hashes. The only external check is the Content ID command line, which compares
the candidate with its original source. Profile checks, Jade, ``ffprobe`` and
sibling-copy comparisons are not part of this cube.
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
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import validate_unique_items

_CONFIG_KEYS = frozenset({"content_id", "content_id_bin", "timeout_s"})
_CONTENT_ID_KEYS = frozenset({"max_similarity", "allow_unchecked_content_id"})
_DEFAULT_CONTENT_ID = "content-id"
_DEFAULT_TIMEOUT_S = 300.0
_SUPPORTED_SCHEMA_VERSIONS = frozenset({1, "1", 2, "2"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MAX_OUTPUT = 500

_UNIQ_QC_PASSPORT = CubePassport(
    name="uniq_qc",
    work_type=WorkType.LOCAL,
    description="Тонкая приёмка uniq: result, хэши и Content ID.",
)


class _Rejected(Exception):
    """The candidate does not pass the acceptance checks."""


class _RetryFailure(Exception):
    """The Content ID command failed for a temporary reason."""


@dataclass(frozen=True, slots=True)
class _UniqQcConfig:
    """Validated ``uniq_qc`` cube config."""

    max_similarity: float
    allow_unchecked: bool
    content_id_bin: str
    timeout_s: float


@dataclass(frozen=True, slots=True)
class _Verdict:
    """Validated response of one Content ID check."""

    available: bool
    checked: bool
    similarity: float | None
    reason: str | None

    def payload(self, max_similarity: float) -> dict[str, Any]:
        """Build the ``content_id`` mapping shared with outputs and metadata."""
        return {
            "available": self.available,
            "checked": self.checked,
            "similarity": self.similarity,
            "reason": self.reason,
            "max_similarity": max_similarity,
        }


def _parse_config(config: Mapping[str, Any], context: CubeContext) -> _UniqQcConfig:
    """Validate the whole cube config before any item is checked."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика uniq_qc должен быть словарём")
    unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config кубика uniq_qc: неизвестные ключи {', '.join(unknown)}")
    content_id = config.get("content_id")
    if not isinstance(content_id, Mapping):
        raise CubePermanentError("config.content_id должен быть словарём")
    inner = sorted(str(key) for key in content_id if key not in _CONTENT_ID_KEYS)
    if inner:
        raise CubePermanentError(f"config.content_id: неизвестные ключи {', '.join(inner)}")
    return _UniqQcConfig(
        max_similarity=_max_similarity(content_id.get("max_similarity")),
        allow_unchecked=_allow_unchecked(content_id.get("allow_unchecked_content_id")),
        content_id_bin=_content_id_bin(config.get("content_id_bin"), context.data_dir),
        timeout_s=_timeout_s(config.get("timeout_s")),
    )


def _max_similarity(raw: object) -> float:
    """Read the required Content ID similarity threshold of ``[0, 1]``."""
    if raw is None:
        raise CubePermanentError("config.content_id.max_similarity обязателен")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise CubePermanentError("config.content_id.max_similarity должен быть числом")
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise CubePermanentError("config.content_id.max_similarity должен быть в диапазоне 0..1")
    return value


def _allow_unchecked(raw: object) -> bool:
    """Read the optional flag that accepts an unchecked Content ID response."""
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise CubePermanentError("config.content_id.allow_unchecked_content_id должен быть bool")
    return raw


def _content_id_bin(raw: object, data_dir: Path) -> str:
    """Resolve the Content ID executable from config, env or the default name."""
    if raw is None:
        value = os.environ.get("GENERATOR_CONTENT_ID_EXECUTABLE", "").strip() or _DEFAULT_CONTENT_ID
    else:
        if not isinstance(raw, str) or not raw.strip():
            raise CubePermanentError("config.content_id_bin должен быть непустой строкой")
        value = raw.strip()
    if "\x00" in value:
        raise CubePermanentError("config.content_id_bin содержит NUL")
    if "/" not in value and os.sep not in value:
        found = shutil.which(value)
        if found is None:
            raise CubePermanentError(f"Content ID недоступен: {value}")
        return found
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = data_dir.resolve(strict=False) / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as ex:
        raise CubePermanentError(f"Content ID недоступен: {value}") from ex
    if not resolved.is_file():
        raise CubePermanentError(f"Content ID недоступен: {value}")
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


def _present(value: object) -> bool:
    """Return whether a provenance value carries a non-empty payload."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | dict):
        return bool(value)
    return True


def _text_field(raw: Mapping[str, Any], name: str) -> str:
    """Return a non-empty text field of a mapping."""
    value = raw.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _Rejected(f"нет непустого {name}")
    return value.strip()


def _read_result(path: Path) -> Mapping[str, Any]:
    """Read and schema-check the engine result document."""
    try:
        raw = path.read_bytes()
    except OSError as ex:
        raise _Rejected(f"result uniq не читается: {ex}") from ex
    try:
        data: Any = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as ex:
        raise _Rejected(f"result uniq не JSON: {ex}") from ex
    if not isinstance(data, Mapping):
        raise _Rejected("result uniq не объект")
    version = data.get("schema_version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int | str)
        or version not in _SUPPORTED_SCHEMA_VERSIONS
    ):
        raise _Rejected(f"несовместимая schema_version result: {version!r}")
    return data


def _completed(data: Mapping[str, Any]) -> None:
    """Require a completed result with a passed engine QC and full fields."""
    if data.get("status") != "completed":
        raise _Rejected(f"result uniq в статусе {data.get('status')!r}")
    qc = data.get("qc")
    if not isinstance(qc, Mapping) or qc.get("passed") is not True:
        raise _Rejected("QC движка uniq не пройден")
    _text_field(data, "engine_version")
    _text_field(data, "recipe_version")
    if not _present(data.get("seed")):
        raise _Rejected("result completed без seed")
    if not _present(data.get("effects")):
        raise _Rejected("result completed без effects")
    if _normalized_sha256(data.get("output_sha256")) is None:
        raise _Rejected("result completed без корректного output_sha256")


def _checked_metadata(raw: Mapping[str, Any], result: Mapping[str, Any]) -> None:
    """Require complete provenance that matches the completed result."""
    _text_field(raw, "copy_id")
    copy_index = raw.get("copy_index")
    if isinstance(copy_index, bool) or not isinstance(copy_index, int) or copy_index < 1:
        raise _Rejected("metadata uniq без copy_index >= 1")
    for name in ("source_sha256", "copy_sha256"):
        if _normalized_sha256(raw.get(name)) is None:
            raise _Rejected(f"metadata uniq без корректного {name}")
    _text_field(raw, "engine_profile")
    for name in ("engine_version", "recipe_version"):
        _text_field(raw, name)
    if not _present(raw.get("seed")):
        raise _Rejected("metadata uniq без seed")
    if not _present(raw.get("effects")):
        raise _Rejected("metadata uniq без effects")
    if raw.get("qc") is None:
        raise _Rejected("metadata uniq без qc")
    for name in ("engine_version", "recipe_version", "seed", "effects"):
        if raw.get(name) != result.get(name):
            raise _Rejected(f"metadata uniq: {name} не совпадает с result")
    copy_sha256 = _normalized_sha256(raw.get("copy_sha256"))
    if copy_sha256 != _normalized_sha256(result.get("output_sha256")):
        raise _Rejected("metadata uniq: copy_sha256 не совпадает с output_sha256 result")


def _checked_source(source: Path, expected: str) -> None:
    """Require a readable source whose SHA-256 matches the provenance."""
    if not source.is_file():
        raise _Rejected("исходник uniq_qc не найден")
    try:
        actual = _sha256_file(source)
    except OSError as ex:
        raise _Rejected(f"исходник uniq_qc не читается: {ex}") from ex
    if actual != expected:
        raise _Rejected("source_sha256 не совпадает с исходником")


def _checked_media(media: Path, expected: str) -> None:
    """Require a non-empty regular candidate whose SHA-256 matches the provenance."""
    if not media.is_file():
        raise _Rejected("кандидат uniq_qc не найден")
    try:
        size = media.stat().st_size
    except OSError as ex:
        raise _Rejected(f"кандидат uniq_qc не читается: {ex}") from ex
    if size <= 0:
        raise _Rejected("кандидат uniq_qc пуст")
    try:
        actual = _sha256_file(media)
    except OSError as ex:
        raise _Rejected(f"кандидат uniq_qc не читается: {ex}") from ex
    if actual != expected:
        raise _Rejected("copy_sha256 не совпадает с медиа")


def _similarity(raw: object) -> float:
    """Read one finite similarity value from the closed range ``[0, 1]``."""
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise _RetryFailure("content-id: similarity должен быть числом")
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise _RetryFailure("content-id: similarity должен быть в диапазоне 0..1")
    return value


def _validate_verdict(data: Any) -> _Verdict:
    """Validate the strict JSON contract of one Content ID response."""
    if not isinstance(data, Mapping):
        raise _RetryFailure("content-id вернул не объект JSON")
    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise _RetryFailure(f"несовместимая schema_version content-id: {version!r}")
    available = data.get("available")
    checked = data.get("checked")
    if type(available) is not bool or type(checked) is not bool:
        raise _RetryFailure("content-id: available и checked должны быть булевыми")
    if available != checked:
        raise _RetryFailure(
            f"content-id: несовместимая пара available/checked ({available}/{checked})"
        )
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise _RetryFailure("content-id: reason должен быть строкой или null")
    if not checked:
        if data.get("similarity") is not None:
            raise _RetryFailure("content-id: similarity без проверки должен быть null")
        if reason is None or not reason.strip():
            raise _RetryFailure("content-id: без проверки нужна непустая причина")
        return _Verdict(False, False, None, reason)
    return _Verdict(True, True, _similarity(data.get("similarity")), reason)


def _run_content_id(config: _UniqQcConfig, source: Path, media: Path) -> _Verdict:
    """Run one Content ID check without a shell and validate its answer."""
    argv = [
        config.content_id_bin,
        "check",
        "--original",
        str(source),
        "--candidate",
        str(media),
        "--json",
    ]
    try:
        process = subprocess.run(
            argv,
            capture_output=True,
            timeout=config.timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as ex:
        raise _RetryFailure(f"content-id не уложился в {config.timeout_s:g} с") from ex
    except OSError as ex:
        raise _RetryFailure(f"content-id не запустился: {ex}") from ex
    if process.returncode != 0:
        output = process.stderr or process.stdout or b""
        detail = output.decode("utf-8", errors="replace").strip()[-_MAX_OUTPUT:]
        raise _RetryFailure(
            f"content-id завершился с кодом {process.returncode}: {detail or 'нет вывода'}"
        )
    try:
        data: Any = json.loads(process.stdout or b"")
    except (UnicodeDecodeError, ValueError) as ex:
        raise _RetryFailure(f"content-id вернул не JSON: {ex}") from ex
    return _validate_verdict(data)


def _gate(config: _UniqQcConfig, verdict: _Verdict) -> dict[str, Any]:
    """Apply the fail-closed Content ID decision to one validated verdict."""
    payload = verdict.payload(config.max_similarity)
    if not verdict.checked:
        if not config.allow_unchecked:
            raise _Rejected(f"Content ID не проверил копию: {verdict.reason}")
        return payload
    if verdict.similarity is not None and verdict.similarity > config.max_similarity:
        raise _Rejected(f"similarity {verdict.similarity:g} выше порога {config.max_similarity:g}")
    return payload


def _input_path(item: CubeItem, label: str, context: CubeContext) -> Path:
    """Resolve one mandatory item path or fail the whole batch."""
    try:
        return resolve_input_path(item.inputs.get(label), context, label=label)
    except InputPathError as ex:
        raise CubePermanentError(f"{label} uniq_qc: {ex}") from ex


def _metadata(item: CubeItem) -> Mapping[str, Any]:
    """Return the mandatory provenance mapping of one item."""
    raw = item.inputs.get("metadata")
    if not isinstance(raw, Mapping):
        raise CubePermanentError("вход metadata uniq_qc должен быть словарём")
    return raw


def _outputs(
    media: Path,
    source: Path,
    metadata: Mapping[str, Any],
    content_id: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the outputs of an accepted candidate."""
    payload = dict(metadata)
    payload["qc_passed"] = True
    payload["status"] = "completed"
    payload["content_id"] = dict(content_id)
    payload["qc"] = {
        "engine": metadata.get("qc"),
        "hashes": True,
        "content_id": dict(content_id),
    }
    return {"media": str(media), "source": str(source), "metadata": payload}


class UniqQcCube:
    """Local acceptance cube of one rendered uniqueization copy."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the local uniq_qc cube."""
        return _UNIQ_QC_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config, then check every candidate item."""
        validate_unique_items(items)
        parsed = _parse_config(config, context)
        return CubeResult(outcomes=tuple(self._item(item, parsed, context) for item in items))

    def _item(
        self,
        item: CubeItem,
        config: _UniqQcConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Accept or reject one candidate without repeating the engine QC."""
        media = _input_path(item, "media", context)
        source = _input_path(item, "source", context)
        result_path = _input_path(item, "result", context)
        metadata = _metadata(item)
        try:
            result = _read_result(result_path)
            _completed(result)
            _checked_metadata(metadata, result)
            _checked_source(source, _normalized_sha256(metadata.get("source_sha256")) or "")
            _checked_media(media, _normalized_sha256(metadata.get("copy_sha256")) or "")
            content_id = _gate(config, _run_content_id(config, source, media))
        except _Rejected as ex:
            return _outcome(item, CubeOutcomeStatus.REJECTED, reason=str(ex))
        except _RetryFailure as ex:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=str(ex))
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_outputs(media, source, metadata, content_id),
        )


__all__ = ["UniqQcCube"]
