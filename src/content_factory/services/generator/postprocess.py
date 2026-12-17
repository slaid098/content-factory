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
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from PIL import Image, ImageOps

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.profile_text import (
    get_text_settings,
    list_checks,
    list_prompt_versions,
    list_prompts,
    pick_topic,
    recent_titles,
    record_title,
    title_key,
)
from content_factory.db.profile_text_records import (
    CheckRecord,
    PromptRecord,
    TextSettings,
    TopicRecord,
)
from content_factory.db.profiles import get_registry_profile
from content_factory.exceptions.errors import LockError
from content_factory.exceptions.generator import (
    GeneratorError,
    ProfileError,
    QaError,
    TextError,
)
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.checks import TextCheckVerdict
from content_factory.schemas.generator.jade import JadeVerdict
from content_factory.schemas.generator.pipeline import ArtifactKind, Layer
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.text import TextProvenance, TextWriter
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
from content_factory.services.generator import media, overlay, profile_checks, qa, rotation, texts
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.publish import publish_copy, publish_photo
from content_factory.services.generator.texts import _Gate, _Overlay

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
    verdict: JadeVerdict | TextCheckVerdict | None
    attempts: int
    card_id: str | None = None


def make_text_handler(
    settings: GeneratorSettings,
    *,
    connection: Connection,
    record: Callable[[TextProvenance], None] | None = None,
) -> Callable[[_Profile, QueueItem, Path], Path | None]:
    """Build the per-item text work backed by profile data in the database.

    A saved ``text/<stem>.json`` is reused before any database read, writer or
    judge construction. For a new card the writer model, effort, prompt cards,
    topic pool, checks and title history all come from the database. Writer
    and judge clients are cached for the lifetime of the handler.

    Args:
        settings: Generator settings with the fallback writer and judge models.
        connection: Open connection to the operational database.
        record: Optional sink for the provenance of an accepted card.
    """
    rng = random.Random()  # noqa: S311 — prompt variety, not secrets
    writers: dict[tuple[str, str | None], texts.TextClient] = {}
    judges: dict[tuple[str, str | None], texts.TextClient] = {}

    def writer_for(model: str, effort: str | None) -> texts.TextClient:
        key = (model, effort)
        writer = writers.get(key)
        if writer is None:
            writer = texts.TextClient(settings, model=model, reasoning_effort=effort)
            writers[key] = writer
        return writer

    def judge_for(model: str, effort: str | None) -> TextWriter:
        key = (model, effort)
        judge = judges.get(key)
        if judge is None:
            judge = texts.TextClient(
                settings,
                model=model,
                reasoning_effort=effort,
                temperature=0.0,
            )
            judges[key] = judge
        return judge

    def write(profile: _Profile, item: QueueItem, run_dir: Path) -> None:
        if texts.load_overlay(_text_path(run_dir, item.file)) is not None:
            return
        profile_id = _resolve_text_profile_id(connection, profile)
        text_settings = get_text_settings(connection, profile_id)
        writer_model = _writer_model(text_settings, profile, settings)
        writer_effort = _writer_effort(text_settings, settings)
        write_text_result(
            profile,
            item,
            run_dir,
            writer_for(writer_model, writer_effort),
            None,
            rng,
            settings=settings,
            record=record,
            connection=connection,
            judge_for=judge_for,
            profile_id=profile_id,
            text_settings=text_settings,
            writer_model=writer_model,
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
    *,
    connection: Connection | None = None,
    settings: GeneratorSettings | None = None,
    record: Callable[[TextProvenance], None] | None = None,
    judge_for: Callable[[str, str | None], TextWriter] | None = None,
    profile_id: str | None = None,
    writer_model: str | None = None,
) -> Path:
    """Write the text of one downloaded item and return the saved card path.

    Works for video and photo items alike. An existing ``text/<stem>.json``
    is reused as is, so a killed tick never spends another model call on the
    same item. The database is the only source of prompts, checks and topics.
    """
    return write_text_result(
        profile,
        item,
        run_dir,
        writer,
        gate,
        rng,
        connection=connection,
        settings=settings,
        record=record,
        judge_for=judge_for,
        profile_id=profile_id,
        writer_model=writer_model,
    ).path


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
    connection: Connection | None = None,
    judge_for: Callable[[str, str | None], TextWriter] | None = None,
    profile_id: str | None = None,
    writer_model: str | None = None,
    text_settings: TextSettings | None = None,
) -> WrittenText:
    """Write the card of one item from database-driven profile text data.

    The canonical ``text/<stem>.json`` is written first, then the cursor,
    title and optional provenance sidecar/recorder. A saved card is reused
    before any database read, writer, judge, topic pick or cursor change.

    Args:
        profile: Loaded profile whose text data lives in the database.
        item: Journal row of the downloaded item.
        run_dir: Run directory that holds ``text/``.
        writer: Text model port of the writer.
        gate: Legacy argument kept for signature compatibility; checks come
            from the database.
        rng: Random source for prompt options.
        settings: Generator settings with endpoint and fallback models.
        record: Optional sink for the provenance of a freshly accepted card.
        connection: Open connection to the operational database.
        judge_for: Factory returning a judge port for model and effort.
        profile_id: Database profile id; resolved from the registry when absent.
        writer_model: Resolved writer model name; computed when absent.
        text_settings: Already loaded ``profile_text_settings`` row.

    Returns:
        Saved path, accepted card, its first verdict and writer call count.
    """
    del gate
    path = _text_path(run_dir, item.file)
    saved = texts.load_overlay(path)
    if saved is not None:
        return WrittenText(path=path, overlay=saved, verdict=None, attempts=0)
    owned = connection is None
    active_connection = _profile_connection(profile) if connection is None else connection
    try:
        db_profile_id = (
            _resolve_text_profile_id(active_connection, profile)
            if profile_id is None
            else profile_id
        )
        if text_settings is None:
            text_settings = get_text_settings(active_connection, db_profile_id)
        resolved_writer_model = writer_model
        if resolved_writer_model is None:
            fallback_model = getattr(settings, "model", None) if settings is not None else None
            if text_settings is not None:
                resolved_writer_model = (
                    text_settings.writer_model or profile.text_model or fallback_model or ""
                )
            else:
                resolved_writer_model = profile.text_model or fallback_model or ""
        cards = tuple(
            list_prompts(active_connection, db_profile_id, role="text", enabled_only=True)
        )
        if not cards:
            raise ProfileError(f"у профиля {profile.name} нет текстовых карточек")
        cursor_path = _text_cursor_path(run_dir)
        card = _select_text_card(cards, cursor_path)
        if card is None:
            raise ProfileError(f"у профиля {profile.name} нет текстовых карточек")
        body = card.body.strip()
        topic: TopicRecord | None = None
        if "{{topic}}" in body:
            topic = pick_topic(active_connection, db_profile_id)
            if topic is None:
                raise ProfileError(
                    f"у профиля {profile.name} нет активных тем для плейсхолдера {{{{topic}}}}"
                )
            body = body.replace("{{topic}}", topic.text)
        checks = tuple(
            _to_profile_check(check)
            for check in list_checks(
                active_connection,
                db_profile_id,
                stage="text",
                enabled_only=True,
            )
        )
        effective_judge_for = judge_for if judge_for is not None else _default_judge_for(settings)
        recent_keys = _title_key_set(recent_titles(active_connection, db_profile_id))
        outcome = _generate_card(
            profile,
            item,
            run_dir,
            writer,
            rng,
            prompt=body,
            checks=checks,
            judge_for=effective_judge_for,
            default_model=getattr(settings, "judge_model", None),
            default_effort=getattr(settings, "judge_reasoning_effort", None),
            recent_keys=recent_keys,
        )
        title = _title(outcome.overlay) or None
        title_k = _safe_title_key(title) if title is not None else None
        texts.save_overlay(path, outcome.overlay)
        _advance_text_cursor(
            cards,
            card,
            cursor_path=cursor_path,
            run_id=str(getattr(item, "run_id", run_dir.name)),
            profile_name=profile.name,
        )
        if title is not None and title_k is not None:
            record_title(
                active_connection,
                db_profile_id,
                title,
                source="text",
                run_id=getattr(item, "run_id", None),
                file=getattr(item, "file", None),
            )
        provenance = _provenance(
            profile,
            item,
            outcome,
            writer_model=resolved_writer_model,
            checks=checks,
            card=card,
            prompt_version=_prompt_version(active_connection, card),
            topic=topic,
            title=title,
        )
        _write_meta(_meta_path(run_dir, item.file), provenance)
        if record is not None:
            record(provenance)
        return WrittenText(
            path=path,
            overlay=outcome.overlay,
            verdict=outcome.verdict,
            attempts=outcome.attempts,
            card_id=card.card_id,
        )
    finally:
        if owned:
            active_connection.close()


def _profile_connection(profile: _Profile) -> Connection:
    """Open the operational database next to the profile directory."""
    directory = getattr(profile, "dir", None)
    if not isinstance(directory, Path):
        raise ProfileError(f"у профиля {profile.name} неизвестен каталог данных")
    data_dir = directory.parents[2] if len(directory.parents) >= 3 else directory.parent
    from content_factory.db.connection import connect

    return connect(data_dir / DB_DIR / DB_FILENAME)


def _resolve_text_profile_id(connection: Connection, profile: _Profile) -> str:
    """Resolve the canonical database profile id used by profile text tables."""
    registry = get_registry_profile(connection, profile.name)
    if registry is None:
        return profile.name
    canonical = registry.canonical_id or registry.profile_id
    if canonical == profile.name:
        return canonical
    if not list_prompts(connection, canonical, role="text", enabled_only=True) and list_prompts(
        connection, profile.name, role="text", enabled_only=True
    ):
        return profile.name
    return canonical


def _writer_model(
    text_settings: TextSettings,
    profile: _Profile,
    settings: GeneratorSettings,
) -> str:
    """Resolve the writer model from DB settings, profile and generator settings."""
    return text_settings.writer_model or profile.text_model or settings.model


def _writer_effort(text_settings: TextSettings, settings: GeneratorSettings) -> str | None:
    """Resolve the writer reasoning effort from DB settings or generator settings."""
    return text_settings.writer_reasoning_effort or getattr(settings, "reasoning_effort", None)


def _to_profile_check(record: CheckRecord) -> ProfileCheck:
    """Convert a stored check row into the engine check descriptor."""
    return ProfileCheck(
        id=record.check_id,
        kind=record.kind,
        enabled=record.enabled,
        stage=record.stage,
        params=dict(record.params),
        artifact=record.artifact,
        thresholds=dict(record.thresholds),
        prompt=record.prompt,
        criteria=tuple(record.criteria),
        floors=dict(record.floors),
        pass_score=record.pass_score,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        frames=record.frames,
        attempts=record.attempts,
        timeout_seconds=record.timeout_seconds,
        name=record.name,
        description=record.description,
    )


def _default_judge_for(
    settings: GeneratorSettings | None,
) -> Callable[[str, str | None], TextWriter] | None:
    """Build a cached judge factory for direct callers without make_text_handler."""
    if settings is None:
        return None
    judges: dict[tuple[str, str | None], TextWriter] = {}

    def judge_for(model: str, effort: str | None) -> TextWriter:
        key = (model, effort)
        judge = judges.get(key)
        if judge is None:
            judge = texts.TextClient(
                settings,
                model=model,
                reasoning_effort=effort,
                temperature=0.0,
            )
            judges[key] = judge
        return judge

    return judge_for


def _text_cursor_path(run_dir: Path) -> Path:
    """Return the per-profile text cursor next to the run directory."""
    return run_dir.parent / rotation.TEXT_ROTATION_FILENAME


def _select_text_card(
    cards: tuple[PromptRecord, ...],
    cursor_path: Path,
) -> PromptRecord | None:
    """Pick the next text card, normalizing a cursor after card edits."""
    if not cards:
        return None
    state = rotation.read_text_cursor_state(cursor_path)
    next_id = rotation.resolve_text_card_id(tuple(card.card_id for card in cards), state)
    return next((card for card in cards if card.card_id == next_id), cards[0])


def _advance_text_cursor(
    cards: tuple[PromptRecord, ...],
    card: PromptRecord | None,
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
            card_ids=tuple(entry.card_id for entry in cards),
            card_id=card.card_id,
            run_id=run_id,
        )
    except (OSError, LockError) as ex:
        logger.bind(
            profile=profile_name,
            card_id=card.card_id,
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
    rng: random.Random,
    *,
    prompt: str,
    checks: Sequence[ProfileCheck],
    judge_for: Callable[[str, str | None], TextWriter] | None,
    default_model: str | None,
    default_effort: str | None,
    recent_keys: set[str],
) -> texts.TextOutcome:
    """Generate a card and keep its title distinct in DB and the current run.

    Every generate_outcome call costs writer calls, so attempts are summed.
    Empty or unextractable titles skip the anti-repeat check. A title that is
    still a duplicate after _TITLE_TRIES calls raises TextError and is not
    saved.
    """
    del item
    total = 0
    last_title = ""
    for index in range(_TITLE_TRIES):
        outcome = texts.generate_outcome(
            profile,
            writer,
            checks=checks,
            judge_for=judge_for,
            default_model=default_model,
            default_effort=default_effort,
            rules=prompt,
            rng=rng,
            prompt=prompt,
        )
        total += outcome.attempts
        title = _title(outcome.overlay)
        key = _safe_title_key(title)
        if key is None:
            return replace(outcome, attempts=total)
        if key not in recent_keys and key not in _saved_titles(run_dir):
            return replace(outcome, attempts=total)
        last_title = title
        if index < _TITLE_TRIES - 1:
            logger.bind(profile=profile.name, title=title).warning(
                "Заголовок повторился — ещё текст"
            )
    raise TextError(
        f"заголовок для {profile.name} повторяется после {_TITLE_TRIES} попыток: {last_title}"
    )


def _provenance(
    profile: _Profile,
    item: QueueItem,
    outcome: texts.TextOutcome,
    *,
    writer_model: str,
    checks: Sequence[ProfileCheck],
    card: PromptRecord | None,
    prompt_version: int | None,
    topic: TopicRecord | None,
    title: str | None,
) -> TextProvenance:
    """Build the stored provenance of one freshly accepted card."""
    del profile
    verdicts = outcome.check_verdicts
    first: TextCheckVerdict | JadeVerdict | None
    if verdicts:
        first = verdicts[0]
        check_results = tuple(dict(asdict(verdict)) for verdict in verdicts)
    elif isinstance(outcome.verdict, TextCheckVerdict):
        first = outcome.verdict
        check_results = (dict(asdict(first)),)
    else:
        first = outcome.verdict
        check_results = ()
    judge_model = first.model if isinstance(first, TextCheckVerdict) else None
    rubric_sha256 = _sha256(profile_checks._default_rubric(checks[0])) if checks else None
    return TextProvenance(
        run_id=item.run_id,
        profile=item.profile,
        file=item.file,
        stock_stem=Path(item.file).stem,
        text_json=texts.overlay_json(outcome.overlay),
        writer_model=writer_model,
        judge_model=judge_model,
        prompt_sha256=_sha256(outcome.prompt_text or ""),
        rubric_sha256=rubric_sha256,
        verdict_score=None if first is None else first.score,
        verdict_scores={} if first is None else dict(first.scores),
        verdict_reasons={} if first is None else dict(first.reasons),
        verdict_failed=() if first is None else tuple(first.failed),
        attempts=outcome.attempts,
        created_at=datetime.now(UTC).isoformat(),
        title=title,
        topic_id=None if topic is None else topic.id,
        topic_text=None if topic is None else topic.text,
        prompt_card_id=None if card is None else card.card_id,
        prompt_version=prompt_version,
        check_results=check_results,
    )


def _prompt_version(connection: Connection, card: PromptRecord) -> int | None:
    """Return the latest stored version number of the selected prompt card."""
    versions = list_prompt_versions(connection, card.id)
    return versions[-1].version if versions else None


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
    """Return the normalized title keys of the cards saved in this run."""
    directory = run_dir / _TEXT_DIR
    if not directory.is_dir():
        return set()
    titles: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        if path.name.endswith(_META_SUFFIX):
            continue
        key = _safe_title_key(_title(texts.load_overlay(path)))
        if key is not None:
            titles.add(key)
    return titles


def _title_key_set(titles: Sequence[str]) -> set[str]:
    """Normalize stored title strings into their uniqueness keys."""
    keys: set[str] = set()
    for title in titles:
        key = _safe_title_key(title)
        if key is not None:
            keys.add(key)
    return keys


def _safe_title_key(title: str) -> str | None:
    """Return the normalized title key, or ``None`` for an empty title."""
    if not title.strip():
        return None
    try:
        return title_key(title)
    except ValueError:
        return None


def _title(card: _Overlay | None) -> str:
    """Return the first block of a card as its display title."""
    if card is None or not card.blocks:
        return ""
    return " ".join(card.blocks[0].lines).strip()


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
