"""Layer producer of short vertical videos rendered on the CPU.

The producer draws a procedural background and the profile text card with
PIL and cuts them with ffmpeg. It never rents a server: a batch of short
videos is cheaper and faster on the host than on a GPU. The text, its checks
and the stock publication are the same ports the other producers use.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import (
    GeneratorError,
    OverlayError,
    QaError,
)
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.schemas.generator.text import TextWriter
from content_factory.services.generator.background import render_background, validate_background
from content_factory.services.generator.jade import card_gate
from content_factory.services.generator.media import run as run_media
from content_factory.services.generator.overlay import render_card
from content_factory.services.generator.plan import plan_batch, validate_count
from content_factory.services.generator.profiles import load_profile, profile_slug
from content_factory.services.generator.publish import publish_stock
from content_factory.services.generator.qa import check_video
from content_factory.services.generator.rotation import (
    advance_cursor,
    cursor_path,
    read_cursor_state,
    read_profile_cursor,
)
from content_factory.services.generator.texts import (
    TextClient,
    _Gate,
    _Overlay,
    generate_overlay,
    load_overlay,
    save_overlay,
)
from content_factory.utils.run_id import profile_run_dir

_FINAL_DIR = "final"
_TEXT_DIR = "text"
_BACKGROUND_DIR = "background"
_CARD_DIR = "card"
_VIDEO_MEDIA_TYPE = "video/mp4"
_MUSIC_VOLUME = 0.35
_FADE_IN = 0.25
_FADE_OUT = 0.25
_AUDIO_FADE_IN = 0.35
_AUDIO_FADE_OUT = 0.45
_TITLE_TRIES = 3


@dataclass(frozen=True, slots=True)
class _EncodeJob:
    """Inputs of one ffmpeg cut."""

    background: Path
    card: Path
    audio: Path | None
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
    """Build short vertical videos from a procedural background and a card."""

    supported_outputs = frozenset({ArtifactKind.VIDEO})

    def __init__(
        self,
        *,
        writer: TextWriter | None = None,
        judge: TextWriter | None = None,
        renderer: Callable[..., Image.Image] | None = None,
        background: _BackgroundRenderer | None = None,
        encoder: _Encoder | None = None,
    ) -> None:
        """Store optional test seams; production uses PIL, ffmpeg and the model.

        Args:
            writer: Text model port; defaults to :class:`TextClient`.
            judge: Jade judge port; defaults to a zero-temperature client on
                ``settings.judge_model``. A test that injects ``writer`` also
                injects the judge, so an injected writer never calls the
                network.
            renderer: Card renderer; defaults to ``overlay.render_card``.
            background: Background renderer; defaults to ``render_background``.
            encoder: ffmpeg cut; defaults to the module encoder.
        """
        self._writer = writer
        self._judge = judge
        self._renderer = renderer or render_card
        self._background = background or render_background
        self._encoder = encoder or _encode

    def _judge_client(self, settings: Any) -> TextWriter | None:
        """Build the Jade judge; an injected writer disables the gate."""
        if self._judge is not None:
            return self._judge
        if self._writer is not None:
            return None
        return TextClient(settings, model=settings.judge_model, temperature=0.0)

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
        """Produce every planned video and publish the accepted ones."""
        del inputs
        validate_count(context.count)
        writer = self._writer or TextClient(context.settings)
        judge = self._judge_client(context.settings)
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
            used_titles = _saved_titles(run_dir)
            gate = card_gate(loaded, judge) if judge is not None and loaded.jade else None
            for artifact in own:
                produced = self._produce_item(
                    loaded, artifact, run_dir, writer, gate, context, used_titles
                )
                artifacts.append(produced)
                if produced.meta.get("status") == "done":
                    look_id = produced.meta.get("look_id")
                    if isinstance(look_id, str):
                        last_look[loaded.name] = look_id
        self._advance_cursors(context, last_look, loaded_by_name)
        return tuple(artifacts)

    def _produce_item(
        self,
        profile: Any,
        artifact: Artifact,
        run_dir: Path,
        writer: TextWriter,
        gate: _Gate | None,
        context: PipelineContext,
        used_titles: set[str],
    ) -> Artifact:
        """Produce, check and publish one video; failures stay on the artifact."""
        final = run_dir / _FINAL_DIR / artifact.item
        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            size = _render_item(
                profile,
                artifact,
                writer,
                gate,
                self._renderer,
                self._background,
                self._encoder,
                final,
                run_dir,
                context,
                used_titles,
            )
        except _FAILURES as ex:
            return _failed(profile, artifact, final, context, ex)
        logger.bind(file=artifact.item).info("Ролик готов")
        return _artifact(profile, artifact, final, "done", None, size)

    def _advance_cursors(
        self,
        context: PipelineContext,
        last_look: dict[str, str],
        loaded_by_name: dict[str, Any],
    ) -> None:
        """Move the rotation cursor of every profile to its last finished look."""
        for name, look_id in last_look.items():
            profile = loaded_by_name[name]
            try:
                path = cursor_path(
                    context.settings.output_dir,
                    profile.language,
                    profile_slug(profile),
                )
                state = read_cursor_state(path)
                if state is not None:
                    current_id, current_run = state
                    order = [look.id for look in profile.looks]
                    if (
                        current_run == context.run_id
                        and current_id in order
                        and look_id in order
                        and order.index(look_id) <= order.index(current_id)
                    ):
                        continue
                advance_cursor(path, look_id, context.run_id, context.now)
            except OSError as ex:
                logger.bind(profile=name, error=str(ex), error_type=type(ex).__name__).warning(
                    "Курсор карточек не сдвинут"
                )


def _planned(profile: Any, run_dir: Path, item: Any) -> Artifact:
    """Build one planned artifact of a profile."""
    seconds = _seconds(item.frames, profile.fps)
    return Artifact(
        item=item.filename,
        profile=profile.name,
        kind=ArtifactKind.VIDEO,
        path=run_dir / _FINAL_DIR / item.filename,
        media_type=_VIDEO_MEDIA_TYPE,
        meta={
            "look_id": item.look.id,
            "seed": item.seed,
            "frames": item.frames,
            "width": profile.width,
            "height": profile.height,
            "duration": seconds,
            "expected_seconds": seconds,
            "expect_audio": bool(profile.audio_tracks),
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


def _render_item(
    profile: Any,
    artifact: Artifact,
    writer: TextWriter,
    gate: _Gate | None,
    renderer: Callable[..., Image.Image],
    background: _BackgroundRenderer,
    encoder: _Encoder,
    final: Path,
    run_dir: Path,
    context: PipelineContext,
    used_titles: set[str],
) -> int:
    """Generate, check and publish one video; return its size in bytes.

    A saved card is reused, so a restart renders the same text again. A final
    video that is already on disk is accepted only when it passes the same
    checks; otherwise it is rebuilt.
    """
    look_id, seed, frames = _item_meta(artifact)
    look = next((item for item in profile.looks if item.id == look_id), None)
    if look is None:
        raise GeneratorError(f"у профиля {profile.name} нет карточки {look_id!r}")
    validate_background(look)
    seconds = _seconds(frames, profile.fps)
    overlay = _card(profile, writer, gate, run_dir, artifact, final, used_titles)
    if not _reusable(final, seconds, profile):
        _build(
            profile,
            renderer,
            background,
            encoder,
            final,
            run_dir,
            artifact,
            overlay,
            look,
            seed,
            frames,
        )
    _publish(profile, artifact, final, context)
    return final.stat().st_size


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


def _card(
    profile: Any,
    writer: TextWriter,
    gate: _Gate | None,
    run_dir: Path,
    artifact: Artifact,
    final: Path,
    used_titles: set[str],
) -> _Overlay:
    """Return the saved text card, generating and storing it on first use."""
    text_path = run_dir / _TEXT_DIR / f"{Path(artifact.item).stem}.json"
    overlay = load_overlay(text_path)
    if overlay is None:
        overlay = _fresh_overlay(profile, writer, gate, used_titles)
        save_overlay(text_path, overlay)
        final.unlink(missing_ok=True)
    _require_blocks(overlay)
    title = _title(overlay)
    if title:
        used_titles.add(title)
    return overlay


def _saved_titles(run_dir: Path) -> set[str]:
    """Return the titles of the cards already generated in this run."""
    directory = run_dir / _TEXT_DIR
    if not directory.is_dir():
        return set()
    titles: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        title = _title(load_overlay(path))
        if title:
            titles.add(title)
    return titles


def _title(overlay: _Overlay | None) -> str:
    """Return the normalised first block of a card as its title."""
    if overlay is None or not overlay.blocks:
        return ""
    return " ".join(overlay.blocks[0].lines).strip().casefold()


def _fresh_overlay(
    profile: Any,
    writer: TextWriter,
    gate: _Gate | None,
    used_titles: set[str],
) -> _Overlay:
    """Generate a card whose title is not used by another video of the run.

    The model picks one theme of the profile prompt per call, so two videos of
    one batch can get the same title. A repeated title is asked again; after
    ``_TITLE_TRIES`` answers the last one is kept rather than failing the item.
    """
    overlay = generate_overlay(profile, writer, gate=gate)
    for _ in range(_TITLE_TRIES - 1):
        title = _title(overlay)
        if not title or title not in used_titles:
            return overlay
        logger.bind(profile=profile.name, title=title).warning("Заголовок повторился — ещё текст")
        overlay = generate_overlay(profile, writer, gate=gate)
    return overlay


def _reusable(final: Path, seconds: float, profile: Any) -> bool:
    """Return True when a finished file is on disk and still passes the check."""
    if not final.is_file():
        return False
    try:
        _check(final, seconds, profile)
    except QaError:
        final.unlink(missing_ok=True)
        return False
    return True


def _build(
    profile: Any,
    renderer: Callable[..., Image.Image],
    background: _BackgroundRenderer,
    encoder: _Encoder,
    final: Path,
    run_dir: Path,
    artifact: Artifact,
    overlay: _Overlay,
    look: Any,
    seed: int,
    frames: int,
) -> None:
    """Draw the frames, encode the video and require it to pass the checks."""
    stem = Path(artifact.item).stem
    background_path = run_dir / _BACKGROUND_DIR / f"{stem}.png"
    card_path = run_dir / _CARD_DIR / f"{stem}.png"
    _write_background(profile, background, background_path, look, seed)
    _write_card(profile, renderer, card_path, overlay)
    temporary = final.with_name(f".{final.stem}.tmp{final.suffix}")
    try:
        encoder(
            _EncodeJob(
                background=background_path,
                card=card_path,
                audio=_audio(profile, seed),
                output=temporary,
                frames=frames,
                fps=profile.fps,
                width=profile.width,
                height=profile.height,
            )
        )
        _check(temporary, _seconds(frames, profile.fps), profile)
        temporary.replace(final)
    finally:
        temporary.unlink(missing_ok=True)


def _check(final: Path, seconds: float, profile: Any) -> None:
    """Run the mp4 check of one finished file against the profile."""
    check_video(
        final,
        seconds,
        expect_audio=bool(profile.audio_tracks),
        width=profile.width,
        height=profile.height,
    )


def _publish(profile: Any, artifact: Artifact, final: Path, context: PipelineContext) -> None:
    """Record the final video and hard-link it into the stock."""
    if context.journal is not None:
        context.journal.postprocessing(context.run_id, profile.name, artifact.item, str(final))
    publish_stock(profile, final, context.data_dir)
    if context.journal is not None:
        context.journal.published(context.run_id, profile.name, artifact.item)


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


def _write_card(
    profile: Any,
    renderer: Callable[..., Image.Image],
    target: Path,
    overlay: _Overlay,
) -> None:
    """Draw and save the transparent text card of one video."""
    try:
        image = renderer(profile, overlay)
    except (OSError, ValueError) as ex:
        raise OverlayError(f"не удалось нарисовать карточку: {ex}") from ex
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    target.parent.mkdir(parents=True, exist_ok=True)
    _save_png(image, target)


def _save_png(image: Image.Image, target: Path) -> None:
    """Save one image atomically next to its final name."""
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        image.save(temporary, format="PNG")
        temporary.replace(target)
    except (OSError, ValueError) as ex:
        temporary.unlink(missing_ok=True)
        raise OverlayError(f"не удалось сохранить PNG {target}: {ex}") from ex


def _require_blocks(overlay: _Overlay) -> None:
    """Reject a card with a missing or blank text block.

    Raises:
        GeneratorError: The card has no blocks or one of them is blank.
    """
    if not overlay.blocks:
        raise GeneratorError("карточка текста не содержит блоков")
    for index, block in enumerate(overlay.blocks, start=1):
        if not any(line.strip() for line in block.lines):
            raise GeneratorError(f"блок {index} карточки текста пуст")


def _audio(profile: Any, seed: int) -> Path | None:
    """Pick one approved track deterministically, or ``None`` for silence."""
    tracks = profile.audio_tracks
    if not tracks:
        return None
    return Path(tracks[seed % len(tracks)])


def _seconds(frames: int, fps: int) -> float:
    """Return the exact duration of *frames* at *fps*.

    Raises:
        GeneratorError: The frame count or the frame rate is not positive.
    """
    if frames <= 0 or fps <= 0:
        raise GeneratorError(f"frames и fps должны быть положительными: {frames}, {fps}")
    return frames / fps


def _encode(job: _EncodeJob) -> None:
    """Cut the background, the text card and the music into one mp4.

    The background slowly zooms while the card stays still, so the text is
    always sharp. The final frame is faded in and out and the music is looped
    to the exact duration of the video.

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
        "-i",
        str(job.card),
    ]
    if job.audio is not None:
        command += ["-stream_loop", "-1", "-i", str(job.audio)]
    filters = (
        f"[0:v]zoompan=z='1.03+0.025*on/{job.frames}':"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={job.frames}:s={job.width}x{job.height}:fps={job.fps},"
        "format=yuv420p[bg];"
        "[bg][1:v]overlay=0:0:format=auto,"
        f"fade=t=in:st=0:d={_FADE_IN},"
        f"fade=t=out:st={max(0.0, seconds - _FADE_OUT):.3f}:d={_FADE_OUT},"
        "format=yuv420p[v]"
    )
    if job.audio is not None:
        filters += (
            f";[2:a]atrim=0:{seconds:.3f},volume={_MUSIC_VOLUME},"
            f"afade=t=in:st=0:d={_AUDIO_FADE_IN},"
            f"afade=t=out:st={max(0.0, seconds - _AUDIO_FADE_OUT):.3f}:d={_AUDIO_FADE_OUT}[a]"
        )
    command += ["-filter_complex", filters, "-map", "[v]"]
    if job.audio is not None:
        command += ["-map", "[a]", "-c:a", "aac", "-b:a", "128k"]
    command += [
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
    final: Path,
    context: PipelineContext,
    error: Exception,
) -> Artifact:
    """Log one failed item, journal it and mark its artifact failed."""
    logger.bind(file=artifact.item, error=str(error), error_type=type(error).__name__).error(
        "Ролик не собран"
    )
    if context.journal is not None:
        context.journal.failed(context.run_id, profile.name, artifact.item, str(error))
    return _artifact(profile, artifact, final, "failed", str(error))


def _artifact(
    profile: Any,
    planned: Artifact,
    final: Path,
    status: str,
    error: str | None,
    size: int = 0,
) -> Artifact:
    """Describe one produced video as a layer artifact."""
    meta = dict(planned.meta)
    meta.update({"status": status, "error": error, "bytes": size})
    return Artifact(
        item=planned.item,
        profile=profile.name,
        kind=ArtifactKind.VIDEO,
        path=final,
        media_type=_VIDEO_MEDIA_TYPE,
        meta=meta,
    )


__all__ = ["ScriptProducer"]
