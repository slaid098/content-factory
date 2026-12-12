"""Thin adapter of the external ``video-uniq-engine`` command line.

CF builds the arguments, runs the executable and validates the result file. It
never imports the engine package and never passes effects, seeds, ranges or
FFmpeg options: those belong to the engine recipe.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from content_factory.exceptions.generator import UniqPermanentError, UniqRetryableError
from content_factory.schemas.generator.uniq import (
    UniqResult,
    UniqStatus,
    qc_passed,
    sha256_text,
    supports_schema_version,
)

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
_PERMANENT_MARKERS = (
    "unknown profile",
    "unknown_profile",
    "invalid job",
    "invalid_job",
    "invalid recipe",
    "invalid_recipe",
    "unknown effect",
    "unknown_effect",
    "unsupported schema",
    "incompatible schema",
)


@dataclass(frozen=True, slots=True)
class RenderedCopy:
    """Validated MP4 and its result document inside one attempt directory."""

    output: Path
    result: Path
    model: UniqResult
    raw_result: bytes
    sha256: str
    size: int


def run_engine(
    executable: str,
    *,
    input_path: Path,
    output_path: Path,
    result_path: Path,
    profile: str,
    copy_index: int,
    attempt: int,
    timeout: int,
    cwd: Path,
) -> subprocess.CompletedProcess[bytes]:
    """Run one render command with an argv list and no shell.

    Args:
        executable: Engine executable from ``GENERATOR_UNIQ_EXECUTABLE``.
        input_path: Absolute profile source passed as ``--input``.
        output_path: Absolute MP4 the engine must write.
        result_path: Absolute JSON result the engine must write.
        profile: Profile identifier passed as ``--profile``.
        copy_index: One-based logical copy index.
        attempt: One-based attempt of this copy.
        timeout: Hard limit of the subprocess in seconds.
        cwd: Working directory of the engine process.

    Returns:
        The finished process with captured stdout and stderr.

    Raises:
        UniqRetryableError: The executable is missing, timed out or could not
            be started.
    """
    argv = [
        executable,
        "render",
        "--input",
        str(input_path),
        "--output",
        str(output_path),
        "--profile",
        profile,
        "--copy-index",
        str(copy_index),
        "--attempt",
        str(attempt),
        "--result",
        str(result_path),
    ]
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            timeout=timeout,
            cwd=str(cwd),
        )
    except subprocess.TimeoutExpired as ex:
        raise UniqRetryableError(f"движок uniq не уложился в {timeout} с") from ex
    except FileNotFoundError as ex:
        raise UniqRetryableError(f"движок uniq недоступен: {executable}") from ex
    except OSError as ex:
        raise UniqRetryableError(f"движок uniq не запустился: {ex}") from ex


def read_result(path: Path) -> tuple[UniqResult, bytes]:
    """Read and validate one engine result document.

    Args:
        path: Result JSON written by the engine.

    Returns:
        Parsed contract and its raw bytes.

    Raises:
        UniqPermanentError: The result declares an incompatible schema.
        UniqRetryableError: The file is missing, malformed or does not match
            the contract.
    """
    try:
        raw = path.read_bytes()
    except OSError as ex:
        raise UniqRetryableError(f"движок uniq не записал result: {ex}") from ex
    try:
        data: Any = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as ex:
        raise UniqRetryableError(f"result движка uniq не JSON: {ex}") from ex
    if not isinstance(data, dict):
        raise UniqRetryableError("result движка uniq не объект JSON")
    version = data.get("schema_version")
    if version is not None and not supports_schema_version(version):
        raise UniqPermanentError(f"несовместимая schema_version result: {version!r}")
    try:
        model = UniqResult.model_validate(data)
    except ValidationError as ex:
        raise UniqRetryableError(f"result движка uniq не соответствует контракту: {ex}") from ex
    return model, raw


def validate_completed(model: UniqResult, output: Path) -> tuple[str, int]:
    """Validate a completed result against its MP4.

    Args:
        model: Parsed result with ``status=completed``.
        output: MP4 written by the engine.

    Returns:
        SHA-256 and size of the validated file.

    Raises:
        UniqRetryableError: QC did not pass, the file is missing or empty, or
            its hash differs from the declared one.
    """
    if model.status is not UniqStatus.COMPLETED:
        raise classify_status(model)
    if not qc_passed(model):
        raise UniqRetryableError("QC движка uniq не пройден")
    try:
        if not output.is_file():
            raise UniqRetryableError("движок uniq не создал MP4")
        size = output.stat().st_size
    except OSError as ex:
        raise UniqRetryableError(f"движок uniq не создал MP4: {ex}") from ex
    if size <= 0:
        raise UniqRetryableError("движок uniq создал пустой MP4")
    digest = sha256_file(output)
    expected = sha256_text(model.output_sha256)
    if expected is None or digest != expected:
        raise UniqRetryableError("output_sha256 не совпадает с MP4")
    return digest, size


def classify_status(model: UniqResult) -> Exception:
    """Build the retryable or permanent error of a non-completed result."""
    if model.status is UniqStatus.QC_FAILED:
        return UniqRetryableError("QC движка uniq не пройден")
    error = (model.error or "движок uniq вернул failed без error").strip()
    if _is_permanent(model, error):
        return UniqPermanentError(error)
    return UniqRetryableError(error)


def sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def failure_text(process: subprocess.CompletedProcess[bytes]) -> str:
    """Return a short, log-safe description of a failed process."""
    stderr = process.stderr.decode("utf-8", errors="replace").strip()
    stdout = process.stdout.decode("utf-8", errors="replace").strip()
    detail = stderr or stdout or "нет вывода"
    return f"exit={process.returncode}: {detail[-500:]}"


def _is_permanent(model: UniqResult, error: str) -> bool:
    """Return whether a failed result names a permanent engine problem."""
    code = ""
    if model.model_extra:
        raw_code = model.model_extra.get("error_code")
        code = str(raw_code).strip().lower() if raw_code is not None else ""
    if code in _PERMANENT_CODES:
        return True
    text = error.lower()
    return any(marker in text for marker in _PERMANENT_MARKERS)


__all__ = [
    "RenderedCopy",
    "classify_status",
    "failure_text",
    "read_result",
    "run_engine",
    "sha256_file",
    "validate_completed",
]
