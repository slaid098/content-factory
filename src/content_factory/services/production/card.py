"""Layer producer of the photo background: an opaque card canvas.

The producer draws the background of one photo post and saves it as
``source/<stem>.jpg``. The text, the final card render, QA and the stock pair
are produced by the separate text and assembly steps.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import GeneratorError, OverlayError
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.services.generator import load_profile, profile_slug, validate_count
from content_factory.services.production.paths import context_run_dir
from content_factory.utils.run_id import validate_run_id

_SOURCE_DIR = "source"
_JPEG_QUALITY = 90
_JPEG_MEDIA_TYPE = "image/jpeg"

_BackgroundRenderer = Callable[[Any], Image.Image | None]


class CardProducer:
    """Produce the opaque background of every photo post."""

    supported_outputs = frozenset({ArtifactKind.PHOTO})

    def __init__(self, *, background: _BackgroundRenderer | None = None) -> None:
        """Store an optional background seam; production uses a profile colour.

        Args:
            background: Background renderer; defaults to an opaque canvas of
                ``profile.style.text_bg_color``. Returning ``None`` means the
                profile needs no source and the assembly step draws the canvas.
        """
        self._background = background or _card_background

    def plan_layer(self, layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
        """Plan photo post names of every profile of the group."""
        del layer
        artifacts: list[Artifact] = []
        for profile in context.profiles:
            loaded = load_profile(profile.name, context.data_dir / PROFILES_DIR)
            run_dir = context_run_dir(context, loaded.language, profile_slug(loaded))
            for seq in range(1, context.count + 1):
                filename = _post_name(loaded.name, context.run_id, seq)
                artifacts.append(
                    Artifact(
                        item=filename,
                        profile=loaded.name,
                        kind=ArtifactKind.PHOTO,
                        path=run_dir / _SOURCE_DIR / filename,
                        media_type=_JPEG_MEDIA_TYPE,
                        meta=_plan_meta(loaded),
                    )
                )
        return tuple(artifacts)

    def produce_layer(
        self,
        layer: Layer,
        inputs: tuple[Artifact, ...],
        context: PipelineContext,
    ) -> tuple[Artifact, ...]:
        """Produce the background of every photo and journal it as downloaded."""
        del inputs
        validate_count(context.count)
        artifacts: list[Artifact] = []
        planned = context.planned.get(layer.name)
        for profile in context.profiles:
            loaded = load_profile(profile.name, context.data_dir / PROFILES_DIR)
            run_dir = context_run_dir(context, loaded.language, profile_slug(loaded))
            own = (
                [artifact for artifact in planned if artifact.profile == loaded.name]
                if planned is not None
                else []
            )
            names = (
                [artifact.item for artifact in own]
                if own
                else [
                    _post_name(loaded.name, context.run_id, seq)
                    for seq in range(1, context.count + 1)
                ]
            )
            for filename in names:
                artifacts.append(self._produce_item(loaded, filename, run_dir, context))
        return tuple(artifacts)

    def produce_one(
        self,
        profile: Any,
        filename: str,
        run_dir: Path,
        context: PipelineContext,
    ) -> Artifact:
        """Produce the background of one photo of a resumed run."""
        return self._produce_item(profile, filename, run_dir, context)

    def _produce_item(
        self,
        profile: Any,
        filename: str,
        run_dir: Path,
        context: PipelineContext,
    ) -> Artifact:
        """Produce one background; failures stay on the artifact."""
        source = run_dir / _SOURCE_DIR / filename
        try:
            size = _render_source(profile, source, self._background)
        except (
            GeneratorError,
            OSError,
            UnicodeError,
            Image.DecompressionBombError,
            MemoryError,
            OverflowError,
        ) as ex:
            logger.bind(file=filename, error=str(ex), error_type=type(ex).__name__).error(
                "Фон фото не создан"
            )
            if context.journal is not None:
                context.journal.failed(context.run_id, profile.name, filename, str(ex))
            return _artifact(profile, filename, source, "failed", str(ex))
        if context.journal is not None:
            recorded = str(source) if source.is_file() else ""
            context.journal.downloaded(context.run_id, profile.name, filename, recorded)
        logger.bind(file=filename).info("Фон фото готов")
        return _artifact(profile, filename, source, "downloaded", None, size)


def _render_source(profile: Any, source: Path, background: _BackgroundRenderer) -> int:
    """Draw the background JPEG of one post; return its size in bytes.

    An existing source is reused as is, so a repeated producer pass does not
    redraw the same item.
    """
    if source.is_file() and source.stat().st_size > 0:
        return source.stat().st_size
    image = background(profile)
    if image is None:
        source.unlink(missing_ok=True)
        return 0
    if image.size != (profile.width, profile.height):
        raise OverlayError(
            f"фон {image.size[0]}x{image.size[1]} не совпадает с профилем "
            f"{profile.width}x{profile.height}"
        )
    source.parent.mkdir(parents=True, exist_ok=True)
    temporary = source.with_name(f".{source.name}.tmp")
    try:
        image.convert("RGB").save(temporary, format="JPEG", quality=_JPEG_QUALITY)
        temporary.replace(source)
    except OSError as ex:
        temporary.unlink(missing_ok=True)
        raise OverlayError(f"не удалось сохранить JPEG {source}: {ex}") from ex
    return source.stat().st_size


def _card_background(profile: Any) -> Image.Image:
    """Draw the opaque background colour of the profile card.

    Raises:
        OverlayError: The configured colour is not a valid image colour.
    """
    try:
        return Image.new("RGB", (profile.width, profile.height), profile.style.text_bg_color)
    except (ValueError, OSError) as ex:
        raise OverlayError(f"неверный цвет фона {profile.style.text_bg_color!r}: {ex}") from ex


def _artifact(
    profile: Any,
    filename: str,
    source: Path,
    status: str,
    error: str | None,
    size: int = 0,
) -> Artifact:
    """Describe one produced background as a layer artifact."""
    return Artifact(
        item=filename,
        profile=profile.name,
        kind=ArtifactKind.PHOTO,
        path=source,
        media_type=_JPEG_MEDIA_TYPE,
        meta={
            "look_id": None,
            "seed": None,
            "frames": None,
            "width": profile.width,
            "height": profile.height,
            "status": status,
            "error": error,
            "bytes": size,
        },
    )


def _plan_meta(profile: Any) -> dict[str, object]:
    """Describe the plan of one photo post."""
    return {
        "look_id": None,
        "seed": None,
        "frames": None,
        "width": profile.width,
        "height": profile.height,
        "status": "planned",
    }


def _post_name(name: str, run_id: str, seq: int) -> str:
    """Return the file name of one photo post.

    Raises:
        GeneratorError: The run id cannot be used in a file name.
    """
    validate_run_id(run_id)
    return f"{name.replace('/', '_')}_{run_id}_{seq:03d}.jpg"


__all__ = ["CardProducer"]
