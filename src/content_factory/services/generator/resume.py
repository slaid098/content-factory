"""Resume unfinished generator runs after a process restart.

The journal is the source of truth: a run and its plan are written before the
first network call, every item step updates its row, and a run closes only
after its servers are destroyed. This module rebuilds the missing parts from
those rows instead of starting a second batch.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db import generator_runs, generator_servers
from content_factory.db.run_journal import RunJournalWriter
from content_factory.db.server_journal import ServerJournal
from content_factory.exceptions.generator import (
    GeneratorError,
    JournalError,
    ProfileError,
    RentError,
)
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.journal import JournalPlanItem
from content_factory.schemas.generator.pipeline import Layer, PipelineContext
from content_factory.schemas.generator.run import (
    RunItem,
    RunOutcome,
    RunReport,
    RunServer,
    RunStatus,
    RunStep,
    RunTotals,
)
from content_factory.schemas.generator.server import ServerConnection, ServerInfo
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.services import production
from content_factory.services.generator import comfy, rotation, safety
from content_factory.services.generator.plan import (
    _PlannedItem,
    planned_item,
    sequence_from_filename,
)
from content_factory.services.generator.profiles import (
    _Profile,
    load_profile,
    profile_slug,
)
from content_factory.services.generator.report import _write_report
from content_factory.services.generator.resume_local import resume_local
from content_factory.services.generator.vast import (
    VastSession,
    destroy_verified,
    present_contracts,
)
from content_factory.services.generator.vast_cli import VastProvider
from content_factory.services.generator.workflow import workflow_builder
from content_factory.utils.clock import now_iso, start_moment
from content_factory.utils.fields import optional_int, optional_text
from content_factory.utils.run_id import profile_run_dir

if TYPE_CHECKING:
    from content_factory.db.connection import Connection

_SOURCE_DIR = "source"
_SERVER_GONE = "сервер профиля уничтожен до завершения элемента"


class _LostServer(GeneratorError):
    """A server journal row of the run vanished from the Vast.ai account."""


@dataclass(frozen=True, slots=True)
class _LiveServer:
    """One ready journal row and the ComfyUI connection it names."""

    row: generator_servers.GeneratorServerRow
    info: ServerInfo


class _AdoptedSession:
    """A ready server that must not be rented again or destroyed by ``run_server``."""

    def __init__(self, info: ServerInfo) -> None:
        """Store the connection of the adopted server."""
        self._info = info

    def open(self) -> ServerInfo:
        """Return the already known ready server."""
        return self._info

    def destroy(self) -> None:
        """Leave the server alive; the run destroys it after post-processing."""
        return None


def resume_unfinished(
    connection: Connection,
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None = None,
    journal: RunJournalWriter | None = None,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport] = comfy.ComfyClient,
    checker: safety._Checker | None = None,
    rng: random.Random | None = None,
) -> list[RunOutcome]:
    """Resume every unfinished run, closing each one with a final status.

    A run that cannot be resumed is marked ``failed`` with the reason and does
    not stop the next run. A run without any journal item gets its plan rebuilt
    from the stored profiles, count and content type before any network call.

    Args:
        connection: Open connection used to list runs and items.
        data_dir: Root ``app_data`` directory with profiles and the database.
        settings: Generator settings with the output directory and timeouts.
        provider: Vast.ai client; when omitted, existing servers are trusted
            and no server is destroyed.
        journal: Run journal writer; the database in *data_dir* when omitted.
        client_factory: ComfyUI transport factory.
        checker: Safety checker; defaults to the configured Clef client.
        rng: Random source of a rebuilt plan and text cards.

    Returns:
        One outcome per unfinished run, in journal order.
    """
    writer = journal or RunJournalWriter(data_dir / DB_DIR / DB_FILENAME)
    randomizer = rng or random.Random()  # noqa: S311 — variety, not secrets
    outcomes: list[RunOutcome] = []
    for run in generator_runs.list_unfinished_runs(connection):
        outcomes.append(
            _resume_one(
                connection,
                run,
                data_dir=data_dir,
                settings=settings,
                provider=provider,
                journal=writer,
                client_factory=client_factory,
                checker=checker,
                rng=randomizer,
            )
        )
    return outcomes


def _resume_one(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> RunOutcome:
    """Resume one run, marking it failed when it cannot continue."""
    loaded: list[_Profile] | None = None
    try:
        loaded = _load_profiles(run, data_dir / PROFILES_DIR)
        _ensure_plan(connection, run, loaded, data_dir, settings, journal, rng)
        rows = generator_runs.list_items(connection, run.run_id)
        _resume_content(
            connection,
            run,
            loaded,
            rows,
            data_dir=data_dir,
            settings=settings,
            provider=provider,
            journal=journal,
            client_factory=client_factory,
            checker=checker,
            rng=rng,
        )
        rows = generator_runs.list_items(connection, run.run_id)
        _write_reports(connection, run, loaded, rows, settings)
        status = _status(rows)
        journal.finish_run(run.run_id, status)
        logger.bind(run_id=run.run_id, status=status, items=len(rows)).info(
            "Ран генератора восстановлен"
        )
        return _outcome(run.run_id, status, rows)
    except (GeneratorError, OSError, ValueError) as ex:
        logger.bind(run_id=run.run_id, error=str(ex), error_type=type(ex).__name__).error(
            "Ран генератора не восстановлен — помечен failed"
        )
        _fail_run(connection, run, journal, str(ex))
        rows = generator_runs.list_items(connection, run.run_id)
        if loaded is not None:
            try:
                _write_reports(connection, run, loaded, rows, settings, force_failed=True)
            except (GeneratorError, OSError, ValueError):
                logger.bind(run_id=run.run_id).error("run.json не пересобран после сбоя")
        return _outcome(run.run_id, generator_runs.FAILED, rows)
    finally:
        _destroy_run_servers(connection, run, provider)


def _resume_content(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    loaded: Sequence[_Profile],
    rows: Sequence[generator_runs.GeneratorItemRow],
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> None:
    """Resume the items of every profile of the run."""
    needs_video = any(
        row.type == ContentType.VIDEO.value
        and row.producer == production.VAST_PRODUCER
        and row.status not in generator_runs.TERMINAL_ITEM_STATUSES
        and (row.status not in generator_runs.GENERATION_DONE_STATUSES or _source(row) is None)
        for row in rows
    )
    active_checker = _active_checker(settings, checker) if needs_video else None
    for profile in loaded:
        own = [row for row in rows if row.profile == profile.name]
        resume_local(
            profile,
            own,
            run,
            data_dir,
            settings,
            journal,
            rng,
            _advance_cursor,
            terminal_statuses=generator_runs.TERMINAL_ITEM_STATUSES,
            done_statuses=generator_runs.GENERATION_DONE_STATUSES,
            postprocessing_status=generator_runs.POSTPROCESSING,
            downloaded_status=generator_runs.DOWNLOADED,
        )
        _resume_videos(
            connection,
            run,
            profile,
            own,
            data_dir=data_dir,
            settings=settings,
            provider=provider,
            journal=journal,
            client_factory=client_factory,
            checker=active_checker,
            rng=rng,
        )


def _resume_videos(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> None:
    """Resume the remote video layer of one profile on its existing servers."""
    video_rows = [
        row
        for row in rows
        if row.type == ContentType.VIDEO.value and row.producer == production.VAST_PRODUCER
    ]
    if not video_rows:
        return
    run_dir = profile_run_dir(
        settings.output_dir, profile.language, profile_slug(profile), run.run_id
    )
    pending = _video_results(
        profile, video_rows, journal, run.run_id, output_dir=settings.output_dir
    )
    results: list[comfy._JobResult] = []
    if pending:
        results.extend(
            _run_remote(
                connection,
                run,
                profile,
                pending,
                run_dir,
                data_dir=data_dir,
                settings=settings,
                provider=provider,
                journal=journal,
                client_factory=client_factory,
                checker=checker,
                rng=rng,
            )
        )
    for result in results:
        if result.path is not None:
            _advance_cursor(profile, settings.output_dir, run.run_id, result.item.look.id)
    _record_results(journal, run.run_id, results)


def _video_results(
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    journal: RunJournalWriter,
    run_id: str,
    *,
    output_dir: Path,
) -> list[generator_runs.GeneratorItemRow]:
    """Journal rows whose source is still there and return the ones to regenerate."""
    pending: list[generator_runs.GeneratorItemRow] = []
    for row in rows:
        if row.status == generator_runs.ITEM_DONE:
            _advance_cursor(profile, output_dir, run_id, row.look_id)
            continue
        if row.status in generator_runs.TERMINAL_ITEM_STATUSES:
            continue
        source = _source(row)
        if row.status in generator_runs.GENERATION_DONE_STATUSES:
            if source is not None:
                if (
                    row.status == generator_runs.DOWNLOADED
                    and PipelineBlock.TEXT not in profile.pipeline
                ):
                    journal.downloaded(
                        run_id,
                        profile.name,
                        row.file,
                        str(source),
                        text_ready=True,
                    )
                _advance_cursor(profile, output_dir, run_id, row.look_id)
                continue
            journal.requeue(run_id, profile.name, row.file)
            pending.append(row)
            continue
        if source is not None:
            journal.downloaded(
                run_id,
                profile.name,
                row.file,
                str(source),
                text_ready=PipelineBlock.TEXT not in profile.pipeline,
            )
            _advance_cursor(profile, output_dir, run_id, row.look_id)
            continue
        pending.append(row)
    return pending


def _advance_cursor(
    profile: _Profile,
    output_dir: Path,
    run_id: str,
    look_id: str | None,
) -> None:
    """Move the rotation cursor after a video source is present on disk."""
    rotation.advance_profile_cursor(
        output_dir,
        language=profile.language,
        slug=profile_slug(profile),
        looks=[look.id for look in profile.looks],
        look_id=look_id,
        run_id=run_id,
    )


def _record_results(
    journal: RunJournalWriter,
    run_id: str,
    results: Sequence[comfy._JobResult],
) -> None:
    """Mark remote failures failed; successful downloads are already journaled."""
    for result in results:
        if result.error:
            journal.failed(run_id, result.item.profile, result.item.filename, result.error)


def _run_remote(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    run_dir: Path,
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> list[comfy._JobResult]:
    """Find, wait for or resubmit the prompts of missing video items."""
    items = [_planned(profile, row) for row in rows]
    plans = {row.file: item for row, item in zip(rows, items, strict=True)}
    servers, own = _live_servers(connection, run, profile.name, provider)
    if not servers and any(row.status == generator_servers.LOST for row in own.values()):
        raise _LostServer(f"сервер рана {run.run_id} исчез из Vast.ai")
    if not servers and not own:
        return _rent_and_generate(
            run,
            profile,
            rows,
            plans,
            run_dir,
            data_dir=data_dir,
            settings=settings,
            provider=provider,
            journal=journal,
            client_factory=client_factory,
            checker=checker,
            rng=rng,
        )
    return _generate_on_servers(
        run,
        profile,
        rows,
        plans,
        run_dir,
        servers,
        own,
        settings=settings,
        journal=journal,
        client_factory=client_factory,
        checker=checker,
        rng=rng,
    )


def _generate_on_servers(
    run: generator_runs.GeneratorRunRow,
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    plans: dict[str, _PlannedItem],
    run_dir: Path,
    servers: Sequence[_LiveServer],
    known: dict[str, generator_servers.GeneratorServerRow],
    *,
    settings: GeneratorSettings,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> list[comfy._JobResult]:
    """Generate every pending item on the server that already owns it."""
    assigned, results = _assigned_rows(run, rows, plans, servers, known)
    builder = workflow_builder(profile, rng)
    verifier = _verifier(checker)
    attempts = {plans[row.file].seq: (row.attempt or 0) + 1 for row in rows}
    for server in servers:
        own = assigned.get(server.row.id, [])
        if not own:
            continue
        adopted = _adopted(server.info, own, plans, client_factory, journal, run.run_id)
        adopted_names = {item.filename for item, _, _ in adopted}
        try:
            _, generated = comfy.run_server(
                _AdoptedSession(server.info),
                client_factory,
                [plans[row.file] for row in own if row.file not in adopted_names],
                builder,
                run_dir / _SOURCE_DIR,
                label=profile.name,
                settings=settings,
                verify=verifier,
                on_submit=_submit_hook(journal, run.run_id),
                on_download=_download_hook(
                    journal,
                    run.run_id,
                    text_ready=PipelineBlock.TEXT not in profile.pipeline,
                ),
                initial=adopted,
                start_attempts=attempts,
            )
        except GeneratorError as ex:
            logger.bind(
                run_id=run.run_id,
                contract_id=server.row.contract_id,
                error=str(ex),
                error_type=type(ex).__name__,
            ).error("Сервер рана не продолжил генерацию — его элементы failed")
            results.extend(comfy._JobResult(item=plans[row.file], error=str(ex)) for row in own)
            continue
        results.extend(generated)
    return results


def _assigned_rows(
    run: generator_runs.GeneratorRunRow,
    rows: Sequence[generator_runs.GeneratorItemRow],
    plans: dict[str, _PlannedItem],
    servers: Sequence[_LiveServer],
    known: dict[str, generator_servers.GeneratorServerRow],
) -> tuple[dict[str, list[generator_runs.GeneratorItemRow]], list[comfy._JobResult]]:
    """Group rows by live server; fail rows of a server that is gone but known."""
    assigned: dict[str, list[generator_runs.GeneratorItemRow]] = {
        server.row.id: [] for server in servers
    }
    results: list[comfy._JobResult] = []
    unassigned: list[generator_runs.GeneratorItemRow] = []
    for row in rows:
        if row.server_id is None:
            unassigned.append(row)
        elif row.server_id in assigned:
            assigned[row.server_id].append(row)
        elif row.server_id in known and known[row.server_id].status != generator_servers.LOST:
            results.append(comfy._JobResult(item=plans[row.file], error=_SERVER_GONE))
        else:
            raise _LostServer(f"сервер {row.server_id} рана {run.run_id} исчез из Vast.ai")
    for index, row in enumerate(unassigned):
        if servers:
            assigned[servers[index % len(servers)].row.id].append(row)
        else:
            results.append(comfy._JobResult(item=plans[row.file], error=_SERVER_GONE))
    return assigned, results


def _rent_and_generate(
    run: generator_runs.GeneratorRunRow,
    profile: _Profile,
    rows: Sequence[generator_runs.GeneratorItemRow],
    plans: dict[str, _PlannedItem],
    run_dir: Path,
    *,
    data_dir: Path,
    settings: GeneratorSettings,
    provider: VastProvider | None,
    journal: RunJournalWriter,
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    checker: safety._Checker | None,
    rng: random.Random,
) -> list[comfy._JobResult]:
    """Rent the first server of a run that never got one and generate there."""
    session = VastSession(
        profile,
        settings,
        provider=provider,
        journal=ServerJournal(data_dir / DB_DIR / DB_FILENAME),
        run_id=run.run_id,
    )
    items = [plans[row.file] for row in rows]
    attempts = {item.seq: (row.attempt or 0) + 1 for row, item in zip(rows, items, strict=True)}
    try:
        _, results = comfy.run_server(
            session,
            client_factory,
            items,
            workflow_builder(profile, rng),
            run_dir / _SOURCE_DIR,
            label=profile.name,
            settings=settings,
            verify=_verifier(checker),
            on_submit=_submit_hook(journal, run.run_id),
            on_download=_download_hook(
                journal,
                run.run_id,
                text_ready=PipelineBlock.TEXT not in profile.pipeline,
            ),
            start_attempts=attempts,
        )
    except GeneratorError as ex:
        logger.bind(run_id=run.run_id, error=str(ex), error_type=type(ex).__name__).error(
            "Новый сервер рана не смог продолжить генерацию"
        )
        return [comfy._JobResult(item=item, error=str(ex)) for item in items]
    return list(results)


def _verifier(
    checker: safety._Checker | None,
) -> Callable[[_PlannedItem, Path, int], str | None] | None:
    """Build the source check used by a resumed remote phase."""
    if checker is None:
        return None

    def verify(item: _PlannedItem, source: Path, attempt: int) -> str | None:
        return checker.verify(item, source, attempt)

    return verify


def _submit_hook(
    journal: RunJournalWriter,
    run_id: str,
) -> Callable[[_PlannedItem, int, str, str], None]:
    """Journal a resubmitted prompt immediately after ComfyUI accepts it."""

    def submitted(item: _PlannedItem, attempt: int, prompt_id: str, contract_id: str) -> None:
        journal.submitted(run_id, item.profile, item.filename, prompt_id, attempt, contract_id)

    return submitted


def _download_hook(
    journal: RunJournalWriter,
    run_id: str,
    *,
    text_ready: bool,
) -> Callable[[_PlannedItem, Path], None]:
    """Journal a downloaded source immediately after it is stored."""

    def downloaded(item: _PlannedItem, source: Path) -> None:
        journal.downloaded(
            run_id,
            item.profile,
            item.filename,
            str(source),
            text_ready=text_ready,
        )

    return downloaded


def _adopted(
    info: ServerInfo,
    rows: Sequence[generator_runs.GeneratorItemRow],
    plans: dict[str, _PlannedItem],
    client_factory: Callable[[ServerConnection], comfy._ComfyTransport],
    journal: RunJournalWriter,
    run_id: str,
) -> list[tuple[_PlannedItem, int, str]]:
    """Find prompts that still run or already finished on the adopted server."""
    client = client_factory(info.connection)
    adopted: list[tuple[_PlannedItem, int, str]] = []
    try:
        for row in rows:
            item = plans[row.file]
            prompt_id = comfy.find_prompt(client, item, row.prompt_id)
            if prompt_id is None:
                continue
            attempt = row.attempt or 1
            adopted.append((item, attempt, prompt_id))
            if row.prompt_id != prompt_id or row.attempt != attempt:
                journal.submitted(
                    run_id, row.profile, row.file, prompt_id, attempt, info.connection.contract_id
                )
            logger.bind(
                file=row.file,
                prompt_id=prompt_id,
                attempt=attempt,
            ).info("Prompt рана найден на сервере")
    finally:
        client.close()
    return adopted


def _planned(
    profile: _Profile,
    row: generator_runs.GeneratorItemRow,
) -> _PlannedItem:
    """Rebuild one planned video from its journal row."""
    return planned_item(
        profile,
        row.file,
        look_id=row.look_id,
        seed=row.seed,
        frames=row.frames,
        seq=sequence_from_filename(row.file),
    )


def _source(row: generator_runs.GeneratorItemRow) -> Path | None:
    """Return the recorded source file when it still exists."""
    if not row.source_path:
        return None
    path = Path(row.source_path)
    return path if path.is_file() else None


def _load_profiles(
    run: generator_runs.GeneratorRunRow,
    root: Path,
) -> list[_Profile]:
    """Load the profiles of a run with the content type stored in its row."""
    try:
        selected = None if run.content_type is None else ContentType(run.content_type)
    except ValueError as ex:
        raise ProfileError(f"в журнале рана неизвестный content_type {run.content_type!r}") from ex
    loaded: list[_Profile] = []
    for name in run.profiles:
        profile = load_profile(name, root)
        if selected is not None:
            profile = replace(
                profile,
                production=production.filter_recipe(profile.name, profile.production, selected),
            )
        loaded.append(profile)
    return loaded


def _ensure_plan(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    loaded: Sequence[_Profile],
    data_dir: Path,
    settings: GeneratorSettings,
    journal: RunJournalWriter,
    rng: random.Random,
) -> None:
    """Rebuild and journal a plan that was lost before the first network call."""
    existing = generator_runs.list_items(connection, run.run_id)
    expected = run.count * sum(len(profile.production) for profile in loaded)
    if len(existing) >= expected:
        return
    context = PipelineContext(
        profiles=tuple(loaded),
        count=run.count,
        data_dir=data_dir,
        settings=settings,
        run_id=run.run_id,
        rng=rng,
        now=start_moment(run.started_at),
    )
    items: list[JournalPlanItem] = []
    registry = production.default_producers()
    for profile in loaded:
        for layer in profile.production:
            producer = registry.resolve(layer.producer)
            for artifact in producer.plan_layer(layer, context):
                items.append(_plan_item(layer, artifact))
    journal.plan(run.run_id, items)
    logger.bind(run_id=run.run_id, items=len(items)).info("План рана восстановлен из профилей")


def _plan_item(layer: Layer, artifact: Any) -> JournalPlanItem:
    """Convert one planned artifact into a journal row."""
    return JournalPlanItem(
        profile=artifact.profile,
        file=artifact.item,
        producer=layer.producer,
        type=layer.output.value,
        look_id=optional_text(artifact.meta.get("look_id")),
        seed=optional_int(artifact.meta.get("seed")),
        frames=optional_int(artifact.meta.get("frames")),
    )


def _live_servers(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    profile: str,
    provider: VastProvider | None,
) -> tuple[list[_LiveServer], dict[str, generator_servers.GeneratorServerRow]]:
    """Return the profile's live servers and all of its journal rows by id."""
    own = {
        row.id: row
        for row in generator_servers.list_for_run(connection, run.run_id)
        if row.profile == profile
    }
    ready = [
        row
        for row in own.values()
        if row.status == generator_servers.READY and row.contract_id and row.ip and row.port
    ]
    if not ready:
        return [], own
    present = present_contracts(provider)
    servers: list[_LiveServer] = []
    for row in ready:
        if present is not None and row.contract_id not in present:
            generator_servers.mark_lost(connection, row.id, now_iso(), "инстанс исчез из Vast.ai")
            connection.commit()
            own[row.id] = replace(row, status=generator_servers.LOST)
            continue
        info = ServerInfo(
            connection=ServerConnection(
                contract_id=row.contract_id or "",
                ip=row.ip or "",
                port=row.port or 0,
                gpu=row.gpu or "",
                image=row.image or "",
            ),
            cost_per_hour=row.cost_per_hour,
        )
        servers.append(_LiveServer(row, info))
    return servers, own


def _destroy_run_servers(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    provider: VastProvider | None,
) -> None:
    """Destroy every remaining server of the closed run with verification."""
    for row in generator_servers.list_for_run(connection, run.run_id):
        if row.status not in generator_servers.UNFINISHED_STATUSES:
            continue
        if row.contract_id is None:
            generator_servers.mark_lost(connection, row.id, now_iso(), "contract_id не появился")
            connection.commit()
            continue
        if provider is None:
            continue
        generator_servers.mark_destroying(connection, row.id, now_iso())
        connection.commit()
        try:
            destroy_verified(provider, row.contract_id)
        except RentError as ex:
            generator_servers.mark_destroying(connection, row.id, now_iso(), str(ex))
            connection.commit()
            logger.bind(
                contract_id=row.contract_id,
                run_id=run.run_id,
                error=str(ex),
            ).error("Сервер рана не уничтожен — следующий тик recovery повторит")
            continue
        generator_servers.mark_destroyed(connection, row.id, now_iso())
        connection.commit()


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
    if force_failed or failed:
        status = RunStatus.FAILED
    elif retry:
        status = RunStatus.RETRY
    else:
        status = RunStatus.DONE
    return RunReport(
        run_id=run.run_id,
        started_at=start_moment(run.started_at),
        finished_at=datetime.now(UTC),
        status=status,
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


def _status(rows: Sequence[generator_runs.GeneratorItemRow]) -> str:
    """Return the run status implied by its items.

    A retry item is unfinished work, not a failure: the next tick resumes it.
    Only a real failure closes the run as ``failed``.
    """
    if any(row.status == generator_runs.ITEM_FAILED for row in rows):
        return generator_runs.FAILED
    if any(row.status == generator_runs.RETRY for row in rows):
        return generator_runs.RETRY
    return generator_runs.DONE


def _outcome(
    run_id: str,
    status: str,
    rows: Sequence[generator_runs.GeneratorItemRow],
) -> RunOutcome:
    """Summarize one resumed run."""
    return RunOutcome(
        run_id=run_id,
        status=status,
        generated=sum(1 for row in rows if row.status in generator_runs.GENERATION_DONE_STATUSES),
        failed=sum(1 for row in rows if row.status == generator_runs.ITEM_FAILED),
    )


def _fail_run(
    connection: Connection,
    run: generator_runs.GeneratorRunRow,
    journal: RunJournalWriter,
    reason: str,
) -> None:
    """Fail the run and the items that still need generation.

    A downloaded source is never thrown away by a run-level failure: it
    already waits for the text step, which owns its own retries.
    """
    try:
        for row in generator_runs.list_items(connection, run.run_id):
            if row.status in generator_runs.GENERATION_DONE_STATUSES:
                continue
            if row.status not in generator_runs.TERMINAL_ITEM_STATUSES:
                journal.failed(run.run_id, row.profile, row.file, reason)
        journal.finish_run(run.run_id, generator_runs.FAILED, reason)
    except JournalError as ex:
        logger.bind(run_id=run.run_id, error=str(ex)).critical(
            "Не удалось закрыть ран генератора после сбоя"
        )


def _active_checker(
    settings: GeneratorSettings,
    injected: safety._Checker | None,
) -> safety._Checker | None:
    """Return the safety checker, running the Clef preflight before any rent."""
    if not settings.safety_enabled:
        return None
    checker = injected or safety.FrameChecker(settings)
    checker.preflight()
    return checker


__all__ = ["RunOutcome", "resume_unfinished"]
