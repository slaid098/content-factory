"""Local cubes for the raw supplier pool: ``stash`` and ``claim``.

``stash`` copies a validated supplier file into ``data_dir/raw`` and records
it in ``raw_items``. ``claim`` atomically binds the oldest unclaimed raw item
to one profile variant item and checkpoints the binding in durable state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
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
from content_factory.services.cubes._local import InputPathError, resolve_input_path
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.state import checkpoint, load_state
from content_factory.services.cubes.validation import run_local_batch

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SAFE_VARIANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TYPES = frozenset({"video", "photo"})

_STASH_PASSPORT = CubePassport(
    name="stash",
    work_type=WorkType.LOCAL,
    description="Положить сырьё поставщика в отдельный сырой пул.",
)

_CLAIM_PASSPORT = CubePassport(
    name="claim",
    work_type=WorkType.LOCAL,
    description="Идемпотентно забрать сырьё поставщика профилем из сырого пула.",
)


@dataclass(frozen=True, slots=True)
class StashConfig:
    """Validated ``stash`` cube config."""

    supplier_id: str
    content_type: str
    meta: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ClaimConfig:
    """Validated ``claim`` cube config."""

    supplier: str
    variant: str | None


def _parse_id(value: Any, label: str) -> str:
    """Validate a supplier or supplier-variant identifier template."""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise CubePermanentError(f"{label} должен соответствовать [a-z0-9][a-z0-9_-]*")
    return value


def _parse_type(value: Any, label: str) -> str:
    """Validate a content type value."""
    if not isinstance(value, str) or value not in _TYPES:
        raise CubePermanentError(f"{label} должен быть video или photo")
    return value


def _parse_stash_config(raw: Mapping[str, Any]) -> StashConfig:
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
    return StashConfig(supplier_id=supplier_id, content_type=content_type, meta=meta)


def _parse_claim_config(raw: Mapping[str, Any]) -> ClaimConfig:
    """Parse and validate ``claim`` config."""
    unknown = sorted(str(key) for key in raw if key not in {"supplier", "variant"})
    if unknown:
        raise CubePermanentError(f"config.claim: неизвестные ключи {', '.join(unknown)}")
    supplier = _parse_id(raw.get("supplier"), "config.supplier")
    variant_raw = raw.get("variant")
    variant = None if variant_raw is None else _parse_id(variant_raw, "config.variant")
    return ClaimConfig(supplier=supplier, variant=variant)


def _connection_and_now(context: CubeContext) -> tuple[Any, datetime]:
    """Return the DB connection and timestamp carried by the durable state port."""
    state = context.state
    connection = getattr(state, "connection", None)
    if connection is None:
        connection = getattr(state, "_connection", None)
    if connection is None:
        raise CubePermanentError("кубик требует durable state с соединением с БД")
    now = getattr(state, "now", None)
    if now is None:
        now = getattr(state, "_now", None)
    if not isinstance(now, datetime):
        now = datetime.now(UTC)
    return connection, now


def _validate_variant_id(context: CubeContext) -> str:
    """Require a safe variant id in the cube context."""
    variant_id = context.variant_id
    if not isinstance(variant_id, str) or not _SAFE_VARIANT_RE.match(variant_id):
        raise CubePermanentError("кубик требует context.variant_id безопасного вида")
    return variant_id


def _source_media_file(item: CubeItem, context: CubeContext) -> Path:
    """Validate that ``inputs.media`` points to a non-empty regular file."""
    raw = item.inputs.get("media")
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError("inputs.media обязателен")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    if candidate.is_symlink():
        raise CubePermanentError("inputs.media не должен быть symlink")
    try:
        path = resolve_input_path(raw, context)
    except InputPathError as ex:
        raise CubePermanentError(str(ex)) from ex
    if path.is_symlink() or not path.is_file():
        raise CubePermanentError("inputs.media должен быть регулярным файлом")
    try:
        if path.stat().st_size <= 0:
            raise CubePermanentError("inputs.media не должен быть пустым")
    except OSError as ex:
        raise CubePermanentError(f"inputs.media недоступен: {ex}") from ex
    return path


def _extension(source: Path) -> str:
    """Return a safe file extension of the source, or ``.bin``."""
    suffix = source.suffix
    if suffix and len(suffix) <= 16 and re.fullmatch(r"\.[A-Za-z0-9]+", suffix):
        return suffix
    return ".bin"


def _pool_path(context: CubeContext, relative: str) -> Path:
    """Resolve a stored relative raw path and ensure it stays inside ``data_dir``."""
    root = context.data_dir.resolve()
    target = (context.data_dir / relative).resolve()
    if target != root and root not in target.parents:
        raise CubePermanentError("путь сырья вне data_dir")
    return target


def _atomic_copy(source: Path, destination: Path) -> None:
    """Copy *source* to *destination* atomically via a temp file in its directory."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=str(destination.parent),
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as origin:
            shutil.copyfileobj(origin, target)
            target.flush()
            os.fsync(target.fileno())
        temp_path.replace(destination)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise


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
        config: StashConfig,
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
            target = _pool_path(context, existing.path)
            if not target.is_file() or target.stat().st_size <= 0:
                try:
                    _atomic_copy(source, target)
                except OSError as ex:
                    return _outcome(
                        item,
                        CubeOutcomeStatus.RETRY,
                        reason=f"не удалось восстановить файл сырья: {ex}",
                    )
            return _outcome(
                item,
                CubeOutcomeStatus.OK,
                outputs=_stash_outputs(existing, context.data_dir),
            )
        target = _pool_path(context, relative)
        try:
            _atomic_copy(source, target)
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"не удалось записать файл сырья: {ex}",
            )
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


def _claim_outputs(binding: raw_pool_db.RawClaimBinding, data_dir: Path) -> dict[str, Any]:
    """Build claim outputs from a raw claim binding."""
    media = (data_dir / binding.path).resolve()
    return {
        "raw_id": binding.raw_id,
        "supplier_id": binding.supplier_id,
        "variant_id": binding.variant_id,
        "type": binding.content_type,
        "path": binding.path,
        "media": str(media),
        "claim_index": binding.claim_index,
    }


class ClaimCube:
    """Local cube that atomically claims raw pool media for a profile item."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the claim cube."""
        return _CLAIM_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and claim one raw pool item per input item."""
        return run_local_batch(items, config, _parse_claim_config, self._claim_item, context)

    def _claim_item(
        self,
        item: CubeItem,
        config: ClaimConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Return the item's claimed raw media or retry when it is not ready."""
        if context.data_dir is None:
            raise CubePermanentError("кубик требует context.data_dir")
        if not isinstance(context.owner_id, str) or not context.owner_id:
            raise CubePermanentError("кубик требует context.owner_id")
        variant_id = _validate_variant_id(context)
        content_type = _parse_type(context.content_type, "context.content_type")
        if context.state is None:
            raise CubePermanentError("кубик требует context.state")
        connection, now = _connection_and_now(context)
        saved = load_state(item).get("claim")
        if isinstance(saved, Mapping) and saved.get("raw_id"):
            return self._restore_claim(
                item,
                config=config,
                context=context,
                connection=connection,
                owner_id=context.owner_id,
                variant_id=variant_id,
                content_type=content_type,
                saved=saved,
            )
        return self._new_claim(
            item,
            config=config,
            context=context,
            connection=connection,
            now=now,
            owner_id=context.owner_id,
            variant_id=variant_id,
            content_type=content_type,
        )

    def _restore_claim(
        self,
        item: CubeItem,
        *,
        config: ClaimConfig,
        context: CubeContext,
        connection: Any,
        owner_id: str,
        variant_id: str,
        content_type: str,
        saved: Mapping[str, Any],
    ) -> CubeOutcome:
        """Verify and return an already checkpointed claim without substituting."""
        raw_id = str(saved.get("raw_id"))
        raw = raw_pool_db.get_raw_item(connection, raw_id)
        if raw is None:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"raw item {raw_id} is missing from the pool",
            )
        if (
            raw.supplier_id != config.supplier
            or raw.content_type != content_type
            or (config.variant is not None and raw.variant_id != config.variant)
        ):
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"raw item {raw_id} does not match claim config",
            )
        binding = raw_pool_db.get_claim_binding(
            connection,
            profile_id=owner_id,
            variant_id=variant_id,
            item_key=item.key,
        )
        if binding is None or binding.raw_id != raw_id:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"claim binding for raw item {raw_id} is missing",
            )
        target = _pool_path(context, raw.path)
        if not target.is_file():
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"raw file {raw.path} is missing",
            )
        try:
            claim_index = int(saved.get("claim_index", binding.claim_index))
        except (TypeError, ValueError):
            claim_index = binding.claim_index
        restored = raw_pool_db.RawClaimBinding(
            raw_id=raw.raw_id,
            supplier_id=raw.supplier_id,
            variant_id=raw.variant_id,
            content_type=raw.content_type,
            path=raw.path,
            meta=raw.meta,
            created_at=raw.created_at,
            profile_id=binding.profile_id,
            item_key=binding.item_key,
            claim_index=claim_index,
        )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_claim_outputs(restored, context.data_dir),
        )

    def _new_claim(
        self,
        item: CubeItem,
        *,
        config: ClaimConfig,
        context: CubeContext,
        connection: Any,
        now: datetime,
        owner_id: str,
        variant_id: str,
        content_type: str,
    ) -> CubeOutcome:
        """Atomically claim new raw media and checkpoint its identity."""
        if context.data_dir is None:
            raise CubePermanentError("кубик требует context.data_dir")
        try:
            binding = raw_pool_db.claim_raw_item(
                connection,
                supplier_id=config.supplier,
                content_type=content_type,
                supplier_variant_id=config.variant,
                profile_id=owner_id,
                variant_id=variant_id,
                item_key=item.key,
                now=now,
            )
            if binding is None:
                connection.rollback()
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason=f"no raw items for supplier {config.supplier}",
                )
            target = _pool_path(context, binding.path)
            if not target.is_file():
                connection.rollback()
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason=f"raw file {binding.path} is missing",
                )
            connection.commit()
        except CubePermanentError:
            connection.rollback()
            raise
        except Exception as ex:  # noqa: BLE001 - DB errors are retryable
            with contextlib.suppress(Exception):
                connection.rollback()
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"не удалось забрать сырьё из пула: {ex}",
            )
        state = load_state(item)
        state["claim"] = {
            "raw_id": binding.raw_id,
            "supplier_id": binding.supplier_id,
            "claim_index": binding.claim_index,
        }
        persisted = checkpoint(
            context,
            item.key,
            state,
            reason="claim сырья из пула",
        )
        if persisted is False:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="не удалось сохранить состояние claim",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_claim_outputs(binding, context.data_dir),
        )


__all__ = ["ClaimCube", "StashCube"]
