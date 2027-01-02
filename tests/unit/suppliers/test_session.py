"""Supplier session service: grouping, limits, retries and rejects.

The session under test is supplier-agnostic. Synthetic photo suppliers with
their own server profile prove grouping, worker formula, limits, retries and
the manual step controls without any H3, ComfyUI or GPU identifier.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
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
from content_factory.schemas.steps.settings import SESSION_STEP, StepMode
from content_factory.schemas.suppliers.registry import supplier_owner_id
from content_factory.schemas.suppliers.session import SessionSettings, SessionStop
from content_factory.services.cubes import CubeRegistry, ItemStatePort, StashCube
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.services.suppliers.session import (
    SessionGroupReport,
    SessionReport,
    _artifact_path,
    _number,
    _path_in,
    _text,
    enabled_suppliers,
    group_suppliers,
    run_supplier_session,
    server_profile,
    workers_needed,
)
from content_factory.services.suppliers.steps import update_supplier_step_mode

_ROOT = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=4, refill_at=1)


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
    """Build a supplier cube context with a temporary work directory."""

    def build(supplier: Any, servers: Any) -> CubeContext:
        work_dir = data_dir / "work" / "suppliers" / supplier.id
        work_dir.mkdir(parents=True, exist_ok=True)
        return CubeContext(
            data_dir=data_dir,
            work_dir=work_dir,
            state=ItemStatePort(),
            servers=servers,
        )

    return build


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


# --------------------------------------------------------------------------- #
# Universal core
# --------------------------------------------------------------------------- #


def test_session_core_has_no_supplier_specific_identifiers() -> None:
    sources = (
        _ROOT / "src" / "content_factory" / "services" / "suppliers" / "session.py",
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


def test_server_profile_reads_nested_flat_and_missing_server_data(tmp_path: Path) -> None:
    nested = make_variant(
        "nested",
        steps=[
            {
                "id": "server",
                "cube": "server",
                "inputs": {},
                "config": {"profile": {"gpu": " 5090 ", "image": "img", "max_cost": 1.5}},
            },
            {
                "id": "stash",
                "cube": "stash",
                "inputs": {},
                "config": {"supplier_id": "nested", "type": "video"},
            },
        ],
    )
    add_supplier(tmp_path, "nested", variants={"main": nested})
    profile = server_profile(get_supplier(tmp_path, "nested"))
    assert (profile.gpu, profile.image, profile.max_cost) == ("5090", "img", 1.5)

    flat = make_variant(
        "flat",
        steps=[
            {
                "id": "server",
                "cube": "server",
                "inputs": {},
                "config": {"gpu": "A100", "image": "flat", "max_cost": True},
            },
            {
                "id": "stash",
                "cube": "stash",
                "inputs": {},
                "config": {"supplier_id": "flat", "type": "video"},
            },
        ],
    )
    add_supplier(tmp_path, "flat", variants={"main": flat})
    profile = server_profile(get_supplier(tmp_path, "flat"))
    assert (profile.gpu, profile.image, profile.max_cost) == ("A100", "flat", 0.0)

    add_supplier(tmp_path, "plain")
    assert server_profile(get_supplier(tmp_path, "plain")).gpu == ""


def test_artifact_path_finds_only_existing_absolute_files(tmp_path: Path) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")

    assert _artifact_path({"media": str(media)}) == media
    assert _artifact_path({"files": [str(media)]}) == media
    assert _artifact_path({"media": {"files": [str(media)]}}) == media
    assert _artifact_path({"media": "relative.mp4"}) is None
    assert _artifact_path({"media": str(tmp_path / "missing.mp4")}) is None
    assert _artifact_path({}) is None


def test_session_value_helpers_are_defensive() -> None:
    assert _text(" value ") == "value"
    assert _text(None) == ""
    assert _number(2) == 2.0
    assert _number(-1.5) == 0.0
    assert _number(True) == 0.0
    assert _number("3") == 0.0


def test_session_clock_and_final_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    session_module = importlib.import_module("content_factory.services.suppliers.session")
    assert session_module._utc_now().tzinfo is UTC

    group = object()
    shared = SimpleNamespace(accepted=1, group=group)

    monkeypatch.setattr(session_module, "group_need", lambda *_args, **_kwargs: 0)
    assert session_module._final_reason(object(), shared, 5) is SessionStop.TARGET

    monkeypatch.setattr(session_module, "group_need", lambda *_args, **_kwargs: 2)
    assert session_module._final_reason(object(), shared, 1) is SessionStop.TARGET
    assert session_module._final_reason(object(), shared, 2) is SessionStop.NO_WORK


def test_worker_connection_failure_counts_as_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_module = importlib.import_module("content_factory.services.suppliers.session")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("no database")

    class _SharedStub:
        failed = 0

        def add(self, *, failed: int = 0, **_values: Any) -> None:
            self.failed += failed

    shared = _SharedStub()
    monkeypatch.setattr(session_module, "connect", broken)

    assert session_module._worker_connection(tmp_path, 1, shared) is None
    assert shared.failed == 1


def test_enabled_suppliers_keeps_only_auto_session_steps(tmp_path: Path) -> None:
    add_supplier(tmp_path, "auto", target=1, refill_at=0)
    add_supplier(tmp_path, "manual", target=1, refill_at=0)
    config = GeneratorConfig(target=1, refill_at=0)
    update_supplier_step_mode(tmp_path, "auto", SESSION_STEP, StepMode.AUTO, config=config)
    enabled = get_supplier(tmp_path, "auto")
    disabled = get_supplier(tmp_path, "manual")
    connection = _connection(tmp_path)
    try:
        assert enabled_suppliers(connection, (enabled, disabled), config) == (enabled,)
    finally:
        connection.close()


def test_path_in_walks_mappings_and_lists(tmp_path: Path) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")

    assert _path_in({"other": str(media)}) == media
    assert _path_in([str(media)]) == media
    assert _path_in("relative.mp4") is None
    assert _path_in(str(tmp_path / "missing.mp4")) is None


def test_replace_rejected_leaves_a_fulfilled_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    session_module = importlib.import_module("content_factory.services.suppliers.session")
    shared = SimpleNamespace(limit_reason=lambda: None, lock=nullcontext())
    monkeypatch.setattr(session_module, "variant_need", lambda *_args, **_kwargs: 0)

    picked = SimpleNamespace(supplier=object(), variant=object())
    session_module._replace_rejected(object(), shared, picked, _NOW)


__all__: list[str] = []
