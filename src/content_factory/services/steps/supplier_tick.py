"""Tick of supplier recipe steps under the ``supplier/<id>`` owner.

Supplier steps live in the same queue, settings and guard tables as profiles,
but their owner is ``supplier/<id>``. One tick runs one bounded pass of every
matching supplier step of the selected work type. A scheduled tick honours the
mode and records the guard outcome; a manual tick executes even in ``manual``
and leaves settings and state untouched. Supplier work never touches profiles
or stock.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.db.item_queries import list_items
from content_factory.db.steps import get_settings
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, WorkType
from content_factory.schemas.cubes.runner import StepPassReport
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.catalog import RecipeStepBinding
from content_factory.schemas.steps.settings import (
    StepMode,
    StepSettings,
    TickOutcome,
    require_step_id,
)
from content_factory.schemas.steps.tick import (
    RecipeStepTick,
    RecipeTickReport,
    combine_reports,
)
from content_factory.schemas.suppliers.registry import (
    SupplierInfo,
    is_safe_supplier_id,
    require_supplier_id,
    supplier_owner_id,
)
from content_factory.services.cubes import (
    CubeRegistry,
    ItemStatePort,
    default_registry,
    run_step_pass,
)
from content_factory.services.cubes.service import PassServerTracker
from content_factory.services.steps.catalog import supplier_step_bindings
from content_factory.services.steps.service import record_tick
from content_factory.services.suppliers import get_supplier, list_suppliers

_EMPTY_REPORT = StepPassReport()


def run_supplier_tick(
    connection: Connection,
    *,
    data_dir: Path,
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    supplier: str | None = None,
    step: str | None = None,
    registry: CubeRegistry | None = None,
    now: datetime | None = None,
    context_factory: Callable[[SupplierInfo], CubeContext] | None = None,
) -> RecipeTickReport:
    """Run one pass of every supplier recipe step of *work_type*.

    Args:
        connection: Open connection to the operational database.
        data_dir: Root of the runtime data directory.
        work_type: Cube work type served by this tick.
        config: Global generator settings for default lookup compatibility.
        scheduled: Whether the tick was started by a Prefect schedule.
        supplier: Optional safe supplier filter.
        step: Optional recipe step id filter.
        registry: Cube registry; the process registry when omitted.
        now: Moment of the tick; defaults to UTC now.
        context_factory: Optional builder of the cube context of one supplier.

    Returns:
        Per-step outcomes with ``profile_id`` set to ``supplier/<id>``.
    """
    moment = now or datetime.now(UTC)
    cubes = registry if registry is not None else default_registry()
    suppliers = _filter_suppliers(data_dir, supplier, cubes=cubes)
    if supplier is not None and not suppliers:
        return RecipeTickReport()
    step_filter = _filter_step(step)
    if step is not None and step_filter is None:
        return RecipeTickReport()
    results, step_matched = _tick_suppliers(
        connection,
        data_dir=data_dir,
        suppliers=suppliers,
        work_type=work_type,
        config=config,
        scheduled=scheduled,
        supplier_filtered=supplier is not None,
        step_filter=step_filter,
        cubes=cubes,
        now=moment,
        context_factory=context_factory,
    )
    if step_filter is not None and not step_matched:
        logger.bind(step=step_filter, work_type=work_type.value).warning(
            "Шаг {} не найден для тика поставщиков {}", step_filter, work_type.value
        )
    return RecipeTickReport(results=tuple(results))


def _tick_suppliers(
    connection: Connection,
    *,
    data_dir: Path,
    suppliers: tuple[SupplierInfo, ...],
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    supplier_filtered: bool,
    step_filter: str | None,
    cubes: CubeRegistry,
    now: datetime,
    context_factory: Callable[[SupplierInfo], CubeContext] | None,
) -> tuple[list[RecipeStepTick], bool]:
    """Tick every matching supplier and return results plus step match flag."""
    results: list[RecipeStepTick] = []
    step_matched = False
    for item in suppliers:
        found, matched = _tick_supplier(
            connection,
            data_dir=data_dir,
            supplier=item,
            work_type=work_type,
            config=config,
            scheduled=scheduled,
            supplier_filtered=supplier_filtered,
            step_filter=step_filter,
            cubes=cubes,
            now=now,
            context_factory=context_factory,
        )
        results.extend(found)
        step_matched = step_matched or matched
    return results, step_matched


def _tick_supplier(
    connection: Connection,
    *,
    data_dir: Path,
    supplier: SupplierInfo,
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    supplier_filtered: bool,
    step_filter: str | None,
    cubes: CubeRegistry,
    now: datetime,
    context_factory: Callable[[SupplierInfo], CubeContext] | None,
) -> tuple[list[RecipeStepTick], bool]:
    """Tick matching steps of one supplier and report whether any matched."""
    try:
        bindings = supplier_step_bindings(supplier, cubes=cubes)
    except (SupplierError, ProfileError) as ex:
        logger.bind(supplier=supplier.id, error=ex, error_type=type(ex).__name__).warning(
            "Поставщик {} пропущен: {}", supplier.id, ex
        )
        return [], False
    results: list[RecipeStepTick] = []
    matched = False
    for binding in bindings:
        if binding.work_type is not work_type:
            continue
        if step_filter is not None and binding.id != step_filter:
            continue
        matched = True
        results.append(
            _tick_binding(
                connection,
                data_dir=data_dir,
                supplier=supplier,
                binding=binding,
                config=config,
                scheduled=scheduled,
                registry=cubes,
                now=now,
                context_factory=context_factory,
            )
        )
    if supplier_filtered and step_filter is not None and not matched:
        logger.bind(
            supplier=supplier.id,
            step=step_filter,
            work_type=work_type.value,
        ).warning(
            "Шаг {} не найден в рецепте поставщика {} для тика {}",
            step_filter,
            supplier.id,
            work_type.value,
        )
    return results, matched


def _filter_suppliers(
    data_dir: Path,
    wanted: str | None,
    *,
    cubes: CubeRegistry,
) -> tuple[SupplierInfo, ...]:
    """Apply an optional safe supplier filter, logging and skipping bad ids."""
    if wanted is None:
        return list_suppliers(data_dir, cubes=cubes)
    if not is_safe_supplier_id(wanted):
        logger.bind(supplier=wanted).warning(
            "Недопустимый id поставщика для тика шагов: {}; тик пропущен", wanted
        )
        return ()
    try:
        return (get_supplier(data_dir, wanted, cubes=cubes),)
    except SupplierError as ex:
        logger.bind(supplier=wanted, error=ex, error_type=type(ex).__name__).warning(
            "Поставщик {} не найден или сломан; тик шагов пропущен: {}", wanted, ex
        )
        return ()


def _filter_step(step: str | None) -> str | None:
    """Validate the optional recipe step id filter."""
    if step is None:
        return None
    try:
        return require_step_id(step)
    except ValueError as ex:
        logger.bind(step=step, error=ex, error_type=type(ex).__name__).warning(
            "Недопустимый id шага для тика: {}; тик пропущен", ex
        )
        return None


def _load_binding_settings(
    connection: Connection,
    owner: str,
    binding: RecipeStepBinding,
    config: GeneratorConfig,
    scheduled: bool,
) -> StepSettings | RecipeStepTick:
    """Read step settings or return a failed tick descriptor."""
    try:
        return get_settings(connection, owner, binding.id, config, binding.work_type)
    except Exception as ex:  # a broken settings read must not stop other steps
        return _settings_failure(owner, binding, scheduled, ex)


def _tick_binding(
    connection: Connection,
    *,
    data_dir: Path,
    supplier: SupplierInfo,
    binding: RecipeStepBinding,
    config: GeneratorConfig,
    scheduled: bool,
    registry: CubeRegistry,
    now: datetime,
    context_factory: Callable[[SupplierInfo], CubeContext] | None,
) -> RecipeStepTick:
    """Run one supplier step binding and apply guard semantics for its mode."""
    owner = supplier_owner_id(supplier.id)
    loaded = _load_binding_settings(connection, owner, binding, config, scheduled)
    if isinstance(loaded, RecipeStepTick):
        return loaded
    settings = loaded
    if scheduled and settings.mode is not StepMode.AUTO:
        return _skip_scheduled(connection, supplier, binding, settings, now)
    report, pass_error = _run_binding_pass(
        connection,
        data_dir=data_dir,
        supplier=supplier,
        owner=owner,
        binding=binding,
        settings=settings,
        registry=registry,
        now=now,
        context_factory=context_factory,
    )
    outcome, tick_error, reason = _outcome(
        connection,
        owner=owner,
        binding=binding,
        report=report,
        pass_error=pass_error,
    )
    _log_tick(owner, binding.id, outcome, report, reason)
    if scheduled:
        _record_safe(
            connection,
            settings,
            outcome,
            now=now,
            error=tick_error if outcome is TickOutcome.FAILED else None,
        )
    return RecipeStepTick(
        profile_id=owner,
        step=binding.id,
        work_type=binding.work_type,
        outcome=outcome,
        report=report,
        scheduled=scheduled,
        reason=reason,
    )


def _settings_failure(
    owner: str,
    binding: RecipeStepBinding,
    scheduled: bool,
    error: Exception,
) -> RecipeStepTick:
    """Build the failed outcome of an unreadable step settings row."""
    reason = f"не удалось прочитать настройки шага: {error}"
    logger.bind(
        profile_id=owner,
        step=binding.id,
        error=error,
        error_type=type(error).__name__,
    ).error("Настройки шага {} владельца {} недоступны: {}", binding.id, owner, error)
    return RecipeStepTick(
        profile_id=owner,
        step=binding.id,
        work_type=binding.work_type,
        outcome=TickOutcome.FAILED,
        report=_EMPTY_REPORT,
        scheduled=scheduled,
        reason=reason,
    )


def _skip_scheduled(
    connection: Connection,
    supplier: SupplierInfo,
    binding: RecipeStepBinding,
    settings: StepSettings,
    now: datetime,
) -> RecipeStepTick:
    """Record and return the skipped outcome of a manual supplier step."""
    owner = supplier_owner_id(supplier.id)
    _record_safe(connection, settings, TickOutcome.SKIPPED, now=now)
    logger.bind(
        profile_id=owner,
        step=binding.id,
        mode=settings.mode.value,
    ).info(
        "Тик шага {} поставщика {} пропущен: режим {}",
        binding.id,
        supplier.id,
        settings.mode.value,
    )
    return RecipeStepTick(
        profile_id=owner,
        step=binding.id,
        work_type=binding.work_type,
        outcome=TickOutcome.SKIPPED,
        report=_EMPTY_REPORT,
        scheduled=True,
        reason="режим manual",
    )


def _run_binding_pass(
    connection: Connection,
    *,
    data_dir: Path,
    supplier: SupplierInfo,
    owner: str,
    binding: RecipeStepBinding,
    settings: StepSettings,
    registry: CubeRegistry,
    now: datetime,
    context_factory: Callable[[SupplierInfo], CubeContext] | None,
) -> tuple[StepPassReport, str | None]:
    """Run bounded passes over every variant occurrence of a supplier step."""
    try:
        context = (
            build_supplier_cube_context(data_dir, supplier)
            if context_factory is None
            else context_factory(supplier)
        )
    except Exception as ex:
        logger.bind(
            profile_id=owner,
            step=binding.id,
            error=ex,
            error_type=type(ex).__name__,
        ).error(
            "Не удалось подготовить контекст шага {} поставщика {}: {}", binding.id, supplier.id, ex
        )
        return _EMPTY_REPORT, f"не удалось подготовить контекст шага: {ex}"
    total = _EMPTY_REPORT
    remaining = settings.limit
    for entry in binding.entries:
        if remaining <= 0:
            break
        try:
            cube = registry.resolve(entry.step.cube)
            report = run_step_pass(
                connection,
                owner,
                entry.variant,
                entry.step,
                cube,
                entry.step.config,
                context,
                remaining,
                now,
            )
        except Exception as ex:
            logger.bind(
                profile_id=owner,
                step=binding.id,
                variant=entry.variant.id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Проход шага {} поставщика {} прерван: {}", binding.id, supplier.id, ex)
            return total, f"проход шага прерван: {ex}"
        total = combine_reports(total, report)
        remaining -= report.claimed
    return total, None


def _outcome(
    connection: Connection,
    *,
    owner: str,
    binding: RecipeStepBinding,
    report: StepPassReport,
    pass_error: str | None,
) -> tuple[TickOutcome, str | None, str | None]:
    """Map pass counters to a tick outcome, error and observable reason."""
    if pass_error is not None:
        return TickOutcome.FAILED, pass_error, pass_error
    code = report.code
    if report.progressed:
        if code == "done":
            return TickOutcome.SUCCESS, None, None
        return TickOutcome.PROGRESS, None, None
    if report.failed > 0:
        reason = f"постоянных ошибок: {report.failed}"
        return TickOutcome.FAILED, reason, reason
    if report.retry > 0:
        reason = f"временных повторов: {report.retry}, очередь не продвинулась"
        return TickOutcome.IDLE, None, reason
    if report.claimed == 0:
        pending = _pending_count(connection, owner, binding.id)
        if pending > 0:
            reason = f"очередь не пуста ({pending} в ожидании), но шаг ничего не взял"
            return TickOutcome.IDLE, None, reason
        return TickOutcome.NEUTRAL, None, None
    reason = "шаг не продвинул очередь"
    return TickOutcome.IDLE, None, reason


def _pending_count(connection: Connection, profile_id: str, step_id: str) -> int:
    """Return whether queued items wait for the step; unreadable queue is zero."""
    try:
        rows = list_items(
            connection,
            profile_id,
            step_id=step_id,
            status=("queued", "running"),
            limit=1,
        )
    except Exception as ex:  # queue diagnostics must not break the tick
        logger.bind(
            profile_id=profile_id,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось проверить очередь шага {} владельца {}", step_id, profile_id)
        return 0
    return len(rows)


def _record_safe(
    connection: Connection,
    settings: StepSettings,
    outcome: TickOutcome,
    *,
    now: datetime,
    error: str | None = None,
) -> None:
    """Record a guard tick; database and alert failures never stop the flow."""
    try:
        record_tick(connection, settings, outcome, now=now, error=error)
    except Exception as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=str(settings.step),
            error=ex,
            error_type=type(ex).__name__,
        ).error(
            "Не удалось записать исход {} шага {} владельца {}",
            outcome.value,
            settings.step,
            settings.profile_id,
        )


def _log_tick(
    profile_id: str,
    step_id: str,
    outcome: TickOutcome,
    report: StepPassReport,
    reason: str | None,
) -> None:
    """Log the outcome summary; a non-empty idle queue is never silent."""
    bind = logger.bind(
        profile_id=profile_id,
        step=step_id,
        outcome=outcome.value,
        claimed=report.claimed,
        ok=report.ok,
        rejected=report.rejected,
        retry=report.retry,
        failed=report.failed,
        released=report.released,
        reason=reason,
    )
    if outcome in (TickOutcome.IDLE, TickOutcome.FAILED):
        bind.warning(
            "Тик шага {} владельца {}: исход {}, причина: {}",
            step_id,
            profile_id,
            outcome.value,
            reason or "нет",
        )
    else:
        bind.info("Тик шага {} владельца {}: исход {}", step_id, profile_id, outcome.value)


def supplier_work_dir(data_dir: Path, supplier_id: str) -> Path:
    """Create and return the safe work directory of one supplier.

    Every component below ``data_dir`` must be a real directory, never a
    symlink or a file, and the resolved path must stay inside the suppliers
    work root.

    Raises:
        SupplierError: The id is unsafe, a component is a symlink/file or the
            directory cannot be created.
    """
    sid = require_supplier_id(supplier_id)
    try:
        root = data_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
    except OSError as ex:
        raise SupplierError(f"не удалось подготовить корень данных {data_dir}: {ex}") from ex
    current = root
    expected = root
    for part in ("work", "suppliers", sid):
        current = current / part
        expected = expected / part
        if current.is_symlink():
            raise SupplierError(f"рабочий каталог поставщика не может быть symlink: {current}")
        if current.exists() and not current.is_dir():
            raise SupplierError(f"рабочий каталог поставщика не является каталогом: {current}")
        try:
            current.mkdir(exist_ok=True)
        except OSError as ex:
            raise SupplierError(f"не удалось создать рабочий каталог {current}: {ex}") from ex
        resolved = current.resolve()
        if resolved != expected or not resolved.is_relative_to(root):
            raise SupplierError(f"рабочий каталог поставщика выходит за корень данных: {current}")
    return current


def build_supplier_cube_context(
    data_dir: Path,
    supplier: SupplierInfo,
    state: ItemStatePort | None = None,
    *,
    servers: PassServerTracker | None = None,
) -> CubeContext:
    """Return a supplier cube context with durable state and safe work dir.

    Raises:
        SupplierError: The supplier work directory is unsafe or unavailable.
    """
    work_dir = supplier_work_dir(data_dir, supplier.id)
    return CubeContext(
        data_dir=data_dir,
        work_dir=work_dir,
        state=state if state is not None else ItemStatePort(),
        servers=servers,
    )


__all__ = [
    "build_supplier_cube_context",
    "run_supplier_tick",
    "supplier_work_dir",
]
