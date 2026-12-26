"""GPU generate tick: generic queue passes under one rental and lock contract.

The tick reuses :func:`run_recipe_tick` and :func:`run_supplier_tick` under one
:class:`PassServerTracker` and one durable item-state port, adding teardown of
every server opened or adopted during the pass. Profile and supplier passes
share the generator lock held by the flow and never run in parallel.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.db import generator_runs, generator_servers
from content_factory.db.production_state import pending_server_contracts
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, WorkType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.tick import RecipeTickReport
from content_factory.schemas.suppliers.registry import SupplierInfo, is_safe_supplier_id
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes.server_shell import SshKeyStore
from content_factory.services.cubes.service import (
    ItemStatePort,
    PassServerTracker,
    resolve_default_journal,
    resolve_default_provider,
)
from content_factory.services.generator.vast import GENERATOR_LABEL
from content_factory.services.steps.recipe_tick import run_recipe_tick
from content_factory.services.steps.supplier_tick import (
    build_supplier_cube_context,
    run_supplier_tick,
)

_ADOPTABLE = frozenset({generator_servers.RENTING, generator_servers.READY})


def run_generate_tick(
    connection: Connection,
    *,
    data_dir: Path,
    config: GeneratorConfig,
    scheduled: bool,
    profile: str | None = None,
    supplier: str | None = None,
    step: str | None = None,
    registry: CubeRegistry | None = None,
    now: datetime | None = None,
    tracker: PassServerTracker | None = None,
    state_port: ItemStatePort | None = None,
) -> RecipeTickReport:
    """Run one GPU generate pass with durable state and verified teardown.

    Args:
        connection: Open connection to the operational database.
        data_dir: Root of the runtime data directory.
        config: Global generator settings for default lookup compatibility.
        scheduled: Whether the tick was started by a Prefect schedule.
        profile: Optional safe profile filter.
        supplier: Optional safe supplier filter; mutually exclusive with
            ``profile``.
        step: Optional recipe step id filter.
        registry: Cube registry; the process registry when omitted.
        now: Moment of the tick; defaults to UTC now.
        tracker: Optional per-pass server tracker for tests.
        state_port: Optional durable item-state port for tests.

    Returns:
        Per-step outcomes and the aggregate flow result code.
    """
    if profile is not None and supplier is not None:
        raise ValueError("фильтры profile и supplier взаимоисключающие")
    moment = now or datetime.now(UTC)
    servers = tracker if tracker is not None else PassServerTracker()
    port = state_port if state_port is not None else ItemStatePort()
    try:
        _configure_defaults(data_dir, servers)
        _sweep_keys(connection, data_dir, servers)
        _seed_candidate(connection, servers, profile, supplier)
        profile_report = RecipeTickReport()
        supplier_report = RecipeTickReport()
        if supplier is None:
            profile_report = run_recipe_tick(
                connection,
                data_dir=data_dir,
                work_type=WorkType.GENERATE,
                config=config,
                scheduled=scheduled,
                profile=profile,
                step=step,
                registry=registry,
                now=moment,
                context_factory=_context_factory(data_dir, port, servers),
            )
        if profile is None:
            supplier_report = run_supplier_tick(
                connection,
                data_dir=data_dir,
                work_type=WorkType.GENERATE,
                config=config,
                scheduled=scheduled,
                supplier=supplier,
                step=step,
                registry=registry,
                now=moment,
                context_factory=_supplier_context_factory(data_dir, port, servers),
            )
        return RecipeTickReport(results=profile_report.results + supplier_report.results)
    finally:
        _release_idle(connection, servers)
        servers.destroy_all()


def _release_idle(connection: Connection, tracker: PassServerTracker) -> None:
    """Release retained servers no unfinished queue row references any more."""
    try:
        pending = pending_server_contracts(connection)
    except Exception as ex:  # noqa: BLE001 — keeping a lease is safer than killing it
        logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
            "Не удалось прочитать ожидающие элементы для освобождения серверов: {}", ex
        )
        return
    released = tracker.release_idle(pending)
    if released:
        logger.bind(contracts=released).info(
            "Тик генерации освободил серверы без ожидающей работы: {}",
            ", ".join(released),
        )


def _sweep_keys(connection: Connection, data_dir: Path, tracker: PassServerTracker) -> None:
    """Delete SSH keys of contracts no unfinished row or journal entry uses."""
    try:
        rows = generator_servers.list_unfinished(connection)
        keep = {row.contract_id for row in rows if row.contract_id}
        keep.update(pending_server_contracts(connection))
    except Exception as ex:  # noqa: BLE001 — leftover keys are harmless
        logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
            "Не удалось собрать контракты для чистки SSH-ключей: {}", ex
        )
        return
    SshKeyStore(data_dir / "ssh").sweep(keep)


def _configure_defaults(data_dir: Path, tracker: PassServerTracker) -> None:
    """Fill missing pass-level provider, journal and key ports from the environment."""
    tracker._configure(ssh_keys=SshKeyStore(data_dir / "ssh"))
    if tracker.journal_for("") is None:
        journal = resolve_default_journal(data_dir)
        if journal is not None:
            tracker._configure(journal=journal)
    if tracker.provider_for("") is None:
        provider = resolve_default_provider()
        if provider is not None:
            tracker._configure(provider=provider)


def _context_factory(
    data_dir: Path,
    state_port: ItemStatePort,
    tracker: PassServerTracker,
) -> Callable[[ProfileInfo], CubeContext]:
    """Build the per-profile cube context factory sharing one pass state."""

    def build(profile: ProfileInfo) -> CubeContext:
        work_dir = data_dir / "work" / profile.category / profile.name
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
        except OSError as ex:
            logger.bind(path=str(work_dir), error=ex, error_type=type(ex).__name__).warning(
                "Не удалось создать рабочий каталог шага {}: {}", work_dir, ex
            )
        return CubeContext(
            data_dir=data_dir,
            work_dir=work_dir,
            state=state_port,
            servers=tracker,
        )

    return build


def _supplier_context_factory(
    data_dir: Path,
    state_port: ItemStatePort,
    tracker: PassServerTracker,
) -> Callable[[SupplierInfo], CubeContext]:
    """Build the per-supplier cube context factory sharing one pass state."""

    def build(supplier: SupplierInfo) -> CubeContext:
        return build_supplier_cube_context(data_dir, supplier, state_port, servers=tracker)

    return build


def _seed_candidate(
    connection: Connection,
    tracker: PassServerTracker,
    profile_filter: str | None,
    supplier_filter: str | None = None,
) -> None:
    """Offer unfinished journal rows of this worker for adoption or cleanup."""
    try:
        rows = generator_servers.list_unfinished(connection)
        reserved = {run.run_id for run in generator_runs.list_unfinished_runs(connection)}
    except Exception as ex:  # noqa: BLE001 — journal lookup must not stop the tick
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать журнал серверов для подхвата: {}", ex
        )
        return
    supplier_allowed = supplier_filter is None or is_safe_supplier_id(supplier_filter)
    supplier_owner = (
        None if supplier_filter is None or not supplier_allowed else f"supplier/{supplier_filter}"
    )
    own = [
        row
        for row in rows
        if row.contract_id is not None
        and row.run_id in (tracker.run_id(), None)
        and row.run_id not in reserved
        and _profile_fits(
            row.profile,
            profile_filter,
            supplier_owner=supplier_owner,
            supplier_allowed=bool(supplier_allowed),
        )
    ]
    for row in own:
        if row.status != generator_servers.DESTROYING:
            continue
        link = _row_link(row)
        tracker.track_teardown(
            link,
            provider=tracker.provider_for(row.contract_id or ""),
            journal=tracker.journal_for(row.contract_id or ""),
            server_id=row.id,
        )
        logger.bind(
            contract_id=row.contract_id,
            row_id=row.id,
            status=row.status,
        ).info("Тик генерации: повтор разрушения сервера прошлого прохода")
    adoptable = [row for row in own if row.status in _ADOPTABLE]
    for row in adoptable:
        tracker.set_candidate(
            _row_link(row),
            provider=tracker.provider_for(row.contract_id or ""),
            journal=tracker.journal_for(row.contract_id or ""),
            server_id=row.id,
            profile=row.profile,
        )
        logger.bind(
            contract_id=row.contract_id,
            row_id=row.id,
            status=row.status,
        ).info("Тик генерации: найден сервер прошлого прохода для подхвата")


def _profile_fits(
    candidate: str | None,
    wanted: str | None,
    *,
    supplier_owner: str | None = None,
    supplier_allowed: bool = True,
) -> bool:
    """Return whether a journal profile fits the optional tick filter."""
    if not supplier_allowed:
        return False
    if supplier_owner is not None:
        return candidate is None or candidate == supplier_owner
    if wanted is None or candidate is None:
        return True
    return (
        candidate == wanted or candidate.endswith(f"/{wanted}") or wanted.endswith(f"/{candidate}")
    )


def _row_link(row: generator_servers.GeneratorServerRow) -> dict[str, Any]:
    """Convert one journal row into a safe server adoption link."""
    return {
        "contract_id": row.contract_id,
        "ip": row.ip or "",
        "port": row.port,
        "gpu": row.gpu or "",
        "image": row.image or "",
        "server_id": row.id,
        "label": GENERATOR_LABEL,
    }


__all__ = ["run_generate_tick"]
