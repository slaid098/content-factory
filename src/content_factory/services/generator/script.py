"""Layer producer of silent vertical background videos rendered on the CPU.

The producer draws a procedural background and encodes it into
``source/<stem>.mp4``. Text, its Jade gate, the final assembly, QA and the
stock publication are separate queue steps: this layer only produces the
source and journals it as downloaded.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.services.generator.background import render_background, validate_background
from content_factory.services.generator.media import run as run_media
from content_factory.services.generator.plan import plan_batch, validate_count
from content_factory.services.generator.profiles import load_profile, profile_slug
from content_factory.services.generator.rotation import (
    advance_profile_cursor,
    read_profile_cursor,
)
from content_factory.utils.run_id import profile_run_dir

_SOURCE_DIR = "source"
_BACKGROUND_DIR = "background"
_VIDEO_MEDIA_TYPE = "video/mp4"
_FADE_IN = 0.25
_FADE_OUT = 0.25


@dataclass(frozen=True, slots=True)
class _EncodeJob:
    """Inputs of one silent ffmpeg cut."""

    background: Path
    output: Path
    frames: int
    fps: int
    width: int
    height: int


_Encoder = Callable[[_EncodeJob], None]
_BackgroundRenderer = Callable[[tuple[int, int], Any, int], Image.Image]
_FAILURES = (
    GeneratorError,
    OSError,
    UnicodeError,
    Image.DecompressionBombError,
    MemoryError,
    OverflowError,
)


class ScriptProducer:
    """Build silent background sources from a procedural background."""

    supported_outputs = frozenset({ArtifactKind.VIDEO})

    def __init__(
        self,
        *,
        background: _BackgroundRenderer | None = None,
        encoder: _Encoder | None = None,
    ) -> None:
        """Store optional test seams; production uses PIL and ffmpeg.

        Args:
            background: Background renderer; defaults to ``render_background``.
            encoder: ffmpeg cut; defaults to the module encoder.
        """
        self._background = background or render_background
        self._encoder = encoder or _encode

    def plan_layer(self, layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
        """Plan names, looks, seeds and lengths of every profile."""
        del layer
        artifacts: list[Artifact] = []
        for profile in context.profiles:
            loaded = load_profile(profile.name, context.data_dir / PROFILES_DIR)
            run_dir = _run_dir(context, loaded.language, profile_slug(loaded))
            cursor = read_profile_cursor(
                context.settings.output_dir,
                loaded.language,
                profile_slug(loaded),
            )
            for item in plan_batch(
                loaded,
                context.count,
                context.run_id,
                rng=context.rng,
                start_after=cursor,
            ):
                validate_background(item.look)
                artifacts.append(_planned(loaded, run_dir, item))
        return tuple(artifacts)

    def produce_layer(
        self,
        layer: Layer,
        inputs: tuple[Artifact, ...],
        context: PipelineContext,
    ) -> tuple[Artifact, ...]:
        """Produce every planned source and journal it as downloaded."""
        del inputs
        validate_count(context.count)
        planned = context.planned.get(layer.name)
        artifacts: list[Artifact] = []
        last_look: dict[str, str] = {}
        loaded_by_name: dict[str, Any] = {}
        for profile in context.profiles:
            loaded = load_profile(profile.name, context.data_dir / PROFILES_DIR)
            loaded_by_name[loaded.name] = loaded
            run_dir = _run_dir(context, loaded.language, profile_slug(loaded))
            own = (
                [artifact for artifact in planned if artifact.profile == loaded.name]
                if planned is not None
                else list(_fallback_plan(loaded, run_dir, context))
            )
            for artifact in own:
                produced = self._produce_item(loaded, artifact, run_dir, context)
                artifacts.append(produced)
                if produced.meta.get("status") == "downloaded":
                    look_id = produced.meta.get("look_id")
                    if isinstance(look_id, str):
                        last_look[loaded.name] = look_id
        self._advance_cursors(context, last_look, loaded_by_name)
        return tuple(artifacts)

    def produce_one(
        self,
        profile: Any,
        filename: str,
        run_dir: Path,
        context: PipelineContext,
        *,
        look_id: str | None = None,
        seed: int | None = None,
        frames: int | None = None,
    ) -> Artifact:
        """Produce one source of a resumed run and journal it as downloaded."""
        artifact = _item_artifact(profile, filename, run_dir, look_id, seed, frames)
        produced = self._produce_item(profile, artifact, run_dir, context)
        if produced.meta.get("status") == "downloaded":
            advance_profile_cursor(
                context.settings.output_dir,
                language=profile.language,
                slug=profile_slug(profile),
                looks=[look.id for look in profile.looks],
                look_id=look_id,
                run_id=context.run_id,
            )
        return produced

    def _produce_item(
        self,
        profile: Any,
        artifact: Artifact,
        run_dir: Path,
        context: PipelineContext,
    ) -> Artifact:
        """Produce one silent source; failures stay on the artifact."""
        source = artifact.path
        try:
            size = _render_source(
                profile,
                artifact,
                self._background,
                self._encoder,
                source,
                run_dir,
            )
        except _FAILURES as ex:
            return _failed(profile, artifact, source, context, ex)
        if context.journal is not None:
            context.journal.downloaded(
                context.run_id,
                profile.name,
                artifact.item,
                str(source),
                text_ready=PipelineBlock.TEXT not in profile.pipeline,
            )
        logger.bind(file=artifact.item).info("Исходник ролика готов")
        return _artifact(profile, artifact, source, "downloaded", None, size)

    def _advance_cursors(
        self,
        context: PipelineContext,
        last_look: dict[str, str],
        loaded_by_name: dict[str, Any],
    ) -> None:
        """Move the rotation cursor of every profile to its last produced look."""
        for name, look_id in last_look.items():
            profile = loaded_by_name[name]
            advance_profile_cursor(
                context.settings.output_dir,
                language=profile.language,
                slug=profile_slug(profile),
                looks=[look.id for look in profile.looks],
                look_id=look_id,
                run_id=context.run_id,
            )


def _planned(profile: Any, run_dir: Path, item: Any) -> Artifact:
    """Build one planned source of a profile."""
    seconds = _seconds(item.frames, profile.fps)
    return Artifact(
        item=item.filename,
        profile=profile.name,
        kind=ArtifactKind.VIDEO,
        path=run_dir / _SOURCE_DIR / item.filename,
        media_type=_VIDEO_MEDIA_TYPE,
        meta={
            "look_id": item.look.id,
            "seed": item.seed,
            "frames": item.frames,
            "width": profile.width,
            "height": profile.height,
            "duration": seconds,
            "status": "planned",
        },
    )


def _item_artifact(
    profile: Any,
    filename: str,
    run_dir: Path,
    look_id: str | None,
    seed: int | None,
    frames: int | None,
) -> Artifact:
    """Build the source artifact of one journal row."""
    return Artifact(
        item=filename,
        profile=profile.name,
        kind=ArtifactKind.VIDEO,
        path=run_dir / _SOURCE_DIR / filename,
        media_type=_VIDEO_MEDIA_TYPE,
        meta={
            "look_id": look_id,
            "seed": seed,
            "frames": frames,
            "width": profile.width,
            "height": profile.height,
            "status": "planned",
        },
    )


def _fallback_plan(profile: Any, run_dir: Path, context: PipelineContext) -> tuple[Artifact, ...]:
    """Rebuild the plan when the run has no journal and therefore no plan."""
    cursor = read_profile_cursor(
        context.settings.output_dir,
        profile.language,
        profile_slug(profile),
    )
    return tuple(
        _planned(profile, run_dir, item)
        for item in plan_batch(
            profile,
            context.count,
            context.run_id,
            rng=context.rng,
            start_after=cursor,
        )
    )


def _run_dir(context: PipelineContext, language: str, slug: str) -> Path:
    """Return the run directory of one profile of the group."""
    return profile_run_dir(context.settings.output_dir, language, slug, context.run_id)


def _render_source(
    profile: Any,
    artifact: Artifact,
    background: _BackgroundRenderer,
    encoder: _Encoder,
    source: Path,
    run_dir: Path,
) -> int:
    """Encode the silent background of one item; return its size in bytes.

    An existing source is reused as is, so a repeated producer pass does not
    encode the same item again.
    """
    if source.is_file() and source.stat().st_size > 0:
        return source.stat().st_size
    look_id, seed, frames = _item_meta(artifact)
    look = next((item for item in profile.looks if item.id == look_id), None)
    if look is None:
        raise GeneratorError(f"у профиля {profile.name} нет карточки {look_id!r}")
    validate_background(look)
    background_path = run_dir / _BACKGROUND_DIR / f"{Path(artifact.item).stem}.png"
    _write_background(profile, background, background_path, look, seed)
    source.parent.mkdir(parents=True, exist_ok=True)
    temporary = source.with_name(f".{source.stem}.tmp{source.suffix}")
    try:
        encoder(
            _EncodeJob(
                background=background_path,
                output=temporary,
                frames=frames,
                fps=profile.fps,
                width=profile.width,
                height=profile.height,
            )
        )
        temporary.replace(source)
    finally:
        temporary.unlink(missing_ok=True)
    return source.stat().st_size


def _item_meta(artifact: Artifact) -> tuple[str, int, int]:
    """Return the look id, seed and frame count of one planned video.

    Raises:
        GeneratorError: The artifact is missing one of the planned values.
    """
    look_id = artifact.meta.get("look_id")
    seed = artifact.meta.get("seed")
    frames = artifact.meta.get("frames")
    if (
        not isinstance(look_id, str)
        or isinstance(seed, bool)
        or not isinstance(seed, int)
        or isinstance(frames, bool)
        or not isinstance(frames, int)
    ):
        raise GeneratorError(f"у ролика {artifact.item} нет look_id, seed или frames")
    return look_id, seed, frames


def _write_background(
    profile: Any,
    renderer: _BackgroundRenderer,
    target: Path,
    look: Any,
    seed: int,
) -> None:
    """Draw and save the procedural background of one video."""
    try:
        image = renderer((profile.width, profile.height), look, seed)
    except (OSError, ValueError) as ex:
        raise OverlayError(f"не удалось нарисовать фон: {ex}") from ex
    if image.size != (profile.width, profile.height):
        raise OverlayError(
            f"фон {image.size[0]}x{image.size[1]} не совпадает с профилем "
            f"{profile.width}x{profile.height}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    _save_png(image.convert("RGB"), target)


def _save_png(image: Image.Image, target: Path) -> None:
    """Save one image atomically next to its final name."""
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        image.save(temporary, format="PNG")
        temporary.replace(target)
    except (OSError, ValueError) as ex:
        temporary.unlink(missing_ok=True)
        raise OverlayError(f"не удалось сохранить PNG {target}: {ex}") from ex


def _seconds(frames: int, fps: int) -> float:
    """Return the exact duration of *frames* at *fps*.

    Raises:
        GeneratorError: The frame count or the frame rate is not positive.
    """
    if frames <= 0 or fps <= 0:
        raise GeneratorError(f"frames и fps должны быть положительными: {frames}, {fps}")
    return frames / fps


def _encode(job: _EncodeJob) -> None:
    """Cut the background into one silent mp4 of the planned length.

    The background slowly zooms and fades in and out. The text card and the
    music are added later by the assembly step over this source.

    Raises:
        GeneratorError: ffmpeg is missing or rejects the cut.
    """
    seconds = _seconds(job.frames, job.fps)
    command = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(job.background),
        "-vf",
        (
            f"zoompan=z='1.03+0.025*on/{job.frames}':"
            "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={job.frames}:s={job.width}x{job.height}:fps={job.fps},"
            f"fade=t=in:st=0:d={_FADE_IN},"
            f"fade=t=out:st={max(0.0, seconds - _FADE_OUT):.3f}:d={_FADE_OUT},"
            "format=yuv420p"
        ),
        "-an",
        "-t",
        f"{seconds:.3f}",
        "-r",
        str(job.fps),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(job.output),
    ]
    run_media(command)


def _failed(
    profile: Any,
    artifact: Artifact,
    source: Path,
    context: PipelineContext,
    error: Exception,
) -> Artifact:
    """Log one failed item, journal it and mark its artifact failed."""
    logger.bind(file=artifact.item, error=str(error), error_type=type(error).__name__).error(
        "Исходник ролика не создан"
    )
    if context.journal is not None:
        context.journal.failed(context.run_id, profile.name, artifact.item, str(error))
    return _artifact(profile, artifact, source, "failed", str(error))


def _artifact(
    profile: Any,
    planned: Artifact,
    source: Path,
    status: str,
    error: str | None,
    size: int = 0,
) -> Artifact:
    """Describe one produced source as a layer artifact."""
    meta = dict(planned.meta)
    meta.update({"status": status, "error": error, "bytes": size})
    return Artifact(
        item=planned.item,
        profile=profile.name,
        kind=ArtifactKind.VIDEO,
        path=source,
        media_type=_VIDEO_MEDIA_TYPE,
        meta=meta,
    )


__all__ = ["ScriptProducer"]
