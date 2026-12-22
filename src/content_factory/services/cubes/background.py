"""Local ``background`` cube: deterministic procedural PNG from a style card."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
from content_factory.services.cubes._background_render import (
    _BackgroundStyle,
    parse_style,
    render_background,
)
from content_factory.services.cubes._local import atomic_replace
from content_factory.services.cubes._shared import (
    _ArtifactError,
    parse_output_destination,
    resolve_work_destination,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import run_local_batch

_MIN_SIZE = 2
_MAX_SIZE = 8192
_MAX_SEED = (1 << 48) - 1
_CONFIG_KEYS = frozenset({"style", "width", "height", "seed", "output"})
_FILE_MODE = 0o644

_BACKGROUND_PASSPORT = CubePassport(
    name="background",
    work_type=WorkType.LOCAL,
    description="Детерминированный процедурный фон PNG без текста и аудио.",
)


@dataclass(frozen=True, slots=True)
class _BackgroundConfig:
    """Validated ``background`` cube config."""

    style: _BackgroundStyle
    width: int
    height: int
    seed: int | None
    output: str | None


def _parse_background_config(raw: Mapping[str, Any]) -> _BackgroundConfig:
    """Parse and validate ``background`` config."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config кубика background должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config.background: неизвестные ключи {', '.join(unknown)}")
    try:
        style = parse_style(raw.get("style"))
    except ValueError as ex:
        raise CubePermanentError(f"config.style: {ex}") from ex
    width = _dimension(raw.get("width"), "width")
    height = _dimension(raw.get("height"), "height")
    seed = _seed(raw.get("seed"))
    try:
        output = parse_output_destination(raw.get("output"), ".png")
    except _ArtifactError as ex:
        raise CubePermanentError(str(ex)) from ex
    return _BackgroundConfig(style=style, width=width, height=height, seed=seed, output=output)


def _dimension(value: object, name: str) -> int:
    """Validate one background dimension in ``2..8192``."""
    if isinstance(value, bool) or not isinstance(value, int) or not _MIN_SIZE <= value <= _MAX_SIZE:
        raise CubePermanentError(f"config.{name} должен быть целым в диапазоне 2..8192")
    return value


def _seed(value: object) -> int | None:
    """Validate an optional explicit seed in ``1..2^48-1``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_SEED:
        raise CubePermanentError(f"config.seed должен быть целым в диапазоне 1..{_MAX_SEED}")
    return value


def _default_seed(item: CubeItem, context: CubeContext) -> int:
    """Derive a stable seed from the owner, variant and item key."""
    raw = f"{context.owner_id or ''}:{context.variant_id or ''}:{item.key}".encode()
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:6], "big") % _MAX_SEED + 1


class BackgroundCube:
    """Local cube that renders one deterministic PNG background."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the background cube."""
        return _BACKGROUND_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and render a PNG for every item."""
        return run_local_batch(
            items, config, _parse_background_config, self._background_item, context
        )

    def _background_item(
        self,
        item: CubeItem,
        config: _BackgroundConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Render and atomically save one background PNG."""
        seed = config.seed if config.seed is not None else _default_seed(item, context)
        relative = (
            config.output or f"background/{hashlib.sha256(item.key.encode()).hexdigest()[:16]}.png"
        )
        try:
            target = resolve_work_destination(context.work_dir, relative)
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        try:
            image = render_background(config.width, config.height, config.style, seed)
            atomic_replace(target, lambda temp: image.save(temp, format="PNG"), mode=_FILE_MODE)
        except Exception as ex:  # noqa: BLE001 - render failures are retryable
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"не удалось нарисовать фон: {ex}",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={
                "media": str(target),
                "path": relative,
                "width": config.width,
                "height": config.height,
                "style": config.style.name,
                "seed": seed,
            },
        )


__all__ = ["BackgroundCube"]
