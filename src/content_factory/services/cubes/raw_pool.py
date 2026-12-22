"""Local ``stash`` cube: copy supplier media into the separate raw pool."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.db import raw_pool as raw_pool_db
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
from content_factory.services.cubes._raw_pool_common import (
    _atomic_copy,
    _connection_and_now,
    _extension,
    _parse_id,
    _parse_type,
    _pool_path,
    _source_media_file,
    _validate_variant_id,
)
from content_factory.services.cubes.claim import ClaimCube
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import run_local_batch

_STASH_PASSPORT = CubePassport(
    name="stash",
    work_type=WorkType.LOCAL,
    description="Положить сырьё поставщика в отдельный сырой пул.",
)


@dataclass(frozen=True, slots=True)
class _StashConfig:
    """Validated ``stash`` cube config."""

    supplier_id: str
    content_type: str
    meta: dict[str, Any]


def _parse_stash_config(raw: Mapping[str, Any]) -> _StashConfig:
    """Parse and validate ``stash`` config."""
    unknown = sorted(str(key) for key in raw if key not in {"supplier_id", "type", "meta"})
    if unknown:
        raise CubePermanentError(f"config.stash: неизвестные ключи {', '.join(unknown)}")
    supplier_id = _parse_id(raw.get("supplier_id"), "config.supplier_id")
    content_type = _parse_type(raw.get("type"), "config.type")
    meta_raw = raw.get("meta", {})
    if not isinstance(meta_raw, Mapping):
        raise CubePermanentError("config.meta должен быть mapping")
    meta = {str(key): value for key, value in meta_raw.items()}
    try:
        json.dumps(meta, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as ex:
        raise CubePermanentError(f"config.meta не сериализуется в JSON: {ex}") from ex
    return _StashConfig(supplier_id=supplier_id, content_type=content_type, meta=meta)


def _stash_outputs(item: raw_pool_db.RawItem, data_dir: Path) -> dict[str, Any]:
    """Build stash outputs from a stored raw item."""
    media = (data_dir / item.path).resolve()
    return {
        "raw_id": item.raw_id,
        "supplier_id": item.supplier_id,
        "variant_id": item.variant_id,
        "type": item.content_type,
        "path": item.path,
        "media": str(media),
    }


def _write_file(source: Path, target: Path, what: str) -> str | None:
    """Atomically write the pool file, returning a retry reason on OSError."""
    try:
        _atomic_copy(source, target)
    except OSError as ex:
        return f"не удалось {what}: {ex}"
    return None


class StashCube:
    """Local cube that copies supplier media into the raw pool."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the stash cube."""
        return _STASH_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and stash every item into ``data_dir/raw``."""
        return run_local_batch(items, config, _parse_stash_config, self._stash_item, context)

    def _stash_item(
        self,
        item: CubeItem,
        config: _StashConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Stash one supplier file and return its raw pool identity."""
        if context.data_dir is None:
            raise CubePermanentError("кубик требует context.data_dir")
        variant_id = _validate_variant_id(context)
        source = _source_media_file(item, context)
        raw_id = hashlib.sha256(
            f"{config.supplier_id}:{variant_id}:{item.key}".encode()
        ).hexdigest()
        relative = f"raw/{config.supplier_id}/{variant_id}/{raw_id}{_extension(source)}"
        connection, now = _connection_and_now(context)
        existing = raw_pool_db.get_raw_item(connection, raw_id)
        if existing is not None:
            return self._existing_item(item, existing, source, context)
        target = _pool_path(context, relative)
        error = _write_file(source, target, "записать файл сырья")
        if error is not None:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=error)
        return self._persist_item(
            item,
            connection=connection,
            config=config,
            variant_id=variant_id,
            raw_id=raw_id,
            relative=relative,
            now=now,
            context=context,
        )

    def _existing_item(
        self,
        item: CubeItem,
        existing: raw_pool_db.RawItem,
        source: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Return an existing raw item, restoring its missing pool file."""
        target = _pool_path(context, existing.path)
        if not target.is_file() or target.stat().st_size <= 0:
            error = _write_file(source, target, "восстановить файл сырья")
            if error is not None:
                return _outcome(item, CubeOutcomeStatus.RETRY, reason=error)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_stash_outputs(existing, context.data_dir),
        )

    def _persist_item(
        self,
        item: CubeItem,
        *,
        connection: Any,
        config: _StashConfig,
        variant_id: str,
        raw_id: str,
        relative: str,
        now: Any,
        context: CubeContext,
    ) -> CubeOutcome:
        """Insert the raw item row and commit the stash transaction."""
        try:
            stored = raw_pool_db.insert_raw_item(
                connection,
                raw_id=raw_id,
                supplier_id=config.supplier_id,
                variant_id=variant_id,
                content_type=config.content_type,
                path=relative,
                meta=config.meta,
                now=now,
            )
            connection.commit()
        except Exception as ex:  # noqa: BLE001 - DB errors stay retryable
            connection.rollback()
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"не удалось сохранить сырьё в БД: {ex}",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_stash_outputs(stored, context.data_dir),
        )


__all__ = ["ClaimCube", "StashCube"]
