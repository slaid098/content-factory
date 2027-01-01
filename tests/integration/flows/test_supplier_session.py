"""Manual supplier run session: workers, servers, limits and rejects.

The session under test is supplier-agnostic. The H3 fixture proves the real
recipe end to end: one worker rents one server, walks every step, destroys the
server as soon as its batch is accepted and replaces a rejected artifact
immediately. Synthetic photo suppliers with their own server profile prove the
same core without any H3, ComfyUI or GPU identifier: grouping, worker formula,
limits, retries and the manual API/flow entry points.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.supplier_helpers import add_supplier, make_variant

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.db.item_queries import list_items
from content_factory.db.item_store import STATUS_DONE
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.db.server_journal import ServerJournal
from content_factory.flows.supplier_session import flow as flow_module
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.steps.settings import SESSION_STEP, StepMode, default_settings
from content_factory.schemas.suppliers.registry import supplier_owner_id
from content_factory.schemas.suppliers.session import SessionSettings, SessionStop
from content_factory.services.cubes import CubeRegistry, StashCube
from content_factory.services.cubes._local import VideoFacts
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.steps import build_supplier_cube_context
from content_factory.services.steps.manual_run import run_step
from content_factory.services.steps.pause import reset_mode
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.services.suppliers.session import (
    SessionGroupReport,
    SessionReport,
    group_suppliers,
    run_supplier_session,
    server_profile,
    workers_needed,
)
from content_factory.services.suppliers.steps import (
    reset_supplier_step,
    update_supplier_step_mode,
)

_ROOT = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=4, refill_at=1)


def _load_module(name: str, filename: str) -> Any:
    """Load a sibling test module for its fakes and flow helpers."""
    path = Path(__file__).parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_H3 = _load_module("_supplier_session_h3", "test_h3_video_supplier_recipe.py")


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Keep the session hermetic: no external keys and a temporary data dir."""
    for key in list(os.environ):
        if key.startswith(("OPENAI_", "VAST_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _context_factory(data_dir: Path) -> Any:
    """Bind the test data directory to the supplier cube context builder."""
    return lambda supplier, servers: build_supplier_cube_context(
        data_dir, supplier, servers=servers
    )


def _raw_items(data_dir: Path, supplier_id: str) -> list[Any]:
    connection = _connection(data_dir)
    try:
        return raw_pool_db.list_raw_items(connection, supplier_id=supplier_id)
    finally:
        connection.close()


def _items(data_dir: Path, owner: str, status: str | None = None) -> list[Any]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, owner, status=status)
    finally:
        connection.close()


class _Clock:
    """Mutable monotonic clock advanced by a cube under test."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class _Tracker:
    """Minimal per-worker server tracker standing in for a rental."""

    def __init__(self) -> None:
        self.destroyed = False

    def destroy_all(self) -> None:
        self.destroyed = True


class _TrackerFactory:
    """Build trackers and keep them for teardown assertions."""

    def __init__(self) -> None:
        self.created: list[_Tracker] = []

    def __call__(self) -> _Tracker:
        tracker = _Tracker()
        self.created.append(tracker)
        return tracker


class _FakeServerCube:
    """Local stand-in for the server step: no rental, only a link output."""

    @property
    def passport(self) -> CubePassport:
        return CubePassport(
            name="server",
            work_type=WorkType.LOCAL,
            description="Тестовый локальный сервер поставщика.",
        )

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        del context
        profile = config.get("profile")
        gpu = profile.get("gpu", "") if isinstance(profile, Mapping) else ""
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(
                    key=item.key,
                    status=CubeOutcomeStatus.OK,
                    outputs={"server": {"contract_id": "fake", "gpu": gpu}},
                )
                for item in items
            )
        )


class _MediaCube:
    """Synthetic photo producer: writes a file, rejects or retries on demand."""

    def __init__(
        self,
        *,
        mode: str = "ok",
        clock: _Clock | None = None,
        advance: float = 0.0,
    ) -> None:
        self.mode = mode
        self.clock = clock
        self.advance = advance
        self.calls = 0

    @property
    def passport(self) -> CubePassport:
        return CubePassport(
            name="test_media",
            work_type=WorkType.LOCAL,
            description="Тестовый локальный производитель фото.",
        )

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        del config
        outcomes: list[CubeOutcome] = []
        for item in items:
            self.calls += 1
            if self.mode == "reject":
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.REJECTED,
                        reason="тестовый брак",
                    )
                )
                continue
            if self.mode == "retry" and self.calls == 1:
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.RETRY,
                        reason="временный сбой теста",
                    )
                )
                continue
            path = context.work_dir / f"{item.key}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"png")
            if self.clock is not None:
                self.clock.value += self.advance
            outcomes.append(
                CubeOutcome(
                    key=item.key,
                    status=CubeOutcomeStatus.OK,
                    outputs={"media": str(path.resolve()), "path": str(path.resolve())},
                )
            )
        return CubeResult(outcomes=tuple(outcomes))


def _photo_steps(
    supplier_id: str, *, gpu: str = "PHOTO-X", image: str = "photo-image"
) -> list[dict[str, Any]]:
    """Build a synthetic photo recipe with its own server profile."""
    return [
        {
            "id": "server",
            "cube": "server",
            "config": {
                "profile": {
                    "gpu": gpu,
                    "image": image,
                    "max_cost": 1.5,
                }
            },
        },
        {"id": "media", "cube": "test_media", "inputs": {}, "config": {}},
        {
            "id": "stash",
            "cube": "stash",
            "inputs": {"media": {"$step": "media", "output": "media"}},
            "config": {"supplier_id": supplier_id, "type": "photo"},
        },
    ]


def _photo_supplier(
    data_dir: Path,
    supplier_id: str,
    *,
    target: int = 1,
    gpu: str = "PHOTO-X",
    image: str = "photo-image",
) -> str:
    """Create one synthetic photo supplier and return its id."""
    add_supplier(
        data_dir,
        supplier_id,
        target=target,
        refill_at=0,
        variants={
            "main": make_variant(
                supplier_id,
                content_type="photo",
                steps=_photo_steps(supplier_id, gpu=gpu, image=image),
            )
        },
    )
    return supplier_id


def _photo_registry(media: _MediaCube) -> CubeRegistry:
    """Registry of the synthetic recipe: fake server, media test cube, stash."""
    return CubeRegistry(
        {
            "server": _FakeServerCube,
            "test_media": lambda: media,
            "stash": StashCube,
        }
    )


def _run_synthetic(
    data_dir: Path,
    *,
    media: _MediaCube,
    session: SessionSettings,
    clock: _Clock | None = None,
    supplier: str | None = None,
    wall_clock: Any = None,
) -> tuple[SessionReport, _TrackerFactory]:
    """Run one synthetic session and return its report and tracker records."""
    registry = _photo_registry(media)
    trackers = _TrackerFactory()
    connection = _connection(data_dir)
    try:
        report = run_supplier_session(
            connection,
            data_dir=data_dir,
            config=GeneratorConfig(target=1, refill_at=0),
            session=session,
            supplier=supplier,
            registry=registry,
            tracker_factory=trackers,
            context_factory=_context_factory(data_dir),
            now=_NOW,
            wall_clock=wall_clock or (lambda: _NOW),
            clock=clock or _Clock(),
            sleep=lambda _seconds: None,
        )
    finally:
        connection.close()
    return report, trackers


def _session(**overrides: Any) -> SessionSettings:
    """Build bounded session settings for one test."""
    values: dict[str, Any] = {
        "max_servers": 1,
        "items_per_server": 1,
        "session_max_minutes": 60,
        "session_max_rejects": 10,
        "session_max_cost_cents": 0,
    }
    values.update(overrides)
    return SessionSettings(**values)


# --------------------------------------------------------------------------- #
# Worker formula and grouping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("need", "max_servers", "items_per_server", "expected"),
    [
        (0, 4, 2, 0),
        (1, 4, 2, 1),
        (4, 1, 2, 1),
        (4, 4, 2, 2),
        (5, 3, 2, 3),
        (10, 2, 5, 2),
        (3, 10, 1, 3),
    ],
)
def test_workers_formula(need: int, max_servers: int, items_per_server: int, expected: int) -> None:
    assert workers_needed(need, max_servers, items_per_server) == expected


@pytest.mark.parametrize(("max_servers", "items_per_server"), [(0, 1), (1, 0)])
def test_workers_formula_rejects_invalid_bounds(max_servers: int, items_per_server: int) -> None:
    with pytest.raises(ValueError, match=">= 1"):
        workers_needed(1, max_servers, items_per_server)


def test_workers_formula_does_not_touch_invalid_bounds_with_empty_need() -> None:
    assert workers_needed(0, 0, 0) == 0


def test_grouping_uses_the_server_profile_of_supplier_data(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_a")
    _photo_supplier(tmp_path, "photo_b")
    _photo_supplier(tmp_path, "photo_c", gpu="PHOTO-Y", image="photo-other")
    registry = _photo_registry(_MediaCube())

    suppliers = list_suppliers(tmp_path, cubes=registry)
    groups = group_suppliers(suppliers)

    assert [group.profile.key for group in groups] == [
        ("PHOTO-X", "photo-image"),
        ("PHOTO-Y", "photo-other"),
    ]
    assert [supplier.id for supplier in groups[0].suppliers] == ["photo_a", "photo_b"]
    assert [supplier.id for supplier in groups[1].suppliers] == ["photo_c"]
    assert server_profile(groups[0].suppliers[0]).max_cost == 1.5
    assert server_profile(get_supplier(tmp_path, "photo_c", cubes=registry)).label == (
        "PHOTO-Y/photo-other"
    )


def test_groups_are_served_independently(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_a")
    _photo_supplier(tmp_path, "photo_b", gpu="PHOTO-Y", image="photo-other")
    media = _MediaCube()

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(max_servers=1, items_per_server=1),
    )

    assert len(report.groups) == 2
    assert [group.profile for group in report.groups] == [
        "PHOTO-X/photo-image",
        "PHOTO-Y/photo-other",
    ]
    assert report.workers == 2
    assert report.accepted == 2
    assert report.failed == 0
    assert {group.stop_reason for group in report.groups} == {SessionStop.TARGET}
    assert [len(_raw_items(tmp_path, name)) for name in ("photo_a", "photo_b")] == [1, 1]
    assert len(trackers.created) == 2
    assert all(tracker.destroyed for tracker in trackers.created)


def test_two_workers_of_one_group_accept_every_unit(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_a")
    _photo_supplier(tmp_path, "photo_b")
    media = _MediaCube()

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(max_servers=2, items_per_server=1),
    )

    assert report.workers == 2
    assert report.accepted == 2
    assert report.failed == 0
    assert report.need_accepted == 2
    assert len(report.groups) == 1
    assert [len(_raw_items(tmp_path, name)) for name in ("photo_a", "photo_b")] == [1, 1]
    assert len(trackers.created) >= 2
    assert all(tracker.destroyed for tracker in trackers.created)


# --------------------------------------------------------------------------- #
# Limits, replacement and retries on the synthetic recipe
# --------------------------------------------------------------------------- #


def test_time_limit_stops_before_the_next_item(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_time", target=2)
    clock = _Clock()
    media = _MediaCube(clock=clock, advance=3600.0)

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(session_max_minutes=1),
        clock=clock,
    )

    assert report.accepted == 1
    assert report.groups[0].stop_reason is SessionStop.TIME
    assert report.code == "limit"
    assert len(_raw_items(tmp_path, "photo_time")) == 1
    assert len(trackers.created) == 1
    assert trackers.created[0].destroyed


def test_cost_limit_uses_the_server_profile_hour_cost(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_cost", target=2)
    clock = _Clock()
    media = _MediaCube(clock=clock, advance=60.0)

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(session_max_cost_cents=1),
        clock=clock,
    )

    assert report.accepted == 1
    assert report.groups[0].stop_reason is SessionStop.COST
    assert report.code == "limit"
    assert len(_raw_items(tmp_path, "photo_cost")) == 1
    assert trackers.created[0].destroyed


def test_rejects_limit_counts_rejected_units_and_stops(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_reject", target=2)
    media = _MediaCube(mode="reject")

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(session_max_rejects=1),
    )

    assert report.accepted == 0
    assert report.rejected == 1
    assert report.groups[0].stop_reason is SessionStop.REJECTS
    assert report.code == "limit"
    assert _raw_items(tmp_path, "photo_reject") == []
    assert trackers.created[0].destroyed


def test_transient_retry_resumes_at_the_failed_step(tmp_path: Path) -> None:
    _photo_supplier(tmp_path, "photo_retry", target=1)
    media = _MediaCube(mode="retry")

    report, trackers = _run_synthetic(
        tmp_path,
        media=media,
        session=_session(items_per_server=1),
    )

    assert report.accepted == 1
    assert report.failed == 0
    assert report.rejected == 0
    assert media.calls == 2
    assert len(_raw_items(tmp_path, "photo_retry")) == 1
    assert trackers.created[0].destroyed


def test_rewound_item_restarts_from_its_earliest_queued_step(tmp_path: Path) -> None:
    supplier_id = "photo_rewind"
    steps = _photo_steps(supplier_id)
    steps[1]["inputs"] = {"server": {"$step": "server", "output": "server"}}
    add_supplier(
        tmp_path,
        supplier_id,
        target=2,
        refill_at=0,
        variants={
            "main": make_variant(
                supplier_id,
                content_type="photo",
                steps=steps,
            )
        },
    )
    owner = supplier_owner_id(supplier_id)
    connection = _connection(tmp_path)
    try:
        for step_id in ("server", "media"):
            assert queue.enqueue(
                connection,
                profile_id=owner,
                variant_id="main",
                item_key="refill-000001",
                step_id=step_id,
                inputs={},
                now=_NOW,
            )
        connection.commit()
    finally:
        connection.close()

    report, _trackers = _run_synthetic(
        tmp_path,
        media=_MediaCube(),
        session=_session(),
        supplier=supplier_id,
    )

    assert report.code == "done"
    assert report.accepted == 2
    rows = [
        row
        for row in _items(tmp_path, owner, status=STATUS_DONE)
        if row.item_key == "refill-000001"
    ]
    assert {row.step_id for row in rows} == {"server", "media", "stash"}
    assert len(_raw_items(tmp_path, supplier_id)) == 2


def test_session_claims_every_step_with_a_fresh_moment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _photo_supplier(tmp_path, "photo_moment")
    moments = iter((_NOW, _NOW + timedelta(minutes=31), _NOW + timedelta(minutes=62)))
    seen: list[datetime] = []
    session_module = importlib.import_module("content_factory.services.suppliers.session")
    original = session_module.run_step_pass

    def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(args[8])
        return original(*args, **kwargs)

    monkeypatch.setattr(session_module, "run_step_pass", recording)

    report, _trackers = _run_synthetic(
        tmp_path,
        media=_MediaCube(),
        session=_session(),
        wall_clock=lambda: next(moments),
    )

    assert report.code == "done"
    assert seen == [
        _NOW,
        _NOW + timedelta(minutes=31),
        _NOW + timedelta(minutes=62),
    ]


# --------------------------------------------------------------------------- #
# Real H3 recipe: servers, rejects and replacement
# --------------------------------------------------------------------------- #


class _RejectShyProbe:
    """ffprobe port rejecting only the first shy video of the fixture."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, path: Path, *, timeout: float | None = None) -> VideoFacts:
        del timeout
        assert path.is_file(), path
        self.calls += 1
        duration = 2.0 if "shy_refill-000001" in path.name else 5.0
        return VideoFacts(
            duration=duration,
            width=1080,
            height=1920,
            has_video=True,
            has_audio=False,
            fps=24.0,
        )


class _FirstBadClef:
    """Clef port rejecting the first item on its first frame only."""

    def __init__(self) -> None:
        self.calls = 0

    def scores(
        self,
        png: bytes,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, float]:
        del png
        self.calls += 1
        answer = dict.fromkeys(questions, 0.0)
        if self.calls == 1:
            answer["quality"] = 0.9
        return answer


def _h3_session(
    data_dir: Path,
    *,
    provider: Any,
    comfy: Any,
    shell: Any,
    session: SessionSettings,
    probe: Any = None,
    clef: Any = None,
) -> SessionReport:
    """Run the real H3 fixture through the session core with injected ports."""
    _H3._setup_supplier(data_dir)
    journal = ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _H3._registry(
        data_dir,
        provider,
        journal,
        comfy,
        shell,
        probe=probe,
        clef=clef,
    )

    def tracker_factory() -> PassServerTracker:
        return PassServerTracker(
            provider=provider,
            journal=ServerJournal(data_dir / DB_DIR / DB_FILENAME),
            sleep=lambda _seconds: None,
            hold=True,
        )

    connection = _connection(data_dir)
    try:
        return run_supplier_session(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            session=session,
            registry=registry,
            tracker_factory=tracker_factory,
            context_factory=_context_factory(data_dir),
            now=_NOW,
            sleep=lambda _seconds: None,
        )
    finally:
        connection.close()


def _h3_ports(data_dir: Path) -> tuple[Any, Any, Any, Any]:
    provider = _H3._H3Provider()
    remote = _H3._Remote(data_dir)
    comfy = _H3._H3Comfy(remote, provider)
    shell = _H3._H3Shell(remote, provider)
    return provider, comfy, shell, remote


def test_h3_session_rotates_servers_and_destroys_each_in_time(tmp_path: Path) -> None:
    provider, comfy, shell, _remote = _h3_ports(tmp_path)

    report = _h3_session(
        tmp_path,
        provider=provider,
        comfy=comfy,
        shell=shell,
        session=_session(max_servers=1, items_per_server=2),
    )

    assert report.accepted == 4
    assert report.rejected == 0
    assert report.failed == 0
    assert report.need_accepted == 4
    assert report.workers == 1
    assert report.groups[0].profile == "RTX 5090/img"
    assert report.groups[0].stop_reason is SessionStop.TARGET
    assert report.code == "done"
    assert len(provider.created) == 2
    assert provider.destroyed == ["c1", "c2"]
    assert provider.instances == {}
    assert len(_raw_items(tmp_path, "h3_video")) == 4
    assert sorted(item.variant_id for item in _raw_items(tmp_path, "h3_video")) == [
        "attractive",
        "coquette",
        "home",
        "shy",
    ]


def test_h3_check_reject_is_stored_and_replaced_immediately(tmp_path: Path) -> None:
    provider, comfy, shell, _remote = _h3_ports(tmp_path)
    probe = _RejectShyProbe()

    report = _h3_session(
        tmp_path,
        provider=provider,
        comfy=comfy,
        shell=shell,
        session=_session(max_servers=1, items_per_server=2),
        probe=probe,
    )

    assert probe.calls >= 4
    assert report.accepted == 4
    assert report.rejected == 1
    assert report.failed == 0
    assert report.groups[0].stop_reason is SessionStop.TARGET
    assert report.code == "limit"
    assert len(provider.created) == 2
    assert provider.destroyed == ["c1", "c2"]
    assert provider.instances == {}
    reject = tmp_path / "rejects" / "h3_video" / "shy" / "refill-000001.mp4"
    assert reject.is_file()
    raw = _raw_items(tmp_path, "h3_video")
    assert len(raw) == 4
    assert {item.variant_id for item in raw} == {
        "shy",
        "attractive",
        "coquette",
        "home",
    }
    done = _items(tmp_path, supplier_owner_id("h3_video"), "done")
    assert any(item.item_key == "refill-000002" for item in done)


def test_h3_clef_reject_is_stored_and_replaced_immediately(tmp_path: Path) -> None:
    provider, comfy, shell, _remote = _h3_ports(tmp_path)
    clef = _FirstBadClef()

    report = _h3_session(
        tmp_path,
        provider=provider,
        comfy=comfy,
        shell=shell,
        session=_session(max_servers=1, items_per_server=2),
        clef=clef,
    )

    assert clef.calls >= 1
    assert report.accepted == 4
    assert report.rejected == 1
    assert report.failed == 0
    assert report.groups[0].stop_reason is SessionStop.TARGET
    assert report.code == "limit"
    assert provider.instances == {}
    assert len(provider.created) == len(provider.destroyed)
    reject = tmp_path / "rejects" / "h3_video" / "shy" / "refill-000001.mp4"
    assert reject.is_file()
    raw = _raw_items(tmp_path, "h3_video")
    assert len(raw) == 4
    assert "shy" in {item.variant_id for item in raw}


# --------------------------------------------------------------------------- #
# Manual and scheduled entry points
# --------------------------------------------------------------------------- #


def _satisfied_supplier(data_dir: Path) -> str:
    """Create a valid supplier whose only variant already has raw stock."""
    supplier_id = "session_flow"
    add_supplier(data_dir, supplier_id, target=1, refill_at=0)
    connection = _connection(data_dir)
    try:
        raw_pool_db.insert_raw_item(
            connection,
            raw_id=f"{supplier_id}-raw",
            supplier_id=supplier_id,
            variant_id="main",
            content_type="video",
            path=f"raw/{supplier_id}/main/raw.bin",
            meta={},
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    return supplier_id


def test_flow_is_skipped_when_the_generator_lock_is_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _satisfied_supplier(tmp_path)
    lock = try_acquire(lock_path(tmp_path / DB_DIR, GENERATOR_LOCK))
    assert lock is not None

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("busy session must not run the core")

    monkeypatch.setattr(flow_module, "run_supplier_session", forbidden)
    try:
        code = flow_module.supplier_session.fn(scheduled_tick=False, supplier="session_flow")
    finally:
        lock.release()

    assert code == "generator_busy"


def test_scheduled_flow_skips_manual_suppliers_and_runs_auto(
    tmp_path: Path,
) -> None:
    supplier_id = _satisfied_supplier(tmp_path)
    config = GeneratorConfig(target=0, refill_at=0)

    assert flow_module.supplier_session.fn(scheduled_tick=True) == "skipped"

    update_supplier_step_mode(
        tmp_path,
        supplier_id,
        SESSION_STEP,
        StepMode.AUTO,
        config=config,
    )
    assert flow_module.supplier_session.fn(scheduled_tick=True) == "empty"

    reset_supplier_step(tmp_path, supplier_id, SESSION_STEP, config=config)
    assert flow_module.supplier_session.fn(scheduled_tick=True) == "skipped"


def test_manual_flow_starts_the_session_even_in_manual_mode(
    tmp_path: Path,
) -> None:
    _satisfied_supplier(tmp_path)

    assert flow_module.supplier_session.fn(scheduled_tick=False) == "empty"


def test_session_step_starts_the_session_deployment(tmp_path: Path) -> None:
    supplier_id = _satisfied_supplier(tmp_path)
    calls: list[tuple[str, dict[str, Any]]] = []

    def starter(deployment: str, **kwargs: Any) -> dict[str, str]:
        calls.append((deployment, kwargs))
        return {"id": "run-1"}

    response = run_step(
        tmp_path,
        "",
        SESSION_STEP,
        supplier=supplier_id,
        starter=starter,
    )

    assert response.profile_id == supplier_owner_id(supplier_id)
    assert response.step == SESSION_STEP
    assert response.flow_run_id == "run-1"
    assert calls == [
        (
            "supplier_session/supplier_session",
            {
                "parameters": {"scheduled_tick": False, "supplier": supplier_id},
                "timeout": 0,
            },
        )
    ]


def test_session_step_mode_and_reset_use_its_own_default(
    tmp_path: Path,
) -> None:
    supplier_id = _satisfied_supplier(tmp_path)
    config = GeneratorConfig(target=0, refill_at=0)

    updated = update_supplier_step_mode(
        tmp_path,
        supplier_id,
        SESSION_STEP,
        StepMode.AUTO,
        config=config,
    )
    assert updated.step == SESSION_STEP
    assert updated.mode is StepMode.AUTO

    restored = reset_supplier_step(tmp_path, supplier_id, SESSION_STEP, config=config)
    assert restored.mode is StepMode.MANUAL


def test_session_step_defaults_to_manual_and_reset_restores_it() -> None:
    owner = supplier_owner_id("feed")
    defaults = default_settings(
        owner, SESSION_STEP, GeneratorConfig(target=0, refill_at=0), WorkType.GENERATE
    )

    assert defaults.mode is StepMode.MANUAL
    assert (defaults.target, defaults.refill_at, defaults.limit) == (0, 0, 1)
    assert reset_mode(SESSION_STEP) is StepMode.MANUAL
    assert reset_mode("gen_step") is StepMode.AUTO


# --------------------------------------------------------------------------- #
# Universal core
# --------------------------------------------------------------------------- #


def test_session_core_has_no_supplier_specific_identifiers() -> None:
    sources = (
        _ROOT / "src" / "content_factory" / "services" / "suppliers" / "session.py",
        _ROOT / "src" / "content_factory" / "flows" / "supplier_session" / "flow.py",
        _ROOT / "src" / "content_factory" / "schemas" / "suppliers" / "session.py",
    )
    forbidden = ("h3", "rtx 5090", "comfyui", "minimax", "video-uniq-engine")
    for path in sources:
        text = path.read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"{path.name} mentions {token!r}"


def test_session_report_codes_cover_empty_limit_and_done() -> None:
    done = SessionReport(
        groups=(
            SessionGroupReport(
                profile="gpu/image",
                suppliers=("a",),
                need_accepted=1,
                workers=1,
                accepted=1,
                stop_reason=SessionStop.TARGET,
            ),
        )
    )
    empty = SessionReport(
        groups=(
            SessionGroupReport(
                profile="gpu/image",
                suppliers=("a",),
                need_accepted=0,
                workers=0,
                stop_reason=SessionStop.EMPTY,
            ),
        )
    )
    limited = SessionReport(
        groups=(
            SessionGroupReport(
                profile="gpu/image",
                suppliers=("a",),
                need_accepted=1,
                workers=1,
                rejected=1,
                stop_reason=SessionStop.REJECTS,
            ),
        )
    )

    assert done.code == "done"
    assert empty.code == "empty"
    assert limited.code == "limit"
    assert SessionReport().code == "skipped"


__all__: list[str] = []
