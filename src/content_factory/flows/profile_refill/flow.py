"""Scheduled refill of auto generator profiles with the step guard."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow
from prefect.deployments import run_deployment

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.lock import GENERATOR_LOCK, UNIQ_LOCK, lock_path, try_acquire
from content_factory.db.sources import count_available_sources
from content_factory.db.steps import get_state, list_settings
from content_factory.db.stock import count_ready
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    TickOutcome,
    TripVerdict,
)
from content_factory.services.profiles import decide_refill, list_profiles, title_policy
from content_factory.services.steps import record_tick
from content_factory.services.stock import sync_stock


@flow(name="profile_refill")
def profile_refill(
    starter: Callable[[str, int, ContentType], None] | None = None,
    uniq_starter: Callable[[str, int], None] | None = None,
) -> str:
    """Выполнить один тик добора профилей и вернуть код исхода.

    Участвуют профили с режимом ``auto`` и положительной целью. Для
    генерации профили перебираются по id и проверяются по остатку видео и
    фото: первый профиль, у которого остаток не выше порога, запускает
    ``generate_batch`` на нехватку до цели ровно для одного типа контента.
    Внутри профиля видео проверяется раньше фото.

    Независимо от решения генерации canary-профиль с ``uniq`` в ``auto``,
    остатком не выше порога и доступными source запускает ``uniq_batch``;
    решение генерации этим не подменяется. Общий тик остаётся один, а у
    uniq свой lock и свой output namespace.

    Каждый исход записывается в guard шага: запуск — успех, пустой тик —
    прогресс, занятый шаг — нейтральный тик, ошибка запуска — провал,
    выключенный добор — пропуск (``SKIPPED``). Тик с непустой нехваткой, где
    сток не вырос с прошлой синхронизации, — простой. Достигнутый предел
    переводит пару ``(профиль, шаг)`` в ``manual`` и отправляет алерт; исход
    тогда ``trip:<профиль>``.

    Args:
        starter: Запуск партии ``starter(profile_id, count, content_type)``;
            по умолчанию создаёт flow run ``generate_batch`` и не ждёт его
            конца.
        uniq_starter: Запуск canary ``uniq_starter(profile_id, count)``; по
            умолчанию создаёт flow run ``uniq_batch``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    profiles = list_profiles(settings.data_dir)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        step_settings = list_settings(
            connection,
            (profile.id for profile in profiles),
            StepName.GENERATION,
            runtime.generator,
        )
        uniq_settings = list_settings(
            connection,
            (profile.id for profile in profiles),
            StepName.UNIQ,
            runtime.generator,
        )
        participants = _participants(profiles, step_settings)
        uniq_candidates = _uniq_candidates(profiles, uniq_settings)
        now = datetime.now(UTC)
        if not participants and not uniq_candidates:
            _record_all(connection, step_settings.values(), TickOutcome.SKIPPED, now)
            logger.bind().info(
                "Добор профилей выключен: нет профилей в режиме auto; исход disabled"
            )
            return "disabled"
        before = _counts(connection, profiles, db_path)
        sync_stock(settings.data_dir)
        after = _counts(connection, profiles, db_path)
        decision = decide_refill(profiles, step_settings, after[0], after[1])
        if decision is None:
            _record_all(connection, participants, TickOutcome.PROGRESS, now)
            gen_code = "idle" if participants else "disabled"
        else:
            gen_code = _run_decision(
                connection,
                settings.data_dir,
                decision,
                step_settings[decision.profile_id],
                before,
                after,
                starter,
                now,
            )
        uniq_code = _run_uniq(
            connection,
            settings.data_dir,
            profiles,
            uniq_settings,
            before,
            after,
            uniq_starter,
            now,
        )
        return _combine(gen_code, uniq_code, bool(participants))
    finally:
        connection.close()


def _participants(
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
) -> tuple[StepSettings, ...]:
    """Return the generation settings that may start automatically."""
    return tuple(
        settings
        for settings in (step_settings.get(profile.id) for profile in profiles)
        if settings is not None and settings.mode is StepMode.AUTO and settings.target > 0
    )


def _uniq_candidates(
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
) -> tuple[StepSettings, ...]:
    """Return the uniq settings of profiles that may run the canary."""
    return tuple(
        settings
        for settings in (step_settings.get(profile.id) for profile in profiles)
        if settings is not None and settings.mode is StepMode.AUTO and settings.target > 0
    )


def _run_uniq(
    connection: Connection,
    data_dir: Path,
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
    before: tuple[dict[str, int], dict[str, int]],
    after: tuple[dict[str, int], dict[str, int]],
    starter: Callable[[str, int], None] | None,
    now: datetime,
) -> str | None:
    """Start the single canary uniq batch, or leave an explicit reason."""
    candidates = list(_uniq_candidates(profiles, step_settings))
    if not candidates:
        return None
    if len(candidates) > 1:
        logger.bind(profiles=[item.profile_id for item in candidates]).warning(
            "Uniq canary: в режиме auto больше одного профиля; участвует первый"
        )
    settings = candidates[0]
    profile = next(profile for profile in profiles if profile.id == settings.profile_id)
    stock = after[0].get(settings.profile_id, 0)
    if stock > settings.refill_at or stock >= settings.target:
        _record(connection, settings, TickOutcome.PROGRESS, now)
        logger.bind().info(
            "Uniq canary профиля {} не нужен: остаток {}, цель {}, порог {}; исход uniq_idle",
            settings.profile_id,
            stock,
            settings.target,
            settings.refill_at,
        )
        return "uniq_idle"
    available = count_available_sources(connection, profile.language, settings.profile_id)
    if available == 0:
        _record(connection, settings, TickOutcome.IDLE, now)
        logger.bind(profile_id=settings.profile_id).warning(
            "Uniq canary профиля {} не запущен: нет доступных source, остаток {}, "
            "цель {}; исход uniq_no_sources",
            settings.profile_id,
            stock,
            settings.target,
        )
        return f"uniq_no_sources:{settings.profile_id}"
    lock = try_acquire(lock_path(data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        _record(connection, settings, TickOutcome.NEUTRAL, now)
        logger.bind().info(
            "Uniq занят: canary профиля {} отложен, остаток {}, цель {}; исход uniq_busy",
            settings.profile_id,
            stock,
            settings.target,
        )
        return "uniq_busy"
    lock.release()
    start = starter or _start_uniq_deployment
    count = settings.target - stock
    try:
        start(settings.profile_id, count)
    except Exception as ex:
        logger.bind().error(
            "Не удалось запустить uniq canary профиля {}: {}: {}; исход uniq_start_failed",
            settings.profile_id,
            type(ex).__name__,
            ex,
        )
        verdict = _record(
            connection,
            settings,
            TickOutcome.FAILED,
            now,
            error=f"{type(ex).__name__}: {ex}",
        )
        return "uniq_trip" if verdict.reason is not None else "uniq_start_failed"
    grew = after[0].get(settings.profile_id, 0) > before[0].get(settings.profile_id, 0)
    verdict = _record(
        connection,
        settings,
        _success_outcome(connection, settings, grew),
        now,
    )
    logger.bind().info(
        "Запущен uniq canary профиля {}: остаток {}, цель {}, порог {}, нужно {}; "
        "исход uniq_started",
        settings.profile_id,
        stock,
        settings.target,
        settings.refill_at,
        count,
    )
    return "uniq_trip" if verdict.reason is not None else f"uniq_started:{settings.profile_id}"


def _combine(gen_code: str, uniq_code: str | None, gen_participants: bool) -> str:
    """Join the independent generation and uniq outcomes for the tick."""
    if uniq_code is None:
        return gen_code
    if not gen_participants:
        return uniq_code
    return f"{gen_code}|{uniq_code}"


def _counts(
    connection: Connection,
    profiles: Iterable[ProfileInfo],
    db_path: Path,
) -> tuple[dict[str, int], dict[str, int]]:
    """Return the ready video and photo stock of every profile."""
    profile_list = tuple(profiles)
    return (
        {
            profile.id: count_ready(
                connection,
                db_path,
                profile.id,
                needs_title=title_policy(profile.delivery.title).needs_generation,
            )
            for profile in profile_list
        },
        {
            profile.id: count_ready(
                connection,
                db_path,
                profile.id,
                needs_title=False,
                content_type=ContentType.PHOTO,
            )
            for profile in profile_list
        },
    )


def _record_all(
    connection: Connection,
    settings: Iterable[StepSettings],
    outcome: TickOutcome,
    now: datetime,
) -> None:
    """Record one outcome for every participating profile."""
    for item in settings:
        _record(connection, item, outcome, now)


def _run_decision(
    connection: Connection,
    data_dir: Path,
    decision: RefillDecision,
    settings: StepSettings,
    before: tuple[dict[str, int], dict[str, int]],
    after: tuple[dict[str, int], dict[str, int]],
    starter: Callable[[str, int, ContentType], None] | None,
    now: datetime,
) -> str:
    """Start the chosen batch, record the tick and apply the guard."""
    grew = _stock_grew(decision, before, after)
    lock = try_acquire(lock_path(data_dir / DB_DIR, GENERATOR_LOCK))
    if lock is None:
        _record(connection, settings, TickOutcome.NEUTRAL, now)
        logger.bind().info(
            "Генератор занят: добор профиля {} ({}) отложен, остаток {}, цель {}, порог {}, "
            "нужно {}; исход generator_busy",
            decision.profile_id,
            decision.content_type.value,
            decision.target - decision.count,
            decision.target,
            decision.refill_at,
            decision.count,
        )
        return "generator_busy"
    lock.release()
    start = starter or _start_deployment
    code: str
    outcome: TickOutcome
    error: str | None
    try:
        start(decision.profile_id, decision.count, decision.content_type)
    except Exception as ex:
        logger.bind().error(
            "Не удалось запустить добор профиля {} ({}): {}: {}; исход start_failed",
            decision.profile_id,
            decision.content_type.value,
            type(ex).__name__,
            ex,
        )
        code = "start_failed"
        outcome = TickOutcome.FAILED
        error = f"{type(ex).__name__}: {ex}"
    else:
        code = f"started:{decision.profile_id}"
        outcome = _success_outcome(connection, settings, grew)
        error = None
        logger.bind().info(
            "Запущен добор профиля {} ({}): остаток {}, цель {}, порог {}, нужно {}; исход started",
            decision.profile_id,
            decision.content_type.value,
            decision.target - decision.count,
            decision.target,
            decision.refill_at,
            decision.count,
        )
    verdict = _record(connection, settings, outcome, now, error=error)
    return f"trip:{decision.profile_id}" if verdict.reason is not None else code


def _success_outcome(
    connection: Connection,
    settings: StepSettings,
    grew: bool,
) -> TickOutcome:
    """Return ``IDLE`` when a started batch did not raise the stock since the last tick.

    The first observed tick has no baseline in the state and counts as a
    success.
    """
    state = get_state(connection, settings.profile_id, settings.step)
    if state.last_tick_at is None or grew:
        return TickOutcome.SUCCESS
    return TickOutcome.IDLE


def _stock_grew(
    decision: RefillDecision,
    before: tuple[dict[str, int], dict[str, int]],
    after: tuple[dict[str, int], dict[str, int]],
) -> bool:
    """Return whether the chosen content type gained stock since the last tick."""
    index = 0 if decision.content_type is ContentType.VIDEO else 1
    return after[index].get(decision.profile_id, 0) > before[index].get(decision.profile_id, 0)


def _record(
    connection: Connection,
    settings: StepSettings,
    outcome: TickOutcome,
    now: datetime,
    *,
    error: str | None = None,
) -> TripVerdict:
    """Record one tick and log a trip with its profile, step and reason."""
    verdict = record_tick(connection, settings, outcome, now=now, error=error)
    if verdict.reason is not None:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            reason=verdict.reason,
        ).warning(
            "Шаг {} профиля {} остановлен: {}",
            settings.step.value,
            settings.profile_id,
            verdict.reason,
        )
    return verdict


def _start_deployment(
    profile_id: str,
    count: int,
    content_type: ContentType,
) -> None:
    """Create a ``generate_batch`` flow run without waiting for its end."""
    run_deployment(
        "generate_batch/generate_batch",
        parameters={
            "profiles": profile_id,
            "count": count,
            "content_type": content_type.value,
        },
        timeout=0,
    )


def _start_uniq_deployment(profile_id: str, count: int) -> None:
    """Create a ``uniq_batch`` flow run without waiting for its end."""
    run_deployment(
        "uniq_batch/uniq_batch",
        parameters={"profiles": profile_id, "count": count},
        timeout=0,
    )


__all__ = ["profile_refill"]
