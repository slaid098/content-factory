"""Local steps of a generated source: text card and final assembly.

Generation ends at a downloaded source. These functions run later, each in
its own scheduled queue tick, and never rent a server. A transient failure is
raised to the caller, which returns the item to its queue; a missing source is
reported as :class:`MissingSource` because no retry can restore it.

Video and photo items share the text step. The assembly step dispatches by the
content type of the journal row: a video is mixed with its card and music, a
photo is rendered over its background together with its caption sidecar.
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from PIL import Image, ImageOps

from content_factory.exceptions.errors import LockError
from content_factory.exceptions.generator import GeneratorError, ProfileError, QaError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.jade import JadeVerdict
from content_factory.schemas.generator.pipeline import ArtifactKind, Layer
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.text import TextProvenance, TextWriter
from content_factory.schemas.profiles.prompt_library import LibraryCard
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
from content_factory.services import production
from content_factory.services.generator import jade, media, overlay, qa, rotation, texts
from content_factory.services.generator.profiles import _Profile, text_prompt
from content_factory.services.generator.publish import publish_copy, publish_photo
from content_factory.services.generator.texts import _Gate, _Overlay
from content_factory.utils.prompt_library import read_text_cards

_TEXT_DIR = "text"
_FINAL_DIR = "final"
_META_SUFFIX = ".meta.json"
_JPEG_QUALITY = 90
_MAX_CAPTION_BYTES = 4096
_TITLE_TRIES = 3

if TYPE_CHECKING:
    from content_factory.config.settings import GeneratorSettings


class MissingSource(GeneratorError):
    """The downloaded source of an item is gone and cannot be regenerated here."""


@dataclass(frozen=True, slots=True)
class WrittenText:
    """Outcome of the text step for one item.

    ``attempts`` is zero when an already saved card was reused: no writer call
    happened in this tick. ``card_id`` names the text card that drove the
    generation, or is ``None`` for a reused card.
    """

    path: Path
    overlay: _Overlay
    verdict: JadeVerdict | None
    attempts: int
    card_id: str | None = None


def make_text_handler(
    settings: GeneratorSettings,
    *,
    record: Callable[[TextProvenance], None] | None = None,
    require_gate: bool = False,
) -> Callable[[_Profile, QueueItem, Path], Path | None]:
    """Build the per-item text work with a writer, judge and random source.

    The writer model is ``GENERATOR_MODEL`` unless the profile names its own
    ``text_model``. The judge model is ``GENERATOR_JUDGE_MODEL`` unless the
    profile names its own ``jade.model``; one client per model is cached for
    the whole handler. The optional *record* receives the provenance of a
    freshly accepted card exactly once; a reused card calls neither the model
    nor the recorder.

    Args:
        settings: Generator settings with the writer and judge models.
        record: Optional sink for the provenance of an accepted card.
        require_gate: Keep the judge gate for every profile, even when its
            ``jade`` key is absent or ``false``. The text step of a pipeline
            that declares the ``text`` block always passes ``True``: a text
            card without a passed verdict never reaches the stock.
    """
    default_writer = texts.TextClient(settings)
    default_judge = texts.TextClient(settings, model=settings.judge_model, temperature=0.0)
    rng = random.Random()  # noqa: S311 — prompt variety, not secrets
    writers: dict[str, texts.TextClient] = {}
    judges: dict[str, texts.TextClient] = {}

    def writer_for(profile: _Profile) -> texts.TextClient:
        model = profile.text_model
        if model is None or model == settings.model:
            return default_writer
        writer = writers.get(model)
        if writer is None:
            writer = texts.TextClient(settings, model=model)
            writers[model] = writer
        return writer

    def judge_for(profile: _Profile) -> TextWriter:
        gate = profile.jade
        model = gate.model if gate is not None else None
        if model is None or model == settings.judge_model:
            return default_judge
        judge = judges.get(model)
        if judge is None:
            judge = texts.TextClient(settings, model=model, temperature=0.0)
            judges[model] = judge
        return judge

    def write(profile: _Profile, item: QueueItem, run_dir: Path) -> None:
        gate = (
            jade.card_gate(profile, judge_for(profile))
            if require_gate or profile.jade is not None
            else None
        )
        write_text_result(
            profile,
            item,
            run_dir,
            writer_for(profile),
            gate,
            rng,
            settings=settings,
            record=record,
        )

    return write


def make_assembly_handler(
    data_dir: Path,
) -> Callable[[_Profile, QueueItem, Path], Path | None]:
    """Build the per-item assembly work with one random source."""
    rng = random.Random()  # noqa: S311 — music variety, not secrets

    def assemble_one(profile: _Profile, item: QueueItem, run_dir: Path) -> Path:
        if item.type == ContentType.VIDEO.value:
            return assemble_video(profile, item, run_dir, rng, data_dir)
        if item.type == ContentType.PHOTO.value:
            return assemble_photo(profile, item, run_dir, data_dir)
        raise ProfileError(f"у ролика {item.file} неизвестный тип контента {item.type!r}")

    return assemble_one


def write_text(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    writer: TextWriter,
    gate: _Gate | None,
    rng: random.Random,
) -> Path:
    """Write the text of one downloaded item and save it.

    Works for video and photo items alike. An existing ``text/<stem>.json``
    is reused as is, so a killed tick never spends another model call on the
    same item. The internal attempts of :func:`texts.generate_outcome` stay
    the budget of one pass: when they run out the error reaches the caller and
    the item returns to the queue. This wrapper keeps the old signature and
    only writes the canonical card; :func:`write_text_result` also writes the
    provenance sidecar and reports the verdict.

    Args:
        profile: Loaded profile whose prompt drives the model.
        item: Journal row of the downloaded item.
        run_dir: Run directory that holds ``text/``.
        writer: Text model port.
        gate: Jade gate of a profile with the gate enabled, or ``None``.
        rng: Random source for prompt options.

    Returns:
        Path of the saved ``text/<stem>.json``.

    Raises:
        GeneratorError: The model, the Jade gate or the file write failed.
    """
    return write_text_result(profile, item, run_dir, writer, gate, rng).path


def write_text_result(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    writer: TextWriter,
    gate: _Gate | None,
    rng: random.Random,
    *,
    settings: GeneratorSettings | None = None,
    record: Callable[[TextProvenance], None] | None = None,
) -> WrittenText:
    """Write the card of one item and, when asked, its provenance.

    Works for video and photo items alike. The canonical ``text/<stem>.json``
    is written first, then ``text/<stem>.meta.json`` and finally the optional
    recorder receives the row for the database. A sidecar write error is
    logged and never fails the item. With *settings* the provenance carries
    the writer and judge models; without them only the card is written, which
    keeps the old :func:`write_text` behavior.

    Args:
        profile: Loaded profile whose prompt drives the model.
        item: Journal row of the downloaded item.
        run_dir: Run directory that holds ``text/``.
        writer: Text model port.
        gate: Jade gate of a profile with the gate enabled, or ``None``.
        rng: Random source for prompt options.
        settings: Generator settings that name the fallback models.
        record: Optional sink for the provenance of a freshly accepted card.

    Returns:
        Saved path, accepted card, its verdict and the writer call count.

    Raises:
        GeneratorError: The model, the Jade gate or the canonical card write
            failed.
    """
    path = _text_path(run_dir, item.file)
    saved = texts.load_overlay(path)
    if saved is not None:
        return WrittenText(path=path, overlay=saved, verdict=None, attempts=0)
    cards = _text_cards(profile)
    cursor_path = _text_cursor_path(run_dir)
    card = _select_text_card(cards, cursor_path)
    outcome = _generate_card(profile, item, run_dir, writer, gate, rng, card=card)
    texts.save_overlay(path, outcome.overlay)
    _advance_text_cursor(
        cards,
        card,
        cursor_path=cursor_path,
        run_id=getattr(item, "run_id", run_dir.name),
        profile_name=profile.name,
    )
    if settings is not None:
        provenance = _provenance(settings, profile, item, outcome)
        _write_meta(_meta_path(run_dir, item.file), provenance)
        if record is not None:
            record(provenance)
    return WrittenText(
        path=path,
        overlay=outcome.overlay,
        verdict=outcome.verdict,
        attempts=outcome.attempts,
        card_id=None if card is None else card.id,
    )


def _text_cards(profile: _Profile) -> tuple[LibraryCard, ...]:
    """Read the current text cards of a profile from disk."""
    directory = getattr(profile, "dir", None)
    if not isinstance(directory, Path):
        return ()
    return read_text_cards(directory)


def _text_cursor_path(run_dir: Path) -> Path:
    """Return the per-profile text cursor next to the run directory."""
    return run_dir.parent / rotation.TEXT_ROTATION_FILENAME


def _select_text_card(
    cards: tuple[LibraryCard, ...],
    cursor_path: Path,
) -> LibraryCard | None:
    """Pick the next text card, normalizing a cursor after card edits."""
    if not cards:
        return None
    state = rotation.read_text_cursor_state(cursor_path)
    next_id = rotation.resolve_text_card_id(tuple(card.id for card in cards), state)
    return next((card for card in cards if card.id == next_id), cards[0])


def _advance_text_cursor(
    cards: tuple[LibraryCard, ...],
    card: LibraryCard | None,
    *,
    cursor_path: Path,
    run_id: str,
    profile_name: str,
) -> None:
    """Save the next text card after a successful accepted generation."""
    if card is None or not cards:
        return
    try:
        rotation.advance_text_cursor(
            cursor_path,
            card_ids=tuple(entry.id for entry in cards),
            card_id=card.id,
            run_id=run_id,
        )
    except (OSError, LockError) as ex:
        logger.bind(
            profile=profile_name,
            card_id=card.id,
            error=str(ex),
            error_type=type(ex).__name__,
        ).warning(
            "Курсор текстовых карточек не обновлён — следующий запуск может повторить карточку"
        )


def _generate_card(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    writer: TextWriter,
    gate: _Gate | None,
    rng: random.Random,
    *,
    card: LibraryCard | None = None,
) -> texts.TextOutcome:
    """Generate one card, keeping script titles distinct within the run.

    The old script producer asked again when the first block repeated a title
    already saved in the run. Vast and photo items keep a single model call.
    The attempts of every writer call are summed, because each one costs
    money and belongs to the accepted card of the item.
    """
    prompt = None if card is None else card.body.strip()
    effective_gate = gate
    if gate is not None and prompt is not None:
        effective_gate = jade.bind_gate_rules(gate, prompt)
    outcome = texts.generate_outcome(
        profile,
        writer,
        gate=effective_gate,
        rng=rng,
        prompt=prompt,
    )
    if item.producer != production.SCRIPT_PRODUCER:
        return outcome
    used_titles = _saved_titles(run_dir)
    total = outcome.attempts
    for _ in range(_TITLE_TRIES - 1):
        title = _title(outcome.overlay)
        if not title or title not in used_titles:
            return replace(outcome, attempts=total)
        logger.bind(profile=profile.name, title=title).warning("Заголовок повторился — ещё текст")
        outcome = texts.generate_outcome(
            profile,
            writer,
            gate=effective_gate,
            rng=rng,
            prompt=prompt,
        )
        total += outcome.attempts
    return replace(outcome, attempts=total)


def _provenance(
    settings: GeneratorSettings,
    profile: _Profile,
    item: QueueItem,
    outcome: texts.TextOutcome,
) -> TextProvenance:
    """Build the stored provenance of one freshly accepted card."""
    verdict = outcome.verdict
    judge_enabled = verdict is not None
    gate = profile.jade
    judge_model = None
    rubric_sha256 = None
    if judge_enabled:
        model = gate.model if gate is not None else None
        judge_model = model or settings.judge_model
        rubric_sha256 = _sha256(jade.rubric_text(profile))
    return TextProvenance(
        run_id=item.run_id,
        profile=item.profile,
        file=item.file,
        stock_stem=Path(item.file).stem,
        text_json=texts.overlay_json(outcome.overlay),
        writer_model=profile.text_model or settings.model,
        judge_model=judge_model,
        prompt_sha256=_sha256(outcome.prompt_text or text_prompt(profile)),
        rubric_sha256=rubric_sha256,
        verdict_score=None if verdict is None else verdict.score,
        verdict_scores={} if verdict is None else dict(verdict.scores),
        verdict_reasons={} if verdict is None else dict(verdict.reasons),
        verdict_failed=() if verdict is None else verdict.failed,
        attempts=outcome.attempts,
        created_at=datetime.now(UTC).isoformat(),
    )


def _write_meta(path: Path, provenance: TextProvenance) -> None:
    """Write the provenance sidecar, logging a write error without failing."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(provenance), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as ex:
        logger.bind(path=str(path), error=str(ex), error_type=type(ex).__name__).warning(
            "Sidecar provenance текста не записан"
        )


def _sha256(text: str) -> str:
    """Return the hex SHA-256 of a UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _saved_titles(run_dir: Path) -> set[str]:
    """Return the normalised titles of the cards saved in this run."""
    directory = run_dir / _TEXT_DIR
    if not directory.is_dir():
        return set()
    titles: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        if path.name.endswith(_META_SUFFIX):
            continue
        title = _title(texts.load_overlay(path))
        if title:
            titles.add(title)
    return titles


def _title(card: _Overlay | None) -> str:
    """Return the normalised first block of a card as its title."""
    if card is None or not card.blocks:
        return ""
    return " ".join(card.blocks[0].lines).strip().casefold()


def assemble_video(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    rng: random.Random,
    data_root: Path,
) -> Path:
    """Mix or encode the source, check the mp4 and publish it.

    A profile with a ``text`` block mixes its card over the source; a profile
    without one publishes the source itself, with the same music policy. A
    final mp4 that already passes the declared checks is reused, so a
    publication failure after encoding does not encode the video again.
    Publication is idempotent: an already published file with the same
    content is accepted and never duplicated.

    Args:
        profile: Loaded profile with the video layer and its QA checks.
        item: Journal row in ``text_ready`` with a source path.
        run_dir: Run directory that holds ``text/`` and ``final/``.
        rng: Random source for the music choice.
        data_root: Root ``app_data`` directory of the stock.

    Returns:
        Path of the final mp4 in ``final/``.

    Raises:
        MissingSource: The downloaded source is gone.
        GeneratorError: The declared text card is missing, the source cannot
            be mixed, a declared QA check rejected the final, or publication
            failed.
    """
    source = _source(item)
    if profile.method is ProductionMethod.UNIQUEIZATION:
        return _assemble_uniq(profile, item, run_dir, source, data_root)
    if item.frames is None:
        raise GeneratorError(f"у ролика {item.file} не задано число кадров")
    layer = _video_layer(profile)
    card = None
    if PipelineBlock.TEXT in profile.pipeline:
        card = texts.load_overlay(_text_path(run_dir, item.file))
        if card is None:
            raise GeneratorError(f"нет текста ролика {item.file}: {_text_path(run_dir, item.file)}")
    final = run_dir / _FINAL_DIR / item.file
    expected = media.video_seconds(item.frames, profile.fps)
    info = _checked_final(profile, layer, final, expected)
    if info is None:
        audio = _choose_audio(profile, item, run_dir, rng)
        if card is None:
            overlay.mix_music(source, final, audio)
        else:
            overlay.mix(profile, card, source, final, audio)
        info = qa.check_declared(
            layer.checks,
            final,
            expected,
            expect_audio=bool(profile.audio_tracks),
        )
    publish_copy(profile, item, final, data_root)
    logger.bind(file=item.file, duration=round(info.duration, 2)).info("Ролик собран")
    return final


def _assemble_uniq(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    source: Path,
    data_root: Path,
) -> Path:
    """Assemble a uniq copy from its probed source and optional text card.

    The source facts come from ffprobe, not from generator geometry. Without
    a ``text`` block the copy is published as is; with one the accepted card
    is drawn over it and the original audio track is kept.
    """
    info = media.probe(source)
    if info is None or info.width <= 0 or info.height <= 0 or info.duration <= 0:
        raise GeneratorError(f"не удалось прочитать исходник uniq {source}")
    final = run_dir / _FINAL_DIR / item.file
    expected = info.duration
    if not _uniq_final_is_reusable(profile, final, expected, info.has_audio):
        card = texts.load_overlay(_text_path(run_dir, item.file))
        sized = replace(
            profile,
            width=info.width,
            height=info.height,
            fps=0,
            frames=0,
        )
        if PipelineBlock.TEXT in profile.pipeline:
            if card is None:
                raise GeneratorError(
                    f"нет проверенного текста ролика {item.file}: {_text_path(run_dir, item.file)}"
                )
            overlay.mix(sized, card, source, final, None, keep_audio=True)
        else:
            _copy_source(source, final)
        qa.check_declared(
            ("mp4",),
            final,
            expected,
            expect_audio=info.has_audio,
        )
    publish_copy(profile, item, final, data_root)
    logger.bind(file=item.file, duration=round(info.duration, 2)).info("Uniq ролик собран")
    return final


def _uniq_final_is_reusable(
    profile: _Profile,
    final: Path,
    expected: float,
    has_audio: bool,
) -> bool:
    """Return whether a finished uniq mp4 already passes the mp4 check."""
    if not final.is_file():
        return False
    try:
        qa.check_declared(("mp4",), final, expected, expect_audio=has_audio)
    except QaError as ex:
        logger.bind(file=final.name, error=str(ex), error_type=type(ex).__name__).warning(
            "Готовый uniq mp4 не прошёл проверку — будет собран заново"
        )
        return False
    return True


def _copy_source(source: Path, final: Path) -> None:
    """Copy a uniq source to its final path atomically."""
    final.parent.mkdir(parents=True, exist_ok=True)
    temporary = final.with_name(f".{final.name}.tmp")
    try:
        shutil.copyfile(source, temporary)
        temporary.replace(final)
    except OSError as ex:
        temporary.unlink(missing_ok=True)
        raise GeneratorError(f"не удалось сохранить uniq-копию {final}: {ex}") from ex


def assemble_photo(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    data_root: Path,
) -> Path:
    """Render the text card over the background, check the JPEG and publish it.

    The caption of the sidecar is the same saved text the card is drawn from,
    so the assembly never calls the model. A background source is optional: a
    profile without one gets the opaque canvas of its style. A final JPEG whose
    sidecar matches the saved text is reused; a complete pair without the saved
    text is accepted as is, because the sidecar already describes the image.
    Publication is idempotent.

    Args:
        profile: Loaded photo profile with frame size, style and QA checks.
        item: Journal row in ``text_ready`` with an optional source path.
        run_dir: Run directory that holds ``text/`` and ``final/``.
        data_root: Root ``app_data`` directory of the stock.

    Returns:
        Path of the final JPEG in ``final/``.

    Raises:
        MissingSource: The recorded background source is gone.
        GeneratorError: The text is missing and the final pair is incomplete,
            the card cannot be rendered or the publication failed.
        QaError: The image check rejected the final photo.
    """
    text_path = _text_path(run_dir, item.file)
    card = texts.load_overlay(text_path)
    caption = None if card is None else _checked_caption(card)
    final = run_dir / _FINAL_DIR / item.file
    if not _photo_pair_is_reusable(profile, final, caption):
        if card is None or caption is None:
            raise GeneratorError(f"нет текста фото {item.file}: {text_path}")
        background = _photo_background(profile, item)
        _render_photo(profile, card, background, final)
        _write_sidecar(final, caption)
        reason = qa.check_image(final, profile.width, profile.height)
        if reason is not None:
            raise QaError(reason)
    publish_photo(profile, final, data_root)
    logger.bind(file=item.file).info("Фото собрано")
    return final


def _source(item: QueueItem) -> Path:
    """Return the recorded source file or raise :class:`MissingSource`."""
    if not item.source_path:
        raise MissingSource(f"у ролика {item.file} не записан исходник")
    path = Path(item.source_path)
    if not path.is_file():
        raise MissingSource(f"исходник не найден: {path}")
    return path


def _video_layer(profile: _Profile) -> Layer:
    """Return the video layer of the profile that owns the final mp4.

    Raises:
        ProfileError: The recipe has no video layer.
    """
    for layer in profile.production:
        if layer.output is ArtifactKind.VIDEO:
            return layer
    raise ProfileError(f"у профиля {profile.name} нет видео-слоя")


def _text_path(run_dir: Path, file: str) -> Path:
    """Return ``text/<stem>.json`` of one item."""
    return run_dir / _TEXT_DIR / f"{Path(file).stem}.json"


def _meta_path(run_dir: Path, file: str) -> Path:
    """Return ``text/<stem>.meta.json`` of one item."""
    return run_dir / _TEXT_DIR / f"{Path(file).stem}{_META_SUFFIX}"


def _checked_final(
    profile: _Profile,
    layer: Layer,
    final: Path,
    expected: float,
) -> media._MediaInfo | None:
    """Return the facts of a reusable final, or ``None`` when it must be remade."""
    if not final.is_file():
        return None
    try:
        return qa.check_declared(
            layer.checks,
            final,
            expected,
            expect_audio=bool(profile.audio_tracks),
        )
    except QaError as ex:
        logger.bind(file=final.name, error=str(ex), error_type=type(ex).__name__).warning(
            "Готовый mp4 не прошёл проверку — будет собран заново"
        )
        return None


def _choose_audio(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    rng: random.Random,
) -> Path | None:
    """Reuse the saved music choice of an item or pick a new one."""
    if not profile.audio_tracks:
        return None
    path = run_dir / _TEXT_DIR / f"{Path(item.file).stem}.audio"
    if path.is_file():
        saved = path.read_text(encoding="utf-8").strip()
        if not saved:
            return None
        candidate = Path(saved)
        if candidate.is_file():
            return candidate
    audio = rng.choice(profile.audio_tracks)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{audio}\n", encoding="utf-8")
    return audio


def _photo_is_reusable(profile: _Profile, final: Path) -> bool:
    """Return True when a finished JPEG already passes the image check."""
    if not final.is_file():
        return False
    reason = qa.check_image(final, profile.width, profile.height)
    if reason is None:
        return True
    logger.bind(file=final.name, error=reason).warning(
        "Готовое фото не прошло проверку — будет собрано заново"
    )
    return False


def _photo_pair_is_reusable(
    profile: _Profile,
    final: Path,
    caption: str | None,
) -> bool:
    """Return True when the JPEG and sidecar already form the desired pair.

    ``caption=None`` means the saved text is gone: a complete pair is accepted
    as is, because its sidecar already describes the image. A missing or
    unreadable sidecar, or a caption different from the saved text, forces a
    new render so the JPEG never keeps old text under a new caption.
    """
    if not _photo_is_reusable(profile, final):
        return False
    saved = _sidecar_caption(final)
    if saved is None:
        logger.bind(file=final.name).warning("У готового фото нет подписи — будет собрано заново")
        return False
    if caption is not None and saved != caption:
        logger.bind(file=final.name).warning(
            "Подпись не совпадает с сохранённым текстом — фото будет собрано заново"
        )
        return False
    return True


def _sidecar_caption(final: Path) -> str | None:
    """Return the caption stored next to *final*, or None when it is unreadable."""
    sidecar = final.with_suffix(".json")
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    text = payload.get("text")
    return text if isinstance(text, str) else None


def _photo_background(profile: _Profile, item: QueueItem) -> Image.Image:
    """Return the recorded background or the opaque canvas of the profile.

    Raises:
        MissingSource: The row records a source that is no longer on disk.
        GeneratorError: The recorded image cannot be read.
    """
    if not item.source_path:
        return _canvas(profile)
    source = Path(item.source_path)
    if not source.is_file():
        raise MissingSource(f"исходник не найден: {source}")
    try:
        with Image.open(source) as image:
            background = image.convert("RGB")
    except Image.DecompressionBombError as ex:
        raise GeneratorError(f"слишком большое изображение фона: {source}") from ex
    except (OSError, ValueError) as ex:
        raise GeneratorError(f"не удалось прочитать фон {source}: {ex}") from ex
    if background.size != (profile.width, profile.height):
        background = ImageOps.fit(background, (profile.width, profile.height))
    return background


def _canvas(profile: _Profile) -> Image.Image:
    """Draw the opaque background colour of the profile card.

    Raises:
        GeneratorError: The configured colour is not a valid image colour.
    """
    try:
        return Image.new("RGB", (profile.width, profile.height), profile.style.text_bg_color)
    except (ValueError, OSError) as ex:
        raise GeneratorError(f"неверный цвет фона {profile.style.text_bg_color!r}: {ex}") from ex


def _render_photo(
    profile: _Profile,
    card: _Overlay,
    background: Image.Image,
    final: Path,
) -> None:
    """Draw the card over the background and save the RGB JPEG atomically.

    Raises:
        GeneratorError: The card renderer or the JPEG writer failed.
    """
    try:
        image = overlay.render_card(profile, card)
        if image.mode != "RGBA":
            image = image.convert("RGBA")
        result = background.copy()
        result.paste(image, (0, 0), image)
    except (OSError, ValueError) as ex:
        raise GeneratorError(f"не удалось нарисовать карточку: {ex}") from ex
    final.parent.mkdir(parents=True, exist_ok=True)
    temporary = final.with_name(f".{final.name}.tmp")
    try:
        result.save(temporary, format="JPEG", quality=_JPEG_QUALITY)
        temporary.replace(final)
    except OSError as ex:
        temporary.unlink(missing_ok=True)
        raise GeneratorError(f"не удалось сохранить JPEG {final}: {ex}") from ex


def _caption(card: _Overlay) -> str:
    """Join every line of every block into the post text."""
    return "\n".join(line for block in card.blocks for line in block.lines)


def _checked_caption(card: _Overlay) -> str:
    """Return the caption only when it is valid UTF-8 within the size limit.

    Raises:
        GeneratorError: The caption contains a lone surrogate or is longer
            than ``_MAX_CAPTION_BYTES`` UTF-8 bytes.
    """
    caption = _caption(card)
    try:
        size = len(caption.encode("utf-8"))
    except UnicodeEncodeError as ex:
        raise GeneratorError("текст поста не кодируется в UTF-8") from ex
    if size > _MAX_CAPTION_BYTES:
        raise GeneratorError(f"текст поста больше {_MAX_CAPTION_BYTES} байт UTF-8: {size}")
    return caption


def _write_sidecar(final: Path, caption: str) -> None:
    """Serialize and encode ``{"text": caption}`` before opening the file.

    Raises:
        GeneratorError: The caption cannot be encoded as UTF-8.
    """
    try:
        payload = (json.dumps({"text": caption}, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
    except UnicodeEncodeError as ex:
        raise GeneratorError("текст поста не кодируется в UTF-8") from ex
    sidecar = final.with_suffix(".json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    temporary = sidecar.with_name(f".{sidecar.name}.tmp")
    try:
        temporary.write_bytes(payload)
        temporary.replace(sidecar)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


__all__ = [
    "MissingSource",
    "WrittenText",
    "assemble_photo",
    "assemble_video",
    "make_assembly_handler",
    "make_text_handler",
    "write_text",
    "write_text_result",
]
