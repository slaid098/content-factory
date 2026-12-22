"""Tick of recipe steps grouped by cube work type and step guard.

One tick runs one bounded pass of every recipe step of the selected work type:
``llm`` for language-model checks and calls, ``local`` for pure local cubes.
A scheduled tick honours the step mode and records every outcome in the step
guard. A manual or forced pass (``scheduled=False``) executes even when the
step is paused and leaves the settings and guard state untouched.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.db.item_queries import list_items
from content_factory.db.steps import get_settings
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, WorkType
from content_factory.schemas.cubes.runner import StepPassReport
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import ProfileInfo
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
from content_factory.services.cubes import CubeRegistry, default_registry, run_step_pass
from content_factory.services.cubes.service import ItemStatePort
from content_factory.services.profiles import is_safe_profile_id, list_profiles
from content_factory.services.steps.catalog import profile_step_bindings
from content_factory.services.steps.service import record_tick

_EMPTY_REPORT = StepPassReport()


def run_recipe_tick(
    connection: Connection,
    *,
    data_dir: Path,
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    profile: str | None = None,
    step: str | None = None,
    registry: CubeRegistry | None = None,
    now: datetime | None = None,
    context_factory: Callable[[ProfileInfo], CubeContext] | None = None,
) -> RecipeTickReport:
    """Run one pass of every recipe step of *work_type*.

    Args:
        connection: Open connection to the operational database.
        data_dir: Root of the runtime data directory.
        work_type: Cube work type served by this tick (``llm`` or ``local``).
        config: Global generator settings for default lookup compatibility.
        scheduled: Whether the tick was started by a Prefect schedule.
        profile: Optional safe profile filter (``category/name`` or canonical).
        step: Optional recipe step id filter.
        registry: Cube registry; the process registry when omitted.
        now: Moment of the tick; defaults to UTC now.
        context_factory: Optional builder of the cube context of one profile.

    Returns:
        Per-step outcomes and the aggregate flow result code.
    """
    moment = now or datetime.now(UTC)
    cubes = registry if registry is not None else default_registry()
    profiles = _filter_profiles(list_profiles(data_dir), profile)
    if profile is not None and not profiles:
        return RecipeTickReport()
    step_filter = _filter_step(step)
    if step is not None and step_filter is None:
        return RecipeTickReport()
    results, step_matched = _tick_profiles(
        connection,
        data_dir=data_dir,
        profiles=profiles,
        work_type=work_type,
        config=config,
        scheduled=scheduled,
        profile_filtered=profile is not None,
        step_filter=step_filter,
        cubes=cubes,
        now=moment,
        context_factory=context_factory,
    )
    if step_filter is not None and not step_matched:
        logger.bind(step=step_filter, work_type=work_type.value).warning(
            "Шаг {} не найден для тика {}", step_filter, work_type.value
        )
    return RecipeTickReport(results=tuple(results))


def _tick_profiles(
    connection: Connection,
    *,
    data_dir: Path,
    profiles: tuple[ProfileInfo, ...],
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    profile_filtered: bool,
    step_filter: str | None,
    cubes: CubeRegistry,
    now: datetime,
    context_factory: Callable[[ProfileInfo], CubeContext] | None,
) -> tuple[list[RecipeStepTick], bool]:
    """Tick every matching profile and return results plus step match flag."""
    results: list[RecipeStepTick] = []
    step_matched = False
    for item in profiles:
        found, matched = _tick_profile(
            connection,
            data_dir=data_dir,
            profile=item,
            work_type=work_type,
            config=config,
            scheduled=scheduled,
            profile_filtered=profile_filtered,
            step_filter=step_filter,
            cubes=cubes,
            now=now,
            context_factory=context_factory,
        )
        results.extend(found)
        step_matched = step_matched or matched
    return results, step_matched


def _tick_profile(
    connection: Connection,
    *,
    data_dir: Path,
    profile: ProfileInfo,
    work_type: WorkType,
    config: GeneratorConfig,
    scheduled: bool,
    profile_filtered: bool,
    step_filter: str | None,
    cubes: CubeRegistry,
    now: datetime,
    context_factory: Callable[[ProfileInfo], CubeContext] | None,
) -> tuple[list[RecipeStepTick], bool]:
    """Tick matching steps of one profile and report whether any matched."""
    try:
        bindings = profile_step_bindings(profile, cubes=cubes)
    except ProfileError as ex:
        logger.bind(profile_id=profile.id, error=ex, error_type=type(ex).__name__).warning(
            "Профиль {} пропущен: {}", profile.id, ex
        )
        return [], False
    if not bindings:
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
                profile=profile,
                binding=binding,
                config=config,
                scheduled=scheduled,
                registry=cubes,
                now=now,
                context_factory=context_factory,
            )
        )
    if profile_filtered and step_filter is not None and not matched:
        logger.bind(profile_id=profile.id, step=step_filter, work_type=work_type.value).warning(
            "Шаг {} не найден в рецепте профиля {} для тика {}",
            step_filter,
            profile.id,
            work_type.value,
        )
    return results, matched


def _filter_profiles(
    profiles: tuple[ProfileInfo, ...],
    wanted: str | None,
) -> tuple[ProfileInfo, ...]:
    """Apply an optional safe profile filter, logging and skipping bad ids."""
    if wanted is None:
        return profiles
    if not is_safe_profile_id(wanted):
        logger.bind(profile=wanted).warning(
            "Недопустимый id профиля для тика шагов: {}; тик пропущен", wanted
        )
        return ()
    selected = tuple(item for item in profiles if item.id == wanted or item.public_id == wanted)
    if not selected:
        logger.bind(profile=wanted).warning(
            "Профиль {} не найден или сломан; тик шагов пропущен", wanted
        )
    return selected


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


def _tick_binding(
    connection: Connection,
    *,
    data_dir: Path,
    profile: ProfileInfo,
    binding: RecipeStepBinding,
    config: GeneratorConfig,
    scheduled: bool,
    registry: CubeRegistry,
    now: datetime,
    context_factory: Callable[[ProfileInfo], CubeContext] | None,
) -> RecipeStepTick:
    """Run one step binding and apply guard semantics for its mode."""
    try:
        settings = get_settings(
            connection,
            profile.id,
            binding.id,
            config,
            binding.work_type,
        )
    except Exception as ex:  # a broken settings read must not stop other steps
        return _settings_failure(profile, binding, scheduled, ex)
    if scheduled and settings.mode is not StepMode.AUTO:
        return _skip_scheduled(connection, profile, binding, settings, now)
    report, pass_error = _run_binding_pass(
        connection,
        data_dir=data_dir,
        profile=profile,
        binding=binding,
        settings=settings,
        registry=registry,
        now=now,
        context_factory=context_factory,
    )
    outcome, tick_error, reason = _outcome(
        connection,
        profile=profile,
        binding=binding,
        report=report,
        pass_error=pass_error,
    )
    _log_tick(profile.id, binding.id, outcome, report, reason)
    if scheduled:
        _record_safe(
            connection,
            settings,
            outcome,
            now=now,
            error=tick_error if outcome is TickOutcome.FAILED else None,
        )
    return RecipeStepTick(
        profile_id=profile.id,
        step=binding.id,
        work_type=binding.work_type,
        outcome=outcome,
        report=report,
        scheduled=scheduled,
        reason=reason,
    )


def _settings_failure(
    profile: ProfileInfo,
    binding: RecipeStepBinding,
    scheduled: bool,
    error: Exception,
) -> RecipeStepTick:
    """Build the failed outcome of an unreadable step settings row."""
    reason = f"не удалось прочитать настройки шага: {error}"
    logger.bind(
        profile_id=profile.id,
        step=binding.id,
        error=error,
        error_type=type(error).__name__,
    ).error("Настройки шага {} профиля {} недоступны: {}", binding.id, profile.id, error)
    return RecipeStepTick(
        profile_id=profile.id,
        step=binding.id,
        work_type=binding.work_type,
        outcome=TickOutcome.FAILED,
        report=_EMPTY_REPORT,
        scheduled=scheduled,
        reason=reason,
    )


def _skip_scheduled(
    connection: Connection,
    profile: ProfileInfo,
    binding: RecipeStepBinding,
    settings: StepSettings,
    now: datetime,
) -> RecipeStepTick:
    """Record and return the skipped outcome of a manual step."""
    _record_safe(connection, settings, TickOutcome.SKIPPED, now=now)
    logger.bind(
        profile_id=profile.id,
        step=binding.id,
        mode=settings.mode.value,
    ).info(
        "Тик шага {} профиля {} пропущен: режим {}",
        binding.id,
        profile.id,
        settings.mode.value,
    )
    return RecipeStepTick(
        profile_id=profile.id,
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
    profile: ProfileInfo,
    binding: RecipeStepBinding,
    settings: StepSettings,
    registry: CubeRegistry,
    now: datetime,
    context_factory: Callable[[ProfileInfo], CubeContext] | None,
) -> tuple[StepPassReport, str | None]:
    """Run bounded passes over every variant occurrence of the step."""
    context = (
        _cube_context(data_dir, profile) if context_factory is None else context_factory(profile)
    )
    total = _EMPTY_REPORT
    remaining = settings.limit
    for entry in binding.entries:
        if remaining <= 0:
            break
        try:
            cube = registry.resolve(entry.step.cube)
            report = run_step_pass(
                connection,
                profile.id,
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
                profile_id=profile.id,
                step=binding.id,
                variant=entry.variant.id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Проход шага {} профиля {} прерван: {}", binding.id, profile.id, ex)
            return total, f"проход шага прерван: {ex}"
        total = combine_reports(total, report)
        remaining -= report.claimed
    return total, None


def _outcome(
    connection: Connection,
    *,
    profile: ProfileInfo,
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
        pending = _pending_count(connection, profile.id, binding.id)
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
        ).warning("Не удалось проверить очередь шага {} профиля {}", step_id, profile_id)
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
            "Не удалось записать исход {} шага {} профиля {}",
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
            "Тик шага {} профиля {}: исход {}, причина: {}",
            step_id,
            profile_id,
            outcome.value,
            reason or "нет",
        )
    else:
        bind.info(
            "Тик шага {} профиля {}: исход {}",
            step_id,
            profile_id,
            outcome.value,
        )


def build_cube_context(
    data_dir: Path,
    profile: ProfileInfo,
    state: ItemStatePort | None = None,
) -> CubeContext:
    """Return a CubeContext with durable item state and a safe work directory."""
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
        state=state if state is not None else ItemStatePort(),
    )


def _cube_context(data_dir: Path, profile: ProfileInfo) -> CubeContext:
    """Return the default per-profile cube context of recipe ticks."""
    return build_cube_context(data_dir, profile)


__all__ = ["build_cube_context", "run_recipe_tick"]
