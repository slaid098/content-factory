"""Local steps of a generated source: text card and final assembly.

Generation ends at a downloaded source. These functions run later, each in
its own scheduled queue tick, and never rent a server. A transient failure is
raised to the caller, which returns the item to its queue; a missing source is
reported as :class:`MissingSource` because no retry can restore it.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.exceptions.generator import GeneratorError, QaError
from content_factory.schemas.generator.pipeline import Layer
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.text import TextWriter
from content_factory.services.generator import jade, media, overlay, qa, texts
from content_factory.services.generator.profiles import _Profile, vast_layer
from content_factory.services.generator.publish import publish_stock
from content_factory.services.generator.texts import _Gate

_TEXT_DIR = "text"
_FINAL_DIR = "final"

if TYPE_CHECKING:
    from content_factory.config.settings import GeneratorSettings


class MissingSource(GeneratorError):
    """The downloaded source of an item is gone and cannot be regenerated here."""


def make_text_handler(
    settings: GeneratorSettings,
) -> Callable[[_Profile, QueueItem, Path], Path | None]:
    """Build the per-item text work with one writer, judge and random source."""
    writer = texts.TextClient(settings)
    judge = texts.TextClient(settings, model=settings.judge_model, temperature=0.0)
    rng = random.Random()  # noqa: S311 — prompt variety, not secrets

    def write(profile: _Profile, item: QueueItem, run_dir: Path) -> None:
        gate = jade.card_gate(profile, judge) if profile.jade else None
        write_text(profile, item, run_dir, writer, gate, rng)

    return write


def make_assembly_handler(
    data_dir: Path,
) -> Callable[[_Profile, QueueItem, Path], Path | None]:
    """Build the per-item assembly work with one random source."""
    rng = random.Random()  # noqa: S311 — music variety, not secrets

    def assemble_one(profile: _Profile, item: QueueItem, run_dir: Path) -> Path:
        return assemble(profile, item, run_dir, rng, data_dir)

    return assemble_one


def write_text(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    writer: TextWriter,
    gate: _Gate | None,
    rng: random.Random,
) -> Path:
    """Write the text card of one downloaded source and save it.

    An existing ``text/<stem>.json`` is reused as is, so a killed tick never
    spends another model call on the same item. The internal attempts of
    :func:`texts.generate_overlay` stay the budget of one pass: when they run
    out the error reaches the caller and the item returns to the queue.

    Args:
        profile: Loaded profile whose prompt drives the model.
        item: Journal row of the downloaded source.
        run_dir: Run directory that holds ``text/``.
        writer: Text model port.
        gate: Jade gate of a ``jade: true`` profile, or ``None``.
        rng: Random source for prompt options.

    Returns:
        Path of the saved ``text/<stem>.json``.

    Raises:
        GeneratorError: The model, the Jade gate or the file write failed.
    """
    path = _text_path(run_dir, item.file)
    saved = texts.load_overlay(path)
    if saved is not None:
        return path
    card = texts.generate_overlay(profile, writer, gate=gate, rng=rng)
    texts.save_overlay(path, card)
    return path


def assemble(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    rng: random.Random,
    data_root: Path,
) -> Path:
    """Mix the source with its text card, check the mp4 and publish it.

    A final mp4 that already passes the declared checks is reused, so a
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
        GeneratorError: The text card is missing, the source cannot be mixed,
            a declared QA check rejected the final, or publication failed.
    """
    source = _source(item)
    if item.frames is None:
        raise GeneratorError(f"у ролика {item.file} не задано число кадров")
    layer = vast_layer(profile)
    card = texts.load_overlay(_text_path(run_dir, item.file))
    if card is None:
        raise GeneratorError(f"нет текста ролика {item.file}: {_text_path(run_dir, item.file)}")
    final = run_dir / _FINAL_DIR / item.file
    expected = media.video_seconds(item.frames, profile.fps)
    info = _checked_final(profile, layer, final, expected)
    if info is None:
        audio = _choose_audio(profile, item, run_dir, rng)
        overlay.mix(profile, card, source, final, audio)
        info = qa.check_declared(
            layer.checks,
            final,
            expected,
            expect_audio=bool(profile.audio_tracks),
        )
    publish_stock(profile, final, data_root)
    logger.bind(file=item.file, duration=round(info.duration, 2)).info("Ролик собран")
    return final


def _source(item: QueueItem) -> Path:
    """Return the recorded source file or raise :class:`MissingSource`."""
    if not item.source_path:
        raise MissingSource(f"у ролика {item.file} не записан исходник")
    path = Path(item.source_path)
    if not path.is_file():
        raise MissingSource(f"исходник не найден: {path}")
    return path


def _text_path(run_dir: Path, file: str) -> Path:
    """Return ``text/<stem>.json`` of one item."""
    return run_dir / _TEXT_DIR / f"{Path(file).stem}.json"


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


__all__ = [
    "MissingSource",
    "assemble",
    "make_assembly_handler",
    "make_text_handler",
    "write_text",
]
