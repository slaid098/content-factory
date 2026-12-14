"""Resume local sources of unfinished runs without renting a server."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

from loguru import logger

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.journal import RunJournal
from content_factory.schemas.generator.pipeline import PipelineContext
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.services import production
from content_factory.services.generator.postprocess import MissingSource, assemble_photo
from content_factory.services.generator.profiles import _Profile, profile_slug
from content_factory.services.generator.script import ScriptProducer
from content_factory.utils.clock import start_moment
from content_factory.utils.run_id import profile_run_dir


class _Item(QueueItem, Protocol):
    """Journal row fields used while resuming a local source."""

    @property
    def look_id(self) -> str | None:
        """Rotation card of a video row."""
        ...

    @property
    def seed(self) -> int | None:
        """Seed of a video row."""
        ...


class _Run(Protocol):
    """Journal run fields used while resuming local sources."""

    @property
    def run_id(self) -> str:
        """Identifier of the run."""
        ...

    @property
    def count(self) -> int:
        """Planned number of items per layer."""
        ...

    @property
    def started_at(self) -> str:
        """Stored start timestamp of the run."""
        ...


_AdvanceCursor = Callable[[_Profile, Path, str, str | None], None]


def resume_local(
    profile: _Profile,
    rows: Sequence[_Item],
    run: _Run,
    data_dir: Path,
    settings: GeneratorSettings,
    journal: RunJournal,
    rng: random.Random,
    advance_cursor: _AdvanceCursor,
    *,
    terminal_statuses: Sequence[str],
    done_statuses: Sequence[str],
    postprocessing_status: str,
    downloaded_status: str,
) -> None:
    """Finish local sources without renting a server or repeating text.

    A row with a recorded source is only journaled as downloaded when it was
    still planned or queued. A downloaded source waits for the text and
    assembly steps and is never regenerated; a pipeline without a ``text``
    block moves it straight to the assembly queue. A photo without any source
    is a valid downloaded item: its assembly draws the opaque profile canvas.

    Args:
        profile: Loaded profile of the run.
        rows: Journal rows of the profile.
        run: Journal row of the run.
        data_dir: Root ``app_data`` directory with profiles.
        settings: Generator settings with the output root.
        journal: Run journal writer.
        rng: Random source of a rebuilt plan.
        advance_cursor: Callback that moves the rotation cursor of the profile.
        terminal_statuses: Item statuses that need no resume work.
        done_statuses: Statuses whose source is already journaled.
        postprocessing_status: Legacy status of a photo pair left half-published.
        downloaded_status: Journal status of a source waiting for text.
    """
    local = [row for row in rows if row.producer != production.VAST_PRODUCER]
    if not local:
        return
    context = _context(profile, run, data_dir, settings, journal, rng)
    run_dir = profile_run_dir(
        settings.output_dir, profile.language, profile_slug(profile), run.run_id
    )
    for row in local:
        if row.status in terminal_statuses:
            continue
        if row.type == ContentType.PHOTO.value and row.status == postprocessing_status:
            _finish_legacy_photo(profile, row, run_dir, data_dir, journal)
            continue
        if row.source_path:
            _resume_source(
                profile,
                row,
                run,
                run_dir,
                settings,
                journal,
                advance_cursor,
                done_statuses,
                downloaded_status,
                row.source_path or "",
            )
            continue
        if row.type == ContentType.VIDEO.value:
            if row.producer != production.SCRIPT_PRODUCER:
                continue
            produced = ScriptProducer().produce_one(
                profile,
                row.file,
                run_dir,
                context,
                look_id=row.look_id,
                seed=row.seed,
                frames=row.frames,
            )
            if produced.meta.get("status") == "downloaded":
                advance_cursor(profile, settings.output_dir, run.run_id, row.look_id)
            continue
        if row.status in done_statuses:
            # No background is a valid finished source: assembly draws the
            # opaque canvas of the profile.
            continue
        production.card_producer().produce_one(profile, row.file, run_dir, context)


def _resume_source(
    profile: _Profile,
    row: _Item,
    run: _Run,
    run_dir: Path,
    settings: GeneratorSettings,
    journal: RunJournal,
    advance_cursor: _AdvanceCursor,
    done_statuses: Sequence[str],
    downloaded_status: str,
    source_path: str,
) -> None:
    """Journal a recorded source, or fail it when its file disappeared.

    A text pipeline waits for the text step; a pipeline without a ``text``
    block moves the source straight to the assembly queue.
    """
    source_present = Path(source_path).is_file()
    if not source_present and PipelineBlock.TEXT not in profile.pipeline:
        error = MissingSource(f"исходник не найден: {source_path}")
        logger.bind(
            file=row.file,
            error=str(error),
            error_type=type(error).__name__,
        ).warning("Исходник без text-блока потерян — item помечен failed")
        journal.failed(run.run_id, row.profile, row.file, str(error))
        return
    text_ready = PipelineBlock.TEXT not in profile.pipeline and source_present
    if row.status not in done_statuses:
        journal.downloaded(
            run.run_id,
            row.profile,
            row.file,
            source_path,
            text_ready=text_ready,
        )
    elif row.status == downloaded_status and text_ready:
        journal.downloaded(
            run.run_id,
            row.profile,
            row.file,
            source_path,
            text_ready=True,
        )
    if row.type == ContentType.VIDEO.value:
        advance_cursor(profile, settings.output_dir, run.run_id, row.look_id)


def _finish_legacy_photo(
    profile: _Profile,
    row: _Item,
    run_dir: Path,
    data_dir: Path,
    journal: RunJournal,
) -> None:
    """Complete a photo pair left in ``postprocessing`` by the old path.

    Assembly and publication are idempotent, so a sidecar published before the
    crash is accepted and only the missing JPEG is placed. A complete pair is
    published as is even when the saved text is gone; without such a pair the
    row returns to ``downloaded`` for the normal text and assembly steps.
    """
    try:
        assemble_photo(profile, row, run_dir, data_dir)
        journal.published(row.run_id, row.profile, row.file)
    except (GeneratorError, OSError) as ex:
        logger.bind(file=row.file, error=str(ex), error_type=type(ex).__name__).warning(
            "Старое фото не собрано — верну в очередь"
        )
        journal.downloaded(row.run_id, row.profile, row.file, row.source_path or "")


def _context(
    profile: _Profile,
    run: _Run,
    data_dir: Path,
    settings: GeneratorSettings,
    journal: RunJournal,
    rng: random.Random,
) -> PipelineContext:
    """Build a minimal pipeline context for a single resumed profile."""
    return PipelineContext(
        profiles=(profile,),
        count=run.count,
        data_dir=data_dir,
        settings=settings,
        run_id=run.run_id,
        rng=rng,
        journal=journal,
        now=start_moment(run.started_at),
    )


__all__ = ["resume_local"]
