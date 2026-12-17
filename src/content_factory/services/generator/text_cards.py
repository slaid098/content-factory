"""Accepted text cards: title anti-repeat, provenance and sidecar."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.exceptions.generator import TextError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.checks import TextCheckVerdict
from content_factory.schemas.generator.jade import JadeVerdict
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.text import TextProvenance, TextWriter
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.generator import profile_checks, text_data, texts
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.texts import _Overlay

if TYPE_CHECKING:
    from content_factory.config.settings import GeneratorSettings

_TEXT_DIR = "text"
_META_SUFFIX = ".meta.json"
_TITLE_TRIES = 3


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
        key = text_data.safe_title_key(title)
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
    card: text_data._TextCard | None,
    prompt_version: int | None,
    topic: text_data._TextTopic | None,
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
        key = text_data.safe_title_key(_title(texts.load_overlay(path)))
        if key is not None:
            titles.add(key)
    return titles


def _title(card: _Overlay | None) -> str:
    """Return the first block of a card as its display title."""
    if card is None or not card.blocks:
        return ""
    return " ".join(card.blocks[0].lines).strip()


def _generate_for(
    profile: _Profile,
    item: QueueItem,
    run_dir: Path,
    writer: TextWriter,
    rng: random.Random,
    connection: Connection,
    profile_id: str,
    prompt: str,
    checks: tuple[ProfileCheck, ...],
    judge_for: Callable[[str, str | None], TextWriter] | None,
    settings: GeneratorSettings | None,
) -> texts.TextOutcome:
    """Generate a card with database recent titles guarding its title."""
    recent_keys = text_data.title_key_set(text_data.load_recent_titles(connection, profile_id))
    return _generate_card(
        profile,
        item,
        run_dir,
        writer,
        rng,
        prompt=prompt,
        checks=checks,
        judge_for=judge_for,
        default_model=getattr(settings, "judge_model", None),
        default_effort=getattr(settings, "judge_reasoning_effort", None),
        recent_keys=recent_keys,
    )


def _resolve_writer_model(
    profile: _Profile,
    settings: GeneratorSettings | None,
    options: text_data._TextOptions,
    writer_model: str | None,
) -> str:
    """Resolve the writer model from DB settings, profile and generator settings."""
    if writer_model is not None:
        return writer_model
    fallback = getattr(settings, "model", None) if settings is not None else None
    return options.writer_model or profile.text_model or fallback or ""


def _resolve_writer_effort(
    options: text_data._TextOptions,
    settings: GeneratorSettings | None,
) -> str | None:
    """Resolve the writer reasoning effort from DB settings or generator settings."""
    return options.writer_reasoning_effort or (
        getattr(settings, "reasoning_effort", None) if settings is not None else None
    )


def _judge_factory(
    settings: GeneratorSettings | None,
) -> Callable[[str, str | None], TextWriter] | None:
    """Build a lazily cached judge port factory for one settings object."""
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
