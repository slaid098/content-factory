"""Local sidecar cube: writes a validated JSON sidecar next to media."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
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
from content_factory.schemas.cubes.sidecar import SidecarCubeConfig
from content_factory.services.cubes._local import (
    InputPathError,
    atomic_replace,
    resolve_input_path,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import _is_json_value, run_local_batch

_FILE_MODE = 0o644
_CONFIG_KEYS = frozenset({"fields"})


def _parse_config(config: Mapping[str, Any]) -> SidecarCubeConfig:
    """Validate optional extra sidecar fields before processing items."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика sidecar должен быть словарём")
    unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config кубика sidecar: неизвестные ключи {', '.join(unknown)}")
    raw_fields = config.get("fields", {})
    if not isinstance(raw_fields, Mapping):
        raise CubePermanentError("config.fields кубика sidecar должен быть словарём")
    if any(not isinstance(key, str) or not key.strip() for key in raw_fields):
        raise CubePermanentError("ключи config.fields должны быть непустыми строками")
    if not _is_json_value(dict(raw_fields)):
        raise CubePermanentError("config.fields должен содержать только JSON-значения")
    return SidecarCubeConfig(fields=dict(raw_fields))


def _json_object(raw: Mapping[str, Any], label: str) -> dict[str, Any]:
    """Copy a mapping after proving it is a JSON-compatible object.

    Raises:
        ValueError: Keys are not strings or a value is not JSON-serializable.
    """
    for key in raw:
        if not isinstance(key, str):
            raise ValueError(f"{label}: ключи должны быть строками")
    payload = dict(raw)
    if not _is_json_value(payload):
        raise ValueError(f"{label} содержит несериализуемое значение")
    return payload


def _payload_from_inputs(item: CubeItem, config: SidecarCubeConfig) -> dict[str, Any]:
    """Build the payload from inputs/config when ``payload`` is absent."""
    raw_payload = item.inputs.get("payload")
    if raw_payload is not None:
        if not isinstance(raw_payload, Mapping):
            raise ValueError("payload должен быть JSON-объектом")
        payload = _json_object(raw_payload, "payload")
        return {**config.fields, **payload}
    fields = {key: value for key, value in item.inputs.items() if key != "media"}
    merged = {**config.fields, **fields}
    return _json_object(merged, "поля входа")


def _validate_payload(payload: Mapping[str, Any]) -> None:
    """Validate the common video/photo sidecar schema."""
    kind = payload.get("type")
    if kind not in {"video", "photo"}:
        raise ValueError("обязательное поле type должно быть video или photo")
    language = payload.get("language")
    if not isinstance(language, str) or not language.strip():
        raise ValueError("обязательное поле language должно быть непустой строкой")
    if "meta" in payload:
        meta = payload.get("meta")
        if not isinstance(meta, Mapping) or not _is_json_value(meta):
            raise ValueError("поле meta должно быть JSON-объектом")
    if kind == "photo":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("для sidecar типа photo обязателен непустой text")


_PASSPORT = CubePassport(
    name="sidecar",
    work_type=WorkType.LOCAL,
    description="Атомарная запись JSON-сайдкара рядом с медиа.",
)


class SidecarCube:
    """Local cube that writes ``<stem>.json`` next to each media file."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the local sidecar cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config, then write one sidecar per item."""
        return run_local_batch(items, config, _parse_config, self._write_item, context)

    def _write_item(
        self,
        item: CubeItem,
        config: SidecarCubeConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Validate one payload and write its sidecar atomically."""
        try:
            media = resolve_input_path(item.inputs.get("media"), context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        if not media.is_file():
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="файл медиа не найден")
        if not media.suffix:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="у медиа нет расширения")
        if media.suffix.lower() == ".json":
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="медиа не может иметь расширение .json",
            )
        try:
            payload = _payload_from_inputs(item, config)
            _validate_payload(payload)
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        sidecar = media.with_suffix(".json")
        if sidecar == media:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="путь sidecar совпадает с путём медиа",
            )

        def write_temp(temp: Path) -> None:
            temp.write_bytes(encoded)

        try:
            atomic_replace(
                sidecar,
                write_temp,
                mode=_FILE_MODE,
                create_parents=False,
            )
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason=f"не удалось записать sidecar: {type(ex).__name__}",
            )
        return _outcome(item, CubeOutcomeStatus.OK, outputs={"sidecar": str(sidecar)})


__all__ = ["SidecarCube"]
