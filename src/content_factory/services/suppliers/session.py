"""Manual supplier run session: one server per worker, one item at a time.

The session is the supplier-agnostic start core of production. Suppliers are
grouped by the server profile declared in their own data, every worker rents
one server, walks the recipe steps of each item in order and counts an item as
accepted only after its final step reaches the raw pool. A rejected artifact
leaves the work tree for the reject store and a replacement item with the next
``refill-<seq:06dd>`` key is enqueued immediately. The server of a worker is
destroyed in ``finally`` and immediately after the worker has accepted
``items_per_server`` units, so no idle lease is left to expire.

Workers take items from the shared production queue and lease one item with
the regular ``lease_owner``/``lease_until`` claim, so two workers never run
the same item. Temporary failures stay queued for the next attempt, permanent
failures are marked ``failed`` by the cube step itself, and the session never
interprets a transient error as a permanent one.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.db.item_queries import list_items
from content_factory.db.item_store import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_REJECTED,
)
from content_factory.db.steps import get_settings
from content_factory.exceptions.cubes import CubeError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, WorkType
from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.settings import SESSION_STEP, StepMode
from content_factory.schemas.suppliers.registry import SupplierInfo, supplier_owner_id
from content_factory.schemas.suppliers.session import (
    SessionGroupReport,
    SessionReport,
    SessionSettings,
    SessionStop,
)
from content_factory.services.cubes import (
    CubeRegistry,
    EnqueueItem,
    default_registry,
    enqueue_items,
    run_step_pass,
)
from content_factory.services.cubes.service import PassServerTracker
from content_factory.services.suppliers.refill import (
    available_raw_count,
    next_supplier_seq,
    pending_item_count,
)
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.services.suppliers.rejects import store_reject

_MAX_ITEM_ATTEMPTS = 3
"""Temporary retries of one item inside one session before it is left queued."""

_ARTIFACT_KEYS = ("media", "path", "image", "video", "file", "files")


def _utc_now() -> datetime:
    """Return the current UTC moment for one queue pass."""
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class _ServerProfile:
    """GPU and image of the server step declared by one supplier."""

    gpu: str
    image: str
    max_cost: float

    @property
    def key(self) -> tuple[str, str]:
        """Return the stable grouping key of the profile."""
        return (self.gpu, self.image)

    @property
    def label(self) -> str:
        """Return a readable profile label for the session report."""
        return f"{self.gpu}/{self.image}"


@dataclass(frozen=True, slots=True)
class _SupplierGroup:
    """Suppliers served by one server profile and one session run."""

    profile: _ServerProfile
    suppliers: tuple[SupplierInfo, ...]


@dataclass(frozen=True, slots=True)
class _Picked:
    """Queued or freshly enqueued item of one supplier variant."""

    supplier: SupplierInfo
    variant: RecipeVariant
    item_key: str
    step_index: int


@dataclass
class _Slot:
    """One rented server of one worker and the moment it started."""

    tracker: Any
    started: float
    max_cost: float = 0.0


class _Shared:
    """Counters, limits and stop flag shared by the workers of one group."""

    def __init__(
        self,
        group: _SupplierGroup,
        session: SessionSettings,
        *,
        clock: Callable[[], float],
        started: float,
    ) -> None:
        self.group = group
        self.session = session
        self.clock = clock
        self.deadline = started + session.session_max_minutes * 60.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.stop_reason: SessionStop | None = None
        self.accepted = 0
        self.rejected = 0
        self.failed = 0
        self._active: dict[int, tuple[float, float]] = {}
        self._closed_cost_cents = 0.0

    @property
    def lock(self) -> threading.Lock:
        """Return the lock serializing counters and key minting."""
        return self._lock

    @property
    def stopped(self) -> bool:
        """Return whether workers must stop issuing new work."""
        return self._stop.is_set()

    def stop(self, reason: SessionStop) -> None:
        """Record the first reason and wake every worker."""
        with self._lock:
            if self.stop_reason is None:
                self.stop_reason = reason
        self._stop.set()

    def add(self, *, accepted: int = 0, rejected: int = 0, failed: int = 0) -> None:
        """Add the counters of one finished item."""
        with self._lock:
            self.accepted += accepted
            self.rejected += rejected
            self.failed += failed

    def start_slot(self, worker: int, slot: _Slot) -> None:
        """Register the active server slot of a worker."""
        with self._lock:
            self._active[worker] = (slot.started, slot.max_cost)

    def close_slot(self, worker: int, slot: _Slot) -> None:
        """Close one active slot and freeze its estimated cost."""
        with self._lock:
            self._active.pop(worker, None)
            self._closed_cost_cents += _slot_cost(slot, self.clock())

    def total_cost_cents(self) -> float:
        """Return closed plus live estimated server cost in cents."""
        with self._lock:
            live = sum(
                _slot_cost_from(started, cost, self.clock())
                for started, cost in self._active.values()
            )
            return self._closed_cost_cents + live

    def limit_reason(self) -> SessionStop | None:
        """Return the limit that blocks new work at this moment, if any."""
        if self.clock() >= self.deadline:
            return SessionStop.TIME
        if (
            self.session.session_max_cost_cents > 0
            and self.total_cost_cents() >= self.session.session_max_cost_cents
        ):
            return SessionStop.COST
        if self.rejected >= self.session.session_max_rejects:
            return SessionStop.REJECTS
        return None


def _slot_cost(slot: _Slot, moment: float) -> float:
    """Return the estimated cost of one closed slot in cents."""
    return _slot_cost_from(slot.started, slot.max_cost, moment)


def _slot_cost_from(started: float, cost_per_hour: float, moment: float) -> float:
    """Return ``cost per hour × seconds / 3600`` in cents."""
    return max(0.0, moment - started) * cost_per_hour / 3600.0 * 100.0


def workers_needed(need_accepted: int, max_servers: int, items_per_server: int) -> int:
    """Return the session worker count by the documented formula.

    Args:
        need_accepted: Accepted units still missing across every goal.
        max_servers: Hard ceiling of simultaneous workers and servers.
        items_per_server: Accepted units one worker server serves.

    Returns:
        ``0`` for an empty need, otherwise at least one worker and at most
        ``min(max_servers, ceil(need / items_per_server))``.
    """
    if need_accepted <= 0:
        return 0
    if items_per_server < 1 or max_servers < 1:
        raise ValueError("items_per_server и max_servers должны быть >= 1")
    return max(1, min(max_servers, math.ceil(need_accepted / items_per_server)))


def server_profile(supplier: SupplierInfo) -> _ServerProfile:
    """Read the server profile of *supplier* from its recipe data.

    The profile is the ``profile`` mapping of the first ``server`` cube step
    of the supplier recipe, including flat ``gpu``/``image`` keys. A supplier
    without a server step yields an empty profile and is grouped alone.
    """
    for variant in supplier.variants.values():
        for step in variant.steps:
            if step.cube != "server":
                continue
            nested = step.config.get("profile")
            source: Mapping[str, Any] = nested if isinstance(nested, Mapping) else step.config
            gpu = _text(source.get("gpu"))
            image = _text(source.get("image"))
            max_cost = _number(source.get("max_cost"))
            return _ServerProfile(gpu=gpu, image=image, max_cost=max_cost)
    return _ServerProfile(gpu="", image="", max_cost=0.0)


def group_suppliers(suppliers: Iterable[SupplierInfo]) -> tuple[_SupplierGroup, ...]:
    """Group suppliers by the server profile declared in their data."""
    order: list[tuple[str, str]] = []
    profiles: dict[tuple[str, str], _ServerProfile] = {}
    members: dict[tuple[str, str], list[SupplierInfo]] = {}
    for supplier in suppliers:
        profile = server_profile(supplier)
        key = profile.key
        if key not in members:
            order.append(key)
            profiles[key] = profile
            members[key] = []
        members[key].append(supplier)
    return tuple(
        _SupplierGroup(profile=profiles[key], suppliers=tuple(members[key])) for key in order
    )


def group_need(connection: Connection, group: _SupplierGroup) -> int:
    """Return accepted units still missing in every goal of *group*."""
    total = 0
    for supplier in group.suppliers:
        for variant in supplier.variants.values():
            total += variant_need(connection, supplier, variant)
    return total


def variant_need(
    connection: Connection,
    supplier: SupplierInfo,
    variant: RecipeVariant,
) -> int:
    """Return the deficit of one supplier variant under the refill arithmetic."""
    owner = supplier_owner_id(supplier.id)
    available = available_raw_count(connection, supplier.id, variant.id)
    pending = pending_item_count(connection, owner, variant.id)
    return max(0, supplier.target - available - pending)


def enabled_suppliers(
    connection: Connection,
    suppliers: Sequence[SupplierInfo],
    config: GeneratorConfig,
) -> tuple[SupplierInfo, ...]:
    """Return suppliers whose session step is in ``auto`` mode."""
    enabled: list[SupplierInfo] = []
    for supplier in suppliers:
        owner = supplier_owner_id(supplier.id)
        settings = get_settings(connection, owner, SESSION_STEP, config, WorkType.GENERATE)
        if settings.mode is StepMode.AUTO:
            enabled.append(supplier)
    return tuple(enabled)


def run_supplier_session(
    connection: Connection,
    *,
    data_dir: Path,
    config: GeneratorConfig,
    session: SessionSettings,
    scheduled: bool = False,
    supplier: str | None = None,
    registry: CubeRegistry | None = None,
    tracker_factory: Callable[[], Any] | None = None,
    context_factory: Callable[[SupplierInfo, Any], CubeContext],
    now: datetime | None = None,
    wall_clock: Callable[[], datetime] = _utc_now,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> SessionReport:
    """Run one supplier session and return its aggregate report.

    Args:
        connection: Open connection used for supplier discovery and the mode
            of every supplier. Workers open their own connections, because a
            database connection belongs to one thread.
        data_dir: Root of the runtime data directory, usually ``app_data``.
        config: Runtime generator goals for the default of the session step.
        session: Worker formula and run limits.
        scheduled: Whether the run was started by a schedule. A scheduled run
            only serves suppliers whose session step is in ``auto``; a manual
            run always works.
        supplier: Optional safe supplier filter of a manual run.
        registry: Cube registry; the process registry when omitted.
        tracker_factory: Factory of a per-worker server tracker.
        context_factory: Builder of the per-supplier cube context; the flow
            passes the builder of the tick steps so the session stays a
            supplier-agnostic queue consumer.
        now: Moment that seeds enqueued rows; defaults to UTC now.
        wall_clock: Clock of every step claim; called before each pass so a
            lease never starts from the session start and expires mid-run.
        clock: Monotonic clock for the time and cost limits.
        sleep: Wait between two attempts at one busy item.

    Returns:
        Per-group counters and the reason every group stopped.
    """
    moment = now or wall_clock()
    cubes = registry if registry is not None else default_registry()
    suppliers = _selected_suppliers(data_dir, supplier, cubes=cubes)
    if scheduled:
        suppliers = enabled_suppliers(connection, suppliers, config)
    if supplier is not None and not suppliers:
        return SessionReport()
    groups = group_suppliers(suppliers)
    if not groups:
        return SessionReport()
    factory = tracker_factory if tracker_factory is not None else _default_tracker
    reports = tuple(
        _run_group(
            connection,
            data_dir=data_dir,
            group=group,
            session=session,
            registry=cubes,
            tracker_factory=factory,
            context_factory=context_factory,
            now=moment,
            wall_clock=wall_clock,
            clock=clock,
            sleep=sleep,
        )
        for group in groups
    )
    logger.bind(
        groups=len(groups),
        workers=sum(report.workers for report in reports),
        accepted=sum(report.accepted for report in reports),
        rejected=sum(report.rejected for report in reports),
        failed=sum(report.failed for report in reports),
    ).info("Сессия поставщиков завершена")
    return SessionReport(groups=reports)


def _default_tracker() -> PassServerTracker:
    """Return a fresh tracker that holds its server for the whole worker run."""
    return PassServerTracker(hold=True)


def _selected_suppliers(
    data_dir: Path,
    supplier: str | None,
    *,
    cubes: CubeRegistry,
) -> tuple[SupplierInfo, ...]:
    """List suppliers and apply the optional filter of a manual run."""
    if supplier is None:
        return list_suppliers(data_dir, cubes=cubes)
    try:
        return (get_supplier(data_dir, supplier, cubes=cubes),)
    except SupplierError as ex:
        raise SupplierError(f"поставщик {supplier}: {ex}") from ex


def _run_group(
    connection: Connection,
    *,
    data_dir: Path,
    group: _SupplierGroup,
    session: SessionSettings,
    registry: CubeRegistry,
    tracker_factory: Callable[[], Any],
    context_factory: Callable[[SupplierInfo, Any], CubeContext],
    now: datetime,
    wall_clock: Callable[[], datetime],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SessionGroupReport:
    """Run the workers of one server-profile group and return its report."""
    need = group_need(connection, group)
    workers = workers_needed(need, session.max_servers, session.items_per_server)
    if workers == 0:
        return SessionGroupReport(
            profile=group.profile.label,
            suppliers=tuple(item.id for item in group.suppliers),
            need_accepted=0,
            workers=0,
            stop_reason=SessionStop.EMPTY,
        )
    shared = _Shared(group, session, clock=clock, started=clock())
    threads = [
        threading.Thread(
            target=_worker_main,
            name=f"supplier-session-{index}",
            args=(
                index,
                data_dir,
                shared,
                registry,
                tracker_factory,
                context_factory,
                now,
                wall_clock,
                sleep,
            ),
            daemon=True,
        )
        for index in range(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stop_reason = shared.stop_reason or _final_reason(connection, shared, need)
    return SessionGroupReport(
        profile=group.profile.label,
        suppliers=tuple(item.id for item in group.suppliers),
        need_accepted=need,
        workers=workers,
        accepted=shared.accepted,
        rejected=shared.rejected,
        failed=shared.failed,
        stop_reason=stop_reason,
    )


def _final_reason(connection: Connection, shared: _Shared, need: int) -> SessionStop:
    """Return the stop reason of a group whose workers all finished.

    Workers never stop the group when they find no work of their own: another
    worker may still be running the item that covers the need. The reason is
    therefore decided after every thread has joined, from the remaining need.
    """
    if shared.accepted > 0 and group_need(connection, shared.group) <= 0:
        return SessionStop.TARGET
    if need > 0 and shared.accepted >= need:
        return SessionStop.TARGET
    return SessionStop.NO_WORK


@dataclass
class _WorkerState:
    """Server slot and accepted batch of one worker between two items."""

    slot: _Slot | None = None
    accepted_on_server: int = 0


def _worker_connection(data_dir: Path, worker: int, shared: _Shared) -> Connection | None:
    """Open the private database connection of one worker."""
    try:
        return connect(data_dir / DB_DIR / DB_FILENAME)
    except Exception as ex:  # noqa: BLE001 — one worker must not break the group
        logger.bind(
            worker=worker,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Воркер сессии не открыл базу данных: {}", ex)
        shared.add(failed=1)
        return None


def _rent_slot(shared: _Shared, worker: int, tracker_factory: Callable[[], Any]) -> _Slot:
    """Create the tracker of one worker server and register its slot."""
    tracker = tracker_factory()
    slot = _Slot(tracker, shared.clock())
    shared.start_slot(worker, slot)
    return slot


def _serve_item(
    connection: Connection,
    *,
    data_dir: Path,
    shared: _Shared,
    picked: _Picked,
    state: _WorkerState,
    worker: int,
    owner: str,
    registry: CubeRegistry,
    tracker_factory: Callable[[], Any],
    context_factory: Callable[[SupplierInfo, Any], CubeContext],
    now: datetime,
    wall_clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    attempts: dict[tuple[str, str], int],
) -> None:
    """Run the current item of one worker and account for its outcome."""
    if state.slot is None:
        state.slot = _rent_slot(shared, worker, tracker_factory)
        state.accepted_on_server = 0
    slot = state.slot
    slot.max_cost = max(slot.max_cost, server_profile(picked.supplier).max_cost)
    shared.start_slot(worker, slot)
    outcome, step_id = _process_item(
        connection,
        data_dir=data_dir,
        shared=shared,
        picked=picked,
        slot=slot,
        owner=owner,
        registry=registry,
        context_factory=context_factory,
        wall_clock=wall_clock,
        sleep=sleep,
    )
    if outcome == STATUS_DONE:
        shared.add(accepted=1)
        state.accepted_on_server += 1
    elif outcome == STATUS_REJECTED:
        shared.add(rejected=1)
        _replace_rejected(connection, shared, picked, now)
    elif outcome == STATUS_FAILED:
        shared.add(failed=1)
    elif outcome == "retry" and step_id is not None:
        key = (picked.item_key, step_id)
        attempts[key] = attempts.get(key, 0) + 1
    if state.accepted_on_server >= shared.session.items_per_server:
        _close_slot(shared, worker, slot)
        state.slot = None
        state.accepted_on_server = 0


def _worker_main(
    index: int,
    data_dir: Path,
    shared: _Shared,
    registry: CubeRegistry,
    tracker_factory: Callable[[], Any],
    context_factory: Callable[[SupplierInfo, Any], CubeContext],
    now: datetime,
    wall_clock: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> None:
    """Run one worker and always tear its server down."""
    connection = _worker_connection(data_dir, index, shared)
    if connection is None:
        return
    owner = f"session-{uuid.uuid4().hex}"
    attempts: dict[tuple[str, str], int] = {}
    state = _WorkerState()
    try:
        while not shared.stopped:
            reason = shared.limit_reason()
            if reason is not None:
                shared.stop(reason)
                break
            picked = _pick_item(connection, shared, now, excluded=attempts)
            if picked is None:
                # Another worker may still hold the item that covers the need.
                # Leaving the loop without stopping the group keeps it alive.
                break
            _serve_item(
                connection,
                data_dir=data_dir,
                shared=shared,
                picked=picked,
                state=state,
                worker=index,
                owner=owner,
                registry=registry,
                tracker_factory=tracker_factory,
                context_factory=context_factory,
                now=now,
                wall_clock=wall_clock,
                sleep=sleep,
                attempts=attempts,
            )
    except Exception as ex:  # noqa: BLE001 — teardown must still run
        logger.bind(
            worker=index,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Воркер сессии остановлен ошибкой: {}", ex)
        shared.add(failed=1)
        shared.stop(SessionStop.FAILED)
    finally:
        if state.slot is not None:
            _close_slot(shared, index, state.slot)
        connection.close()


def _close_slot(shared: _Shared, worker: int, slot: _Slot) -> None:
    """Destroy the server of one worker right away and freeze its cost."""
    shared.close_slot(worker, slot)
    try:
        slot.tracker.destroy_all()
    except Exception as ex:  # noqa: BLE001 — the journal keeps a retryable state
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось уничтожить сервер воркера сессии: {}", ex
        )


def _pick_item(
    connection: Connection,
    shared: _Shared,
    now: datetime,
    *,
    excluded: Mapping[tuple[str, str], int],
) -> _Picked | None:
    """Take one queued item of the group or enqueue a missing unit."""
    for supplier in shared.group.suppliers:
        for variant in supplier.variants.values():
            picked = _queued_item(connection, supplier, variant, excluded)
            if picked is not None:
                return picked
    return _mint_item(connection, shared, now)


def _queued_item(
    connection: Connection,
    supplier: SupplierInfo,
    variant: RecipeVariant,
    excluded: Mapping[tuple[str, str], int],
) -> _Picked | None:
    """Return the earliest queued row of one variant with attempts left."""
    owner = supplier_owner_id(supplier.id)
    rows = list_items(
        connection,
        owner,
        variant_id=variant.id,
        status=STATUS_QUEUED,
        limit=100,
    )
    index = {step.id: position for position, step in enumerate(variant.steps)}
    earliest: dict[str, tuple[Any, int]] = {}
    for row in rows:
        position = index.get(row.step_id)
        if position is None:
            continue
        current = earliest.get(row.item_key)
        if current is None or position < current[1]:
            earliest[row.item_key] = (row, position)
    candidates = [
        (row, position)
        for item_key, (row, position) in earliest.items()
        if excluded.get((item_key, row.step_id), 0) < _MAX_ITEM_ATTEMPTS
    ]
    if not candidates:
        return None
    row, position = min(candidates, key=lambda item: (item[1], item[0].item_key))
    return _Picked(
        supplier=supplier,
        variant=variant,
        item_key=row.item_key,
        step_index=position,
    )


def _mint_item(connection: Connection, shared: _Shared, now: datetime) -> _Picked | None:
    """Enqueue one missing unit under the next sequence key of its variant."""
    for supplier in shared.group.suppliers:
        for variant in supplier.variants.values():
            with shared.lock:
                if variant_need(connection, supplier, variant) <= 0:
                    continue
                key = _enqueue_next_key(connection, supplier, variant, now)
            if key is not None:
                return _Picked(
                    supplier=supplier,
                    variant=variant,
                    item_key=key,
                    step_index=0,
                )
    return None


def _enqueue_next_key(
    connection: Connection,
    supplier: SupplierInfo,
    variant: RecipeVariant,
    now: datetime,
) -> str | None:
    """Enqueue the next ``refill-<seq:06dd>`` item of one variant."""
    owner = supplier_owner_id(supplier.id)
    key = f"refill-{next_supplier_seq(connection, owner, variant.id) + 1:06d}"
    report = enqueue_items(
        connection,
        owner,
        [variant],
        [EnqueueItem(item_key=key, inputs={})],
        now,
        selected_variants=[variant.id],
    )
    return key if report.created else None


def _process_item(
    connection: Connection,
    *,
    data_dir: Path,
    shared: _Shared,
    picked: _Picked,
    slot: _Slot,
    owner: str,
    registry: CubeRegistry,
    context_factory: Callable[[SupplierInfo, Any], CubeContext],
    wall_clock: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> tuple[str, str | None]:
    """Walk the recipe steps of one item and return its status and step."""
    supplier = picked.supplier
    variant = picked.variant
    recipe_owner = supplier_owner_id(supplier.id)
    context = context_factory(supplier, slot.tracker)
    for position in range(picked.step_index, len(variant.steps)):
        step = variant.steps[position]
        try:
            cube = registry.resolve(step.cube)
        except CubeError as ex:
            raise SupplierError(f"шаг {step.id!r} поставщика {supplier.id}: {ex}") from ex
        report = run_step_pass(
            connection,
            recipe_owner,
            variant,
            step,
            cube,
            step.config,
            context,
            1,
            wall_clock(),
            owner=owner,
            item_key=picked.item_key,
        )
        if report.claimed == 0:
            return ("busy", step.id)
        row = _row(connection, recipe_owner, variant, picked.item_key, step)
        if row is None:
            return ("busy", step.id)
        if row.status == STATUS_REJECTED:
            _store_artifact(connection, data_dir, picked, step)
            return (STATUS_REJECTED, step.id)
        if row.status == STATUS_FAILED:
            return (STATUS_FAILED, step.id)
        if row.status == STATUS_QUEUED:
            sleep(0.001)
            return ("retry", step.id)
        if row.status == STATUS_DONE and position + 1 < len(variant.steps):
            continue
        if row.status == STATUS_DONE:
            return (STATUS_DONE, step.id)
    return (STATUS_FAILED, None)


def _row(
    connection: Connection,
    owner: str,
    variant: RecipeVariant,
    item_key: str,
    step: RecipeStep,
) -> Any:
    """Return the queue row of one step after a pass, if it still exists."""
    return queue.get_item(
        connection,
        profile_id=owner,
        variant_id=variant.id,
        item_key=item_key,
        step_id=step.id,
    )


def _store_artifact(
    connection: Connection,
    data_dir: Path,
    picked: _Picked,
    rejected_step: RecipeStep,
) -> None:
    """Move the artifact of a rejected item to the reject store."""
    source = _artifact(connection, picked, rejected_step)
    if source is None:
        return
    store_reject(
        data_dir,
        supplier_id=picked.supplier.id,
        variant_id=picked.variant.id,
        item_key=picked.item_key,
        source=source,
    )


def _artifact(
    connection: Connection,
    picked: _Picked,
    rejected_step: RecipeStep,
) -> Path | None:
    """Find the media file produced by the step before the rejected one.

    Walking the recipe backwards avoids the server step: its outputs carry an
    absolute SSH key path, which is a file but never the rejected artifact.
    """
    steps = picked.variant.steps
    position = next(
        (index for index, step in enumerate(steps) if step.id == rejected_step.id),
        len(steps),
    )
    for step in reversed(steps[:position]):
        row = _row(
            connection, supplier_owner_id(picked.supplier.id), picked.variant, picked.item_key, step
        )
        if row is None or row.status != STATUS_DONE:
            continue
        found = _artifact_path(row.outputs)
        if found is not None:
            return found
    return None


def _artifact_path(outputs: Mapping[str, Any]) -> Path | None:
    """Return the media path of one done step, looking only at media fields."""
    for key in _ARTIFACT_KEYS:
        if key in outputs:
            found = _path_in(outputs[key])
            if found is not None:
                return found
    return None


def _path_in(value: object) -> Path | None:
    """Return the first existing absolute file path of some outputs."""
    if isinstance(value, Mapping):
        for key in _ARTIFACT_KEYS:
            if key in value:
                found = _path_in(value[key])
                if found is not None:
                    return found
        for item in value.values():
            found = _path_in(item)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            found = _path_in(item)
            if found is not None:
                return found
        return None
    if isinstance(value, str):
        candidate = Path(value)
        if candidate.is_absolute() and candidate.is_file():
            return candidate
    return None


def _replace_rejected(
    connection: Connection,
    shared: _Shared,
    picked: _Picked,
    now: datetime,
) -> None:
    """Enqueue a replacement of a rejected item while the goal is still open."""
    if shared.limit_reason() is not None:
        return
    with shared.lock:
        if variant_need(connection, picked.supplier, picked.variant) <= 0:
            return
        _enqueue_next_key(connection, picked.supplier, picked.variant, now)


def _text(value: object) -> str:
    """Return stripped text or an empty string."""
    return value.strip() if isinstance(value, str) else ""


def _number(value: object) -> float:
    """Return a finite non-negative number or zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


__all__ = [
    "enabled_suppliers",
    "group_need",
    "group_suppliers",
    "run_supplier_session",
    "server_profile",
    "variant_need",
    "workers_needed",
]
