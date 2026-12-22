"""Local ``claim`` cube: atomically bind raw pool media to a profile item."""

from __future__ import annotations

import contextlib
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
    _connection_and_now,
    _parse_id,
    _parse_type,
    _pool_path,
    _validate_variant_id,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.state import checkpoint, load_state
from content_factory.services.cubes.validation import run_local_batch

_CLAIM_PASSPORT = CubePassport(
    name="claim",
    work_type=WorkType.LOCAL,
    description="Идемпотентно забрать сырьё поставщика профилем из сырого пула.",
)


@dataclass(frozen=True, slots=True)
class _ClaimConfig:
    """Validated ``claim`` cube config."""

    supplier: str
    variant: str | None


def _parse_claim_config(raw: Mapping[str, Any]) -> _ClaimConfig:
    """Parse and validate ``claim`` config."""
    unknown = sorted(str(key) for key in raw if key not in {"supplier", "variant"})
    if unknown:
        raise CubePermanentError(f"config.claim: неизвестные ключи {', '.join(unknown)}")
    supplier = _parse_id(raw.get("supplier"), "config.supplier")
    variant_raw = raw.get("variant")
    variant = None if variant_raw is None else _parse_id(variant_raw, "config.variant")
    return _ClaimConfig(supplier=supplier, variant=variant)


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


def _retry(item: CubeItem, reason: str) -> CubeOutcome:
    """Build a retry outcome with a non-empty reason."""
    return _outcome(item, CubeOutcomeStatus.RETRY, reason=reason)


def _claim_mismatch(
    raw: raw_pool_db.RawItem,
    binding: raw_pool_db.RawClaimBinding | None,
    raw_id: str,
    config: _ClaimConfig,
    content_type: str,
) -> str | None:
    """Return why a checkpointed claim no longer matches the pool, if it does not."""
    if (
        raw.supplier_id != config.supplier
        or raw.content_type != content_type
        or (config.variant is not None and raw.variant_id != config.variant)
    ):
        return f"raw item {raw_id} does not match claim config"
    if binding is None or binding.raw_id != raw_id:
        return f"claim binding for raw item {raw_id} is missing"
    return None


def _restored_binding(
    raw: raw_pool_db.RawItem,
    binding: raw_pool_db.RawClaimBinding,
    saved: Mapping[str, Any],
) -> raw_pool_db.RawClaimBinding:
    """Rebuild a binding with the claim_index checkpointed in durable state."""
    try:
        claim_index = int(saved.get("claim_index", binding.claim_index))
    except (TypeError, ValueError):
        claim_index = binding.claim_index
    return raw_pool_db.RawClaimBinding(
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
        config: _ClaimConfig,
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
                item, config, context, connection, variant_id, content_type, saved
            )
        return self._new_claim(item, config, context, connection, now, variant_id, content_type)

    def _restore_claim(
        self,
        item: CubeItem,
        config: _ClaimConfig,
        context: CubeContext,
        connection: Any,
        variant_id: str,
        content_type: str,
        saved: Mapping[str, Any],
    ) -> CubeOutcome:
        """Verify and return an already checkpointed claim without substituting."""
        raw_id = str(saved.get("raw_id"))
        raw = raw_pool_db.get_raw_item(connection, raw_id)
        if raw is None:
            return _retry(item, f"raw item {raw_id} is missing from the pool")
        owner_id = str(context.owner_id)
        binding = raw_pool_db.get_claim_binding(
            connection,
            profile_id=owner_id,
            variant_id=variant_id,
            item_key=item.key,
        )
        mismatch = _claim_mismatch(raw, binding, raw_id, config, content_type)
        if mismatch is not None:
            return _retry(item, mismatch)
        target = _pool_path(context, raw.path)
        if not target.is_file():
            return _retry(item, f"raw file {raw.path} is missing")
        assert binding is not None
        restored = _restored_binding(raw, binding, saved)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_claim_outputs(restored, context.data_dir),
        )

    def _new_claim(
        self,
        item: CubeItem,
        config: _ClaimConfig,
        context: CubeContext,
        connection: Any,
        now: Any,
        variant_id: str,
        content_type: str,
    ) -> CubeOutcome:
        """Atomically claim new raw media and checkpoint its identity."""
        if context.data_dir is None:
            raise CubePermanentError("кубик требует context.data_dir")
        result = self._acquire_binding(
            item, config, context, connection, now, variant_id, content_type
        )
        if isinstance(result, CubeOutcome):
            return result
        return self._finish_claim(item, context, result)

    def _acquire_binding(
        self,
        item: CubeItem,
        config: _ClaimConfig,
        context: CubeContext,
        connection: Any,
        now: Any,
        variant_id: str,
        content_type: str,
    ) -> raw_pool_db.RawClaimBinding | CubeOutcome:
        """Claim one binding in the DB, verifying the pool file before commit."""
        try:
            binding = raw_pool_db.claim_raw_item(
                connection,
                supplier_id=config.supplier,
                content_type=content_type,
                supplier_variant_id=config.variant,
                profile_id=str(context.owner_id),
                variant_id=variant_id,
                item_key=item.key,
                now=now,
            )
            if binding is None:
                connection.rollback()
                return _retry(item, f"no raw items for supplier {config.supplier}")
            target = _pool_path(context, binding.path)
            if not target.is_file():
                connection.rollback()
                return _retry(item, f"raw file {binding.path} is missing")
            connection.commit()
        except CubePermanentError:
            connection.rollback()
            raise
        except Exception as ex:  # noqa: BLE001 - DB errors are retryable
            with contextlib.suppress(Exception):
                connection.rollback()
            return _retry(item, f"не удалось забрать сырьё из пула: {ex}")
        return binding

    def _finish_claim(
        self,
        item: CubeItem,
        context: CubeContext,
        binding: raw_pool_db.RawClaimBinding,
    ) -> CubeOutcome:
        """Checkpoint the claim identity in durable state and build outputs."""
        state = load_state(item)
        state["claim"] = {
            "raw_id": binding.raw_id,
            "supplier_id": binding.supplier_id,
            "claim_index": binding.claim_index,
        }
        persisted = checkpoint(context, item.key, state, reason="claim сырья из пула")
        if persisted is False:
            return _retry(item, "не удалось сохранить состояние claim")
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_claim_outputs(binding, context.data_dir),
        )


__all__ = ["ClaimCube"]
