"""Rebuild ``run.json`` of a resumed generator run from its journal rows."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from content_factory.db import generator_runs, generator_servers
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.pipeline import Layer
from content_factory.schemas.generator.run import (
    RunItem,
    RunReport,
    RunServer,
    RunStatus,
    RunStep,
    RunTotals,
    final_status,
)
from content_factory.services.generator.profiles import _Profile, profile_slug
from content_factory.services.generator.report import _write_report
from content_factory.utils.clock import start_moment
from content_factory.utils.run_id import profile_run_dir

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.config.settings import GeneratorSettings
    from content_factory.db.connection import Connection

_SOURCE_DIR = "source"


def _write_reports(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    loaded: Sequence[_Profile],
    rows: Sequence[generator_runs.GeneratorItemRow],
    settings: GeneratorSettings,
    force_failed: bool = False,
) -> None:
    """Rebuild ``run.json`` of every profile from the journal rows."""
    for profile in loaded:
        own = [row for row in rows if row.profile == profile.name]
        run_dir = profile_run_dir(
            settings.output_dir, profile.language, profile_slug(profile), run.run_id
        )
        server = _server_block(connection, run, profile.name)
        report = _report(run, profile, own, server, profile.production, run_dir, force_failed)
        _write_report(run_dir, report)


def _report(
    run: generator_runs.GeneratorRunRow,
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    server: RunServer | None,
    recipe: Sequence[Layer],
    run_dir: Path,
    force_failed: bool = False,
) -> RunReport:
    """Build the generation report of one profile from journal rows."""
    items = [_run_item(profile, row, recipe) for row in rows]
    done = [row for row in rows if row.status in generator_runs.GENERATION_DONE_STATUSES]
    failed = [row for row in rows if row.status == generator_runs.ITEM_FAILED]
    retry = [row for row in rows if row.status == generator_runs.RETRY]
    source_dir = run_dir / _SOURCE_DIR
    size = sum(path.stat().st_size for row in done if (path := source_dir / row.file).is_file())
    return RunReport(
        run_id=run.run_id,
        started_at=start_moment(run.started_at),
        finished_at=datetime.now(UTC),
        status=final_status(failed=force_failed or bool(failed), retry=bool(retry)),
        profiles=[profile.name],
        count=run.count,
        production=[
            RunStep(
                producer=layer.producer,
                type=ContentType(layer.output.value),
                qa=list(layer.checks),
            )
            for layer in recipe
        ],
        server=server,
        items=items,
        totals=RunTotals(generated=len(done), failed=len(failed), bytes=size),
    )


def _run_item(
    profile: _Profile,
    row: generator_runs.GeneratorItemRow,
    recipe: Sequence[Layer],
) -> RunItem:
    """Build one report item from its journal row."""
    layer = next(
        (
            entry
            for entry in recipe
            if entry.producer == row.producer and entry.output.value == row.type
        ),
        None,
    )
    return RunItem(
        file=row.file,
        profile=profile.name,
        look_id=row.look_id,
        seed=row.seed,
        frames=row.frames,
        status=_item_status(row.status, row.producer),
        error=row.error,
        producer=row.producer,
        type=ContentType(row.type),
        qa=list(layer.checks) if layer is not None else [],
    )


def _server_block(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    profile: str,
) -> RunServer | None:
    """Return the server block of the profile's first row that names a contract."""
    for row in generator_servers.list_for_run(connection, run.run_id):
        if row.profile != profile or row.contract_id is None:
            continue
        return RunServer(
            contract_id=row.contract_id,
            ip=row.ip,
            gpu=row.gpu,
            image=row.image,
            cost_per_hour=row.cost_per_hour,
        )
    return None


def _item_status(status: str, producer: str) -> RunStatus:
    """Map a journal item status to the generation report status."""
    if status == generator_runs.DOWNLOADED and producer in ("script", "card"):
        return RunStatus.DOWNLOADED
    if status in generator_runs.GENERATION_DONE_STATUSES:
        return RunStatus.DONE
    if status == generator_runs.ITEM_FAILED:
        return RunStatus.FAILED
    if status == generator_runs.RETRY:
        return RunStatus.RETRY
    return RunStatus.RUNNING
