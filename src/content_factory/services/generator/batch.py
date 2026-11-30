"""Remote generation of one batch: rent, generate, download.

Generation ends at a downloaded source. Text, cards, music, encoding, QA and
publication run later in their own queue ticks, so a local failure never
throws away a paid source.
"""

from __future__ import annotations

import random
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.config.settings import GeneratorSettings
from content_factory.schemas.generator.journal import RunJournal
from content_factory.schemas.generator.pipeline import Layer, content_type
from content_factory.schemas.generator.run import (
    RunReport,
    RunServer,
    RunStatus,
    RunStep,
)
from content_factory.schemas.generator.server import ServerInfo
from content_factory.services.generator import comfy, profiles, rotation, safety
from content_factory.services.generator.comfy import (
    _ClientFactory,
    _SessionFactory,
    _Store,
)
from content_factory.services.generator.plan import _PlannedItem
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.report import (
    _finalize,
    _report,
    _write_report,
)
from content_factory.services.generator.session_factory import _production_sessions
from content_factory.services.generator.workflow import workflow_builder
from content_factory.utils.run_id import profile_run_dir

_SOURCE_DIR = "source"


def _run_all(
    prepared: list[tuple[_Profile, tuple[_PlannedItem, ...]]],
    layers: list[Layer],
    config: GeneratorSettings,
    run_id: str,
    started: datetime,
    count: int,
    dry_run: bool,
    session_factory: _SessionFactory | None,
    client_factory: _ClientFactory | None,
    store: _Store | None,
    checker: safety._Checker | None,
    randomizer: random.Random,
    data_root: Path,
    journal: RunJournal | None = None,
) -> tuple[list[Path], int, int]:
    """Write one report per profile, produce its sources and count the outcomes."""
    run_dirs: list[Path] = []
    generated = 0
    failed = 0
    for (profile, items), layer in zip(prepared, layers, strict=True):
        slug = profiles.profile_slug(profile)
        run_dir = profile_run_dir(config.output_dir, profile.language, slug, run_id)
        report = _report(profile, items, run_id, started, count, dry_run)
        report.production = [
            RunStep(
                producer=entry.producer,
                type=content_type(entry.output),
                qa=list(entry.checks),
            )
            for entry in profile.production
        ]
        for item in report.items:
            item.producer = layer.producer
            item.type = content_type(layer.output)
            item.qa = list(layer.checks)
        _write_report(run_dir, report)
        run_dirs.append(run_dir)
        if dry_run:
            continue
        _produce_safely(
            profile,
            items,
            run_dir,
            report,
            config,
            session_factory or _production_sessions(data_root, run_id),
            client_factory or comfy.ComfyClient,
            store,
            checker,
            randomizer,
            journal,
        )
        generated += report.totals.generated
        failed += report.totals.failed
    return run_dirs, generated, failed


def _produce_safely(
    profile: _Profile,
    items: tuple[_PlannedItem, ...],
    run_dir: Path,
    report: RunReport,
    settings: GeneratorSettings,
    session_factory: _SessionFactory,
    client_factory: _ClientFactory,
    store: _Store | None,
    checker: safety._Checker | None,
    rng: random.Random,
    journal: RunJournal | None = None,
) -> None:
    """Run one profile and settle every item before re-raising an error."""
    downloaded: set[str] = set()
    try:
        _produce(
            profile,
            items,
            run_dir,
            report,
            settings,
            session_factory,
            client_factory,
            store,
            checker,
            rng,
            downloaded,
            journal,
        )
    except BaseException as ex:
        _record_generation(
            profile,
            report,
            (),
            downloaded,
            run_dir,
            settings.output_dir,
            report.run_id,
            journal,
            fallback=str(ex),
        )
        report.status = RunStatus.FAILED
        report.finished_at = datetime.now(UTC)
        for item in report.items:
            if item.status not in (RunStatus.DONE, RunStatus.FAILED):
                item.status, item.error = RunStatus.FAILED, str(ex)
                if journal is not None:
                    journal.failed(report.run_id, item.profile, item.file, str(ex))
        _write_report(run_dir, report)
        raise


def _produce(
    profile: _Profile,
    items: tuple[_PlannedItem, ...],
    run_dir: Path,
    report: RunReport,
    settings: GeneratorSettings,
    session_factory: _SessionFactory,
    client_factory: _ClientFactory,
    store: _Store | None,
    checker: safety._Checker | None,
    rng: random.Random,
    downloaded: set[str],
    journal: RunJournal | None = None,
) -> None:
    """Run the remote phase; every downloaded item waits for the text step."""
    report.status = RunStatus.GENERATING
    _write_report(run_dir, report)
    results, server = _remote(
        profile,
        items,
        run_dir,
        report,
        settings,
        session_factory,
        client_factory,
        store,
        checker,
        rng,
        downloaded,
        journal,
    )
    report.server = server
    _record_generation(
        profile,
        report,
        results,
        downloaded,
        run_dir,
        settings.output_dir,
        report.run_id,
        journal,
    )
    _finalize(report, run_dir, items)


def _remote(
    profile: _Profile,
    items: tuple[_PlannedItem, ...],
    run_dir: Path,
    report: RunReport,
    settings: GeneratorSettings,
    session_factory: _SessionFactory,
    client_factory: _ClientFactory,
    store: _Store | None,
    checker: safety._Checker | None,
    rng: random.Random,
    downloaded: set[str],
    journal: RunJournal | None,
) -> tuple[tuple[comfy._JobResult, ...], RunServer | None]:
    """Generate the sources of one profile and return its server block."""
    build = workflow_builder(profile, rng)
    verify = _remote_verifier(checker)
    on_submit = _submit_hook(journal, report.run_id, profile.name)
    on_download = _download_hook(journal, report.run_id, profile.name, downloaded)
    if comfy.server_count(len(items), settings) > 1:
        return _remote_many(
            profile,
            items,
            run_dir,
            settings,
            session_factory,
            client_factory,
            store,
            build,
            verify,
            on_submit,
            on_download,
        )
    return _remote_one(
        profile,
        items,
        run_dir,
        settings,
        session_factory,
        client_factory,
        store,
        build,
        verify,
        on_submit,
        on_download,
    )


def _submit_hook(
    journal: RunJournal | None,
    run_id: str,
    profile_name: str,
) -> Callable[[_PlannedItem, int, str, str], None]:
    """Build the journal callback for one submitted ComfyUI job."""

    def on_submit(item: _PlannedItem, attempt: int, prompt_id: str, contract_id: str) -> None:
        if journal is not None:
            journal.submitted(run_id, profile_name, item.filename, prompt_id, attempt, contract_id)

    return on_submit


def _download_hook(
    journal: RunJournal | None,
    run_id: str,
    profile_name: str,
    downloaded: set[str],
) -> Callable[[_PlannedItem, Path], None]:
    """Build the journal callback for one downloaded source."""
    lock = threading.Lock()

    def on_download(item: _PlannedItem, source: Path) -> None:
        if journal is not None:
            journal.downloaded(run_id, profile_name, item.filename, str(source))
        with lock:
            downloaded.add(item.filename)

    return on_download


def _remote_many(
    profile: _Profile,
    items: tuple[_PlannedItem, ...],
    run_dir: Path,
    settings: GeneratorSettings,
    session_factory: _SessionFactory,
    client_factory: _ClientFactory,
    store: _Store | None,
    build: Callable[[_PlannedItem, int], dict[str, Any]],
    verify: Callable[[_PlannedItem, Path, int], str | None],
    on_submit: Callable[[_PlannedItem, int, str, str], None],
    on_download: Callable[[_PlannedItem, Path], None],
) -> tuple[tuple[comfy._JobResult, ...], RunServer | None]:
    """Generate the sources on several servers."""
    batch = comfy.run_servers(
        profile,
        settings,
        comfy.split_batch(items, settings),
        session_factory,
        client_factory,
        build,
        run_dir / _SOURCE_DIR,
        store=store,
        verify=verify,
        on_submit=on_submit,
        on_download=on_download,
    )
    server = _server(profile, batch.servers[0]) if batch.servers else None
    return batch.results, server


def _remote_one(
    profile: _Profile,
    items: tuple[_PlannedItem, ...],
    run_dir: Path,
    settings: GeneratorSettings,
    session_factory: _SessionFactory,
    client_factory: _ClientFactory,
    store: _Store | None,
    build: Callable[[_PlannedItem, int], dict[str, Any]],
    verify: Callable[[_PlannedItem, Path, int], str | None],
    on_submit: Callable[[_PlannedItem, int, str, str], None],
    on_download: Callable[[_PlannedItem, Path], None],
) -> tuple[tuple[comfy._JobResult, ...], RunServer | None]:
    """Generate the sources on one server."""
    info, results = comfy.run_server(
        session_factory(profile, settings),
        client_factory,
        items,
        build,
        run_dir / _SOURCE_DIR,
        label=profile.name,
        settings=settings,
        store=store,
        verify=verify,
        on_submit=on_submit,
        on_download=on_download,
    )
    return results, _server(profile, info)


def _remote_verifier(
    checker: safety._Checker | None,
) -> Callable[[_PlannedItem, Path, int], str | None]:
    """Build the source check of the remote phase."""

    def verify(item: _PlannedItem, source: Path, attempt: int) -> str | None:
        return checker.verify(item, source, attempt) if checker is not None else None

    return verify


def _record_generation(
    profile: _Profile,
    report: RunReport,
    results: tuple[comfy._JobResult, ...],
    downloaded: set[str],
    run_dir: Path,
    output_dir: Path,
    run_id: str,
    journal: RunJournal | None,
    fallback: str = "результат не получен",
) -> None:
    """Settle the report from the downloaded sources and the remote errors.

    A source is the only success of the generation step. Its item counts as
    done in ``run.json`` and the rotation cursor moves at once, so the next
    batch does not repeat the card while text and assembly catch up.
    """
    by_file = {entry.file: entry for entry in report.items}
    for result in results:
        item = by_file.get(result.item.filename)
        if item is None:
            continue
        if result.path is not None or result.item.filename in downloaded:
            item.status = RunStatus.DONE
            continue
        item.status = RunStatus.FAILED
        item.error = result.error or "источник не сгенерирован"
        if journal is not None:
            journal.failed(run_id, item.profile, item.file, item.error)
    for item in report.items:
        if item.status in (RunStatus.DONE, RunStatus.FAILED):
            continue
        if item.file in downloaded:
            item.status = RunStatus.DONE
            continue
        item.status = RunStatus.FAILED
        item.error = item.error or fallback
        if journal is not None:
            journal.failed(run_id, item.profile, item.file, item.error)
    for item in report.items:
        if item.status is RunStatus.DONE:
            _advance_cursor(output_dir, profile, item.look_id, run_id)
    _write_report(run_dir, report)


def _advance_cursor(
    output_dir: Path,
    profile: _Profile,
    look_id: str | None,
    run_id: str,
) -> None:
    """Move the rotation cursor forward after a downloaded source.

    A cursor written by the same run is never moved back: when several chunks
    finish out of order, the later card keeps the cursor. A cursor left by an
    earlier run may move to any card, so a batch that wraps around the card
    list still advances.
    """
    if look_id is None:
        return
    path = rotation.cursor_path(output_dir, profile.language, profiles.profile_slug(profile))
    state = rotation.read_cursor_state(path)
    if state is not None:
        current_id, current_run = state
        order = [look.id for look in profile.looks]
        if (
            current_run == run_id
            and current_id in order
            and look_id in order
            and order.index(look_id) <= order.index(current_id)
        ):
            return
    try:
        rotation.advance_cursor(path, look_id, run_id, datetime.now(UTC))
    except OSError as ex:
        logger.bind(
            profile=profile.name,
            look_id=look_id,
            error=str(ex),
            error_type=type(ex).__name__,
        ).warning("Курсор карточек не обновлён — следующий прогон может повторить карточку")


def _server(profile: _Profile, info: ServerInfo) -> RunServer:
    """Build the ``server`` block of ``run.json``."""
    connection = info.connection
    return RunServer(
        contract_id=connection.contract_id,
        ip=connection.ip,
        gpu=connection.gpu or profile.gpu,
        image=profile.image,
        cost_per_hour=info.cost_per_hour,
    )
