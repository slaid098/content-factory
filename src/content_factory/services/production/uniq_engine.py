"""Thin adapter of the external ``video-uniq-engine`` command line.

CF builds the arguments, runs the executable and validates the result file. It
never imports the engine package and never passes effects, seeds, ranges or
FFmpeg options: those belong to the engine recipe.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from content_factory.exceptions.generator import UniqPermanentError, UniqRetryableError
from content_factory.schemas.generator.uniq import (
    PreflightResult,
    UniqResult,
    UniqStatus,
    error_code,
    error_text,
    qc_passed,
    sha256_text,
    supports_schema_version,
)
from content_factory.services.production.uniq_content_id import (
    CONTENT_ID_CHECKED,
    CONTENT_ID_ERROR,
    CONTENT_ID_NOT_CHECKED,
    CONTENT_ID_REJECTED,
    ContentIdVerdict,
    check_content_id,
    validate_verdict,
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
    "несовместим",
)
_REQUIRED_RENDER_FLAGS = (
    "--input",
    "--output",
    "--profile",
    "--copy-index",
    "--attempt",
    "--result",
)
_PREFLIGHT_TIMEOUT = 30
_PREFLIGHT_OUTPUT_LIMIT = 800
_PROFILES_COMMAND = "profiles"


def preflight(
    executable: str,
    *,
    engine_profiles: Sequence[str] = (),
    timeout: int = _PREFLIGHT_TIMEOUT,
    cwd: Path | None = None,
) -> PreflightResult:
    """Check that the engine can run the CF render contract.

    The check is deliberately cheap: it asks the engine for the help of its
    ``render`` command and verifies the required flags. An old
    ``--job/--result`` CLI is therefore rejected before a single item is
    claimed. When the engine also supports the optional ``profiles --json``
    command, every requested engine profile is verified as known; an engine
    without that command keeps the render contract as the source of truth.

    Args:
        executable: Engine executable from ``GENERATOR_UNIQ_EXECUTABLE``.
        engine_profiles: ``engine_profile`` ids of the uniq profiles that the
            run is going to use, never CF profile ids.
        timeout: Hard limit of each probe process in seconds.
        cwd: Working directory of the probes, or the process directory.

    Returns:
        ``ok`` and, for an incompatible engine, a short reason safe for logs.
    """
    resolved = shutil.which(executable)
    if resolved is None:
        return PreflightResult(False, f"движок uniq недоступен: {executable}")
    try:
        process = subprocess.run(
            [resolved, "render", "--help"],
            check=False,
            capture_output=True,
            timeout=timeout,
            cwd=None if cwd is None else str(cwd),
        )
    except subprocess.TimeoutExpired:
        return PreflightResult(False, f"движок uniq не ответил на preflight за {timeout} с")
    except OSError as ex:
        return PreflightResult(False, f"движок uniq не запустился: {ex}")
    output = _output(process)
    if process.returncode != 0:
        return PreflightResult(
            False,
            f"движок uniq не поддерживает контракт CF: render --help завершился "
            f"с кодом {process.returncode}: {output or 'нет вывода'}",
        )
    missing = [flag for flag in _REQUIRED_RENDER_FLAGS if flag not in output]
    if missing:
        return PreflightResult(
            False,
            f"движок uniq поддерживает несовместимый CLI: нет флагов {', '.join(missing)}",
        )
    unknown = _unknown_profiles(resolved, engine_profiles, timeout=timeout, cwd=cwd)
    if unknown is not None:
        return PreflightResult(False, unknown)
    return PreflightResult(True, None)


def is_incompatibility(text: str) -> bool:
    """Return whether *text* names a permanent engine/contract problem."""
    lowered = text.lower()
    return any(marker in lowered for marker in _PERMANENT_MARKERS) or (
        "движок uniq" in lowered and "неподдерж" in lowered
    )


def _unknown_profiles(
    executable: str,
    engine_profiles: Sequence[str],
    *,
    timeout: int,
    cwd: Path | None,
) -> str | None:
    """Return a reason when the optional profile list misses a profile."""
    if not engine_profiles:
        return None
    try:
        process = subprocess.run(
            [executable, _PROFILES_COMMAND, "--json"],
            check=False,
            capture_output=True,
            timeout=timeout,
            cwd=None if cwd is None else str(cwd),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if process.returncode != 0:
        return None
    try:
        data = json.loads(process.stdout or b"null")
    except (UnicodeDecodeError, ValueError):
        return None
    known = _profile_ids(data)
    if known is None:
        return None
    missing = [profile for profile in engine_profiles if profile not in known]
    if not missing:
        return None
    return f"движок uniq не знает profile: {', '.join(missing)}"


def _profile_ids(data: Any) -> set[str] | None:
    """Extract engine profile ids from the optional ``profiles`` document.

    The engine contract is ``{"profiles": [{"id": "...", ...}]}``; a plain
    list of ids stays accepted so a minimal manifest can still be checked.
    """
    if isinstance(data, dict):
        data = data.get("profiles", data.get("items"))
    if not isinstance(data, list):
        return None
    ids: set[str] = set()
    for item in data:
        if isinstance(item, str):
            ids.add(item)
            continue
        if not isinstance(item, dict):
            continue
        value = item.get("id")
        if isinstance(value, str):
            ids.add(value)
    return ids


def _output(process: subprocess.CompletedProcess[bytes]) -> str:
    """Return a short, log-safe text of a probe process."""
    text = (process.stdout or process.stderr).decode("utf-8", errors="replace").strip()
    return text[-_PREFLIGHT_OUTPUT_LIMIT:]


def run_engine(
    executable: str,
    *,
    input_path: Path,
    output_path: Path,
    result_path: Path,
    engine_profile: str,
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
        engine_profile: ``engine_profile`` of the uniq profile passed as
            ``--profile``; a CF profile id never reaches the engine.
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
        engine_profile,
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
    """Build the retryable or permanent error of a non-completed result.

    Both result schemas end here: a v1 string and a v2 ``{code, message}``
    object are normalized before the permanent-code check, so an error object
    cannot turn a permanent failure into a retry.
    """
    if model.status is UniqStatus.QC_FAILED:
        return UniqRetryableError("QC движка uniq не пройден")
    error = error_text(model) or "движок uniq вернул failed без error"
    if _is_permanent(model):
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


def _is_permanent(model: UniqResult) -> bool:
    """Return whether a failed result names a permanent engine problem."""
    if error_code(model) in _PERMANENT_CODES:
        return True
    text = error_text(model).lower()
    return any(marker in text for marker in _PERMANENT_MARKERS)


__all__ = [
    "CONTENT_ID_CHECKED",
    "CONTENT_ID_ERROR",
    "CONTENT_ID_NOT_CHECKED",
    "CONTENT_ID_REJECTED",
    "ContentIdVerdict",
    "PreflightResult",
    "check_content_id",
    "classify_status",
    "failure_text",
    "is_incompatibility",
    "preflight",
    "read_result",
    "run_engine",
    "sha256_file",
    "validate_completed",
    "validate_verdict",
]
