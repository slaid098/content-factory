"""Thin client of the external ``content-id`` command line.

CF never imports the Content ID engine and never invents a similarity value:
the CLI receives the two absolute paths as an argv list without a shell and
returns one strict JSON document. Any missing executable, timeout, non-zero
exit, malformed JSON or contract violation is a retryable error; a response
can never accept a copy by accident.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.exceptions.generator import UniqRetryableError

CONTENT_ID_CHECKED = "checked"
CONTENT_ID_NOT_CHECKED = "not_checked"
CONTENT_ID_REJECTED = "rejected"
CONTENT_ID_ERROR = "error"

_SCHEMA_VERSION = 1
_OUTPUT_LIMIT = 500


@dataclass(frozen=True, slots=True)
class ContentIdVerdict:
    """Validated verdict of one Content ID check."""

    available: bool
    checked: bool
    similarity: float | None
    reason: str | None


def check_content_id(
    executable: str,
    *,
    original: Path,
    candidate: Path,
    timeout: int,
    cwd: Path | None = None,
) -> ContentIdVerdict:
    """Run ``content-id check`` for one pair of files and validate its JSON.

    Args:
        executable: Client executable from ``GENERATOR_CONTENT_ID_EXECUTABLE``.
        original: Source file compared as the original.
        candidate: Copy file compared as the candidate.
        timeout: Hard limit of the subprocess in seconds.
        cwd: Optional working directory of the process.

    Returns:
        The validated verdict. A stub engine returns ``available=False`` and
        ``checked=False`` with ``similarity=None`` and a reason.

    Raises:
        UniqRetryableError: The executable is missing, the process timed out or
            failed, or the response violates the contract.
    """
    resolved = shutil.which(executable)
    if resolved is None:
        raise UniqRetryableError(f"content-id недоступен: {executable}")
    original_text = _path_text(original, "original")
    candidate_text = _path_text(candidate, "candidate")
    argv = [
        resolved,
        "check",
        "--original",
        original_text,
        "--candidate",
        candidate_text,
        "--json",
    ]
    try:
        process = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            timeout=timeout,
            cwd=None if cwd is None else str(cwd),
        )
    except subprocess.TimeoutExpired as ex:
        raise UniqRetryableError(f"content-id не уложился в {timeout} с") from ex
    except FileNotFoundError as ex:
        raise UniqRetryableError(f"content-id недоступен: {executable}") from ex
    except OSError as ex:
        raise UniqRetryableError(f"content-id не запустился: {ex}") from ex
    if process.returncode != 0:
        detail = _output(process)
        raise UniqRetryableError(
            f"content-id завершился с кодом {process.returncode}: {detail or 'нет вывода'}"
        )
    try:
        data: Any = json.loads(process.stdout or b"")
    except (UnicodeDecodeError, ValueError) as ex:
        raise UniqRetryableError(f"content-id вернул не JSON: {ex}") from ex
    return validate_verdict(data)


def validate_verdict(data: Any) -> ContentIdVerdict:
    """Validate the strict JSON contract of one Content ID response.

    Raises:
        UniqRetryableError: The document is not an object, has another schema
            version, non-boolean flags, an inconsistent availability pair, or a
            similarity outside the closed range ``[0, 1]``.
    """
    if not isinstance(data, dict):
        raise UniqRetryableError("content-id вернул не объект JSON")
    version = data.get("schema_version")
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise UniqRetryableError(f"несовместимая schema_version content-id: {version!r}")
    available = data.get("available")
    checked = data.get("checked")
    if type(available) is not bool or type(checked) is not bool:
        raise UniqRetryableError("content-id: available и checked должны быть булевыми")
    if available != checked:
        raise UniqRetryableError(
            f"content-id: несовместимая пара available/checked ({available}/{checked})"
        )
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise UniqRetryableError("content-id: reason должен быть строкой или null")
    similarity = data.get("similarity")
    if checked:
        if isinstance(similarity, bool) or not isinstance(similarity, (int, float)):
            raise UniqRetryableError("content-id: similarity должен быть числом 0..1")
        number = float(similarity)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise UniqRetryableError("content-id: similarity вне диапазона 0..1")
        return ContentIdVerdict(True, True, number, reason)
    if similarity is not None:
        raise UniqRetryableError("content-id: при checked=false similarity должен быть null")
    if not reason or not reason.strip():
        raise UniqRetryableError("content-id: при checked=false нужна причина")
    return ContentIdVerdict(False, False, None, reason.strip())


def _path_text(path: Path, label: str) -> str:
    """Return one validated absolute path argument without NUL bytes.

    The CLI runs with its own working directory, so a relative stored path
    must be resolved against the service process before it becomes argv.

    Raises:
        UniqRetryableError: The path is empty or contains a NUL byte.
    """
    text = str(path)
    if not text.strip() or "\x00" in text:
        raise UniqRetryableError(f"content-id: недопустимый путь {label}")
    return str(path.resolve())


def _output(process: subprocess.CompletedProcess[bytes]) -> str:
    """Return a short, log-safe output of a failed content-id process."""
    text = (process.stderr or process.stdout or b"").decode("utf-8", errors="replace").strip()
    return text[-_OUTPUT_LIMIT:]


__all__ = [
    "CONTENT_ID_CHECKED",
    "CONTENT_ID_ERROR",
    "CONTENT_ID_NOT_CHECKED",
    "CONTENT_ID_REJECTED",
    "ContentIdVerdict",
    "check_content_id",
    "validate_verdict",
]
