"""Shared destination helpers of the local cube family.

Only pure path and artifact helpers live here. Server and ComfyUI plumbing is
gone with the legacy supplier cubes; the Vast and ComfyUI clients stay in
:mod:`content_factory.services.generator`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_MAX_SEGMENT_BYTES = 255


class _ArtifactError(ValueError):
    """A file reference or destination path violates the safety contract."""


@dataclass(frozen=True, slots=True)
class _Artifact:
    """Validated reference to one output file."""

    filename: str
    subfolder: str
    type: str

    def as_dict(self) -> dict[str, str]:
        """Return the public output reference mapping."""
        return {
            "filename": self.filename,
            "subfolder": self.subfolder,
            "type": self.type,
        }


def _require_text(value: object, label: str) -> str:
    """Return a non-empty string value or raise an artifact error."""
    if not isinstance(value, str) or not value.strip():
        raise _ArtifactError(f"{label} должен быть непустой строкой")
    if "\x00" in value:
        raise _ArtifactError(f"{label} содержит NUL")
    return value


def _validate_relative_path(raw: object, label: str, *, allow_empty: bool = False) -> str:
    """Validate one relative POSIX path inside a work directory."""
    if not isinstance(raw, str):
        raise _ArtifactError(f"{label} должен быть строкой")
    if allow_empty and raw == "":
        return raw
    if not raw.strip():
        raise _ArtifactError(f"{label} не может быть пустым")
    if "\x00" in raw:
        raise _ArtifactError(f"{label} содержит NUL")
    if "\\" in raw:
        raise _ArtifactError(f"{label} не может содержать обратный слэш")
    if raw.startswith("/") or Path(raw).is_absolute():
        raise _ArtifactError(f"{label} не может быть абсолютным путём")
    segments = raw.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise _ArtifactError(f"{label} содержит недопустимый сегмент {segment!r}")
        if len(segment.encode("utf-8")) > _MAX_SEGMENT_BYTES:
            raise _ArtifactError(f"{label} содержит слишком длинное имя сегмента")
    return raw


def validate_destination(raw: object) -> str:
    """Validate a configured destination path relative to ``work_dir``."""
    return _validate_relative_path(raw, "путь назначения")


def validate_filename(raw: object) -> str:
    """Validate one output filename as a safe basename."""
    filename = _require_text(raw, "filename")
    if "/" in filename or "\\" in filename:
        raise _ArtifactError("filename не может содержать разделители пути")
    if filename in (".", ".."):
        raise _ArtifactError("filename не может быть . или ..")
    if len(filename.encode("utf-8")) > _MAX_SEGMENT_BYTES:
        raise _ArtifactError("filename слишком длинный")
    return filename


def validate_subfolder(raw: object) -> str:
    """Validate one output subfolder as a safe relative path."""
    return _validate_relative_path(raw, "subfolder", allow_empty=True)


def parse_artifact(
    raw: object,
    *,
    require_output: bool = True,
    allow_defaults: bool = False,
) -> _Artifact:
    """Validate the ``{filename, subfolder, type}`` structure of an output."""
    if not isinstance(raw, Mapping):
        raise _ArtifactError("ссылка на выход должна быть словарём")
    required = ("filename", "subfolder", "type")
    if "filename" not in raw or (not allow_defaults and any(key not in raw for key in required)):
        raise _ArtifactError("ссылка на выход должна содержать filename, subfolder и type")
    filename = validate_filename(raw.get("filename"))
    raw_subfolder = raw.get("subfolder", "")
    if raw_subfolder is None and allow_defaults:
        raw_subfolder = ""
    subfolder = validate_subfolder(raw_subfolder)
    folder_type = raw.get("type", "output" if allow_defaults else None)
    if folder_type is None and allow_defaults:
        folder_type = "output"
    if not isinstance(folder_type, str) or not folder_type.strip():
        raise _ArtifactError("type выхода должен быть непустой строкой")
    if require_output and folder_type != "output":
        raise _ArtifactError("разрешены только выходы с type=output")
    return _Artifact(filename=filename, subfolder=subfolder, type=folder_type)


def resolve_destination(work_dir: Path, relative: str) -> Path:
    """Resolve one relative destination and prove it stays inside *work_dir*."""
    try:
        root = work_dir.resolve(strict=False)
        candidate = (root / relative).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise _ArtifactError(f"не удалось разрешить путь назначения {relative!r}: {ex}") from ex
    if candidate == root or not candidate.is_relative_to(root):
        raise _ArtifactError(f"путь назначения выходит за work_dir: {relative!r}")
    return candidate


def parse_output_destination(
    value: object, suffix: str, label: str = "config.output"
) -> str | None:
    """Validate an optional safe relative destination with the required suffix."""
    if value is None:
        return None
    try:
        relative = validate_destination(value)
    except _ArtifactError as ex:
        raise _ArtifactError(f"{label}: {ex}") from ex
    if Path(relative).suffix.lower() != suffix:
        raise _ArtifactError(f"{label} должен иметь расширение {suffix}")
    return relative


def resolve_work_destination(work_dir: Path, relative: str) -> Path:
    """Resolve a destination inside *work_dir* and reject symlink components."""
    target = resolve_destination(work_dir, relative)
    current = work_dir.resolve(strict=False)
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise _ArtifactError(f"путь назначения не должен быть symlink: {relative}")
    return target


__all__ = [
    "_Artifact",
    "_ArtifactError",
    "parse_artifact",
    "parse_output_destination",
    "resolve_destination",
    "resolve_work_destination",
    "validate_destination",
    "validate_filename",
    "validate_subfolder",
]
