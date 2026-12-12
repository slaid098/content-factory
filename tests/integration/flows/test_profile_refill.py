"""Scheduled profile refill flow: modes, stock counting, guard outcomes."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import add_profile_photo

from content_factory.constants import SOURCES_DIR
from content_factory.db.connection import connect
from content_factory.db.lock import GENERATOR_LOCK, UNIQ_LOCK, lock_path, try_acquire
from content_factory.db.sources import upsert_source
from content_factory.db.steps import get_settings, get_state, upsert_settings, upsert_state
from content_factory.flows.profile_refill.flow import profile_refill
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.uniqueizer import SourceCandidate
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings, StepState
from content_factory.services.steps import reset_step

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC).isoformat()


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the flow at an isolated data directory and silence alerts."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "content_factory.services.steps.service._send_trip_alert",
        lambda _connection, _text, now: now,
    )


def _make_profile(
    root: Path,
    category: str = "dating",
    name: str = "profile_2",
    *,
    production: list[dict[str, str]] | None = None,
    delivery: dict[str, Any] | None = None,
) -> None:
    directory = root / "profiles" / category / name
    directory.mkdir(parents=True)
    data: dict[str, Any] = {
        "language": "ru",
        "niche": category,
        "width": 512,
        "height": 896,
        "audio": True,
    }
    if production is not None:
        data["production"] = production
    if delivery is not None:
        data["delivery"] = delivery
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )


def _set_step(
    root: Path,
    profile_id: str,
    *,
    step: StepName = StepName.GENERATION,
    mode: StepMode = StepMode.AUTO,
    target: int = 20,
    refill_at: int = 2,
    photo_target: int = 0,
    photo_refill_at: int = 0,
) -> None:
    connection = connect(root / "db" / "db.sqlite3")
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=step,
                mode=mode,
                target=target,
                refill_at=refill_at,
                photo_target=photo_target,
                photo_refill_at=photo_refill_at,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _seed_source(root: Path, name: str = "clip_01.mp4") -> None:
    """Create one source row the uniq canary can draw from."""
    content = name.encode()
    path = root / SOURCES_DIR / "ru" / "dating_profile_2" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    connection = connect(root / "db" / "db.sqlite3")
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=path.relative_to(root).as_posix(),
                language="ru",
                profile_id="dating/profile_2",
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _uniq_recorder(calls: list[tuple[str, int]]) -> Callable[[str, int], None]:
    def start(profile_id: str, count: int) -> None:
        calls.append((profile_id, count))

    return start


def _touch_stock(
    root: Path,
    counts: int,
    category: str = "dating",
    name: str = "profile_2",
) -> None:
    directory = root / "content" / category / "ru"
    directory.mkdir(parents=True, exist_ok=True)
    db_path = root / "db" / "db.sqlite3"
    for index in range(counts):
        filename = f"{category}_{name}_run_{index:03}.mp4"
        (directory / filename).write_bytes(b"video")
        add_title(db_path, filename[: -len(".mp4")], f"Название {category} {index}")


def _touch_photos(root: Path, counts: int, category: str = "dating") -> None:
    for index in range(counts):
        add_profile_photo(
            root,
            category,
            "profile_2",
            filename=f"dating_profile_2_run_{index:03}.jpg",
        )


def _recorder(calls: list[tuple[str, int, str]]) -> Callable[[str, int, ContentType], None]:
    def start(profile_id: str, count: int, content_type: ContentType) -> None:
        calls.append((profile_id, count, content_type.value))

    return start


def _state(root: Path, profile_id: str = "dating/profile_2") -> Any:
    connection = connect(root / "db" / "db.sqlite3")
    try:
        return get_state(connection, profile_id, StepName.GENERATION)
    finally:
        connection.close()


def _mode(root: Path, profile_id: str = "dating/profile_2") -> StepMode:
    connection = connect(root / "db" / "db.sqlite3")
    try:
        return get_settings(
            connection,
            profile_id,
            StepName.GENERATION,
            config=_config(),
        ).mode
    finally:
        connection.close()


def _uniq_state(root: Path, profile_id: str = "dating/profile_2") -> Any:
    connection = connect(root / "db" / "db.sqlite3")
    try:
        return get_state(connection, profile_id, StepName.UNIQ)
    finally:
        connection.close()


def _uniq_mode(root: Path, profile_id: str = "dating/profile_2") -> StepMode:
    connection = connect(root / "db" / "db.sqlite3")
    try:
        return get_settings(
            connection,
            profile_id,
            StepName.UNIQ,
            config=_config(),
        ).mode
    finally:
        connection.close()


def _config() -> GeneratorConfig:
    return GeneratorConfig(target=20, refill_at=2)


def test_flow_is_callable_and_named() -> None:
    assert callable(profile_refill)
    assert profile_refill.name == "profile_refill"


def test_all_profiles_disabled_start_nothing(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "disabled"
    assert calls == []


def test_manual_profile_of_the_registry_is_disabled(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", mode=StepMode.MANUAL)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "disabled"
    assert calls == []


@pytest.mark.parametrize(
    ("mode", "target"),
    [(StepMode.MANUAL, 20), (StepMode.AUTO, 0)],
)
def test_disabled_tick_marks_skipped_profiles_and_keeps_counters(
    tmp_path: Path,
    mode: StepMode,
    target: int,
) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", mode=mode, target=target, refill_at=0)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        upsert_state(
            connection,
            "dating/profile_2",
            StepName.GENERATION,
            StepState(1, 2, None, None, None, None, None),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "disabled"
    assert calls == []
    state = _state(tmp_path)
    assert state.last_tick_at is not None
    assert state.error_streak == 1
    assert state.idle_ticks == 2
    assert state.trip_reason is None


def test_enabled_profile_starts_exactly_one_batch(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=3, refill_at=1)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 3, "video")]
    assert _state(tmp_path).last_success_at is not None


def test_only_first_profile_by_id_is_started(tmp_path: Path) -> None:
    _make_profile(tmp_path, "z", "profile_1")
    _make_profile(tmp_path, "a", "profile_1")
    _set_step(tmp_path, "z/profile_1", target=2, refill_at=0)
    _set_step(tmp_path, "a/profile_1", target=4, refill_at=0)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:a/profile_1"
    assert calls == [("a/profile_1", 4, "video")]


def test_profile_with_enough_stock_is_idle(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=3, refill_at=2)
    _touch_stock(tmp_path, 3)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "idle"
    assert calls == []
    assert _state(tmp_path).last_progress_at is not None


def test_generated_videos_without_titles_do_not_fill_the_target(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=3, refill_at=2)
    directory = tmp_path / "content" / "dating" / "ru"
    directory.mkdir(parents=True)
    for index in range(3):
        (directory / f"dating_profile_2_run_{index:03}.mp4").write_bytes(b"video")
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 3, "video")]


def test_fixed_profile_counts_videos_without_stored_titles(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        delivery={"title": {"mode": "fixed", "value": "Название профиля"}},
    )
    _set_step(tmp_path, "dating/profile_2", target=3, refill_at=2)
    directory = tmp_path / "content" / "dating" / "ru"
    directory.mkdir(parents=True)
    for index in range(3):
        (directory / f"dating_profile_2_run_{index:03}.mp4").write_bytes(b"video")
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "idle"
    assert calls == []


def test_profile_at_threshold_refills_only_the_deficit(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=3, refill_at=2)
    _touch_stock(tmp_path, 2)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 1, "video")]


def test_zero_target_profile_is_not_started(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=0, refill_at=0)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "disabled"
    assert calls == []


def test_photo_deficit_starts_a_photo_batch(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    _set_step(tmp_path, "dating/profile_2", photo_target=10, photo_refill_at=4)
    _touch_photos(tmp_path, 4)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 6, "photo")]


def test_mixed_profile_fills_video_before_photo(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        production=[
            {"producer": "vast", "type": "video", "qa": ["mp4", "clef"]},
            {"producer": "card", "type": "photo", "qa": ["image"]},
        ],
    )
    _set_step(tmp_path, "dating/profile_2", photo_target=10, photo_refill_at=1)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 20, "video")]


def test_mixed_profile_with_full_video_fills_photo(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        production=[
            {"producer": "vast", "type": "video", "qa": ["mp4", "clef"]},
            {"producer": "card", "type": "photo", "qa": ["image"]},
        ],
    )
    _set_step(tmp_path, "dating/profile_2", photo_target=10, photo_refill_at=4)
    _touch_stock(tmp_path, 20)
    _touch_photos(tmp_path, 4)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 6, "photo")]


def test_photo_of_first_profile_is_not_blocked_by_video_of_second(tmp_path: Path) -> None:
    mixed = [
        {"producer": "vast", "type": "video", "qa": ["mp4", "clef"]},
        {"producer": "card", "type": "photo", "qa": ["image"]},
    ]
    _make_profile(tmp_path, "a", "profile_1", production=mixed)
    _make_profile(
        tmp_path,
        "b",
        "profile_1",
        production=[{"producer": "vast", "type": "video", "qa": ["mp4", "clef"]}],
    )
    _set_step(tmp_path, "a/profile_1", photo_target=10, photo_refill_at=0)
    _set_step(tmp_path, "b/profile_1")
    calls: list[tuple[str, int, str]] = []

    first = profile_refill.fn(starter=_recorder(calls))

    assert first == "started:a/profile_1"
    assert calls == [("a/profile_1", 20, "video")]

    _touch_stock(tmp_path, 20, "a", "profile_1")
    calls.clear()

    second = profile_refill.fn(starter=_recorder(calls))

    assert second == "started:a/profile_1"
    assert calls == [("a/profile_1", 10, "photo")]


def test_photo_refill_with_zero_target_is_idle(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    _set_step(tmp_path, "dating/profile_2", photo_target=0, photo_refill_at=0)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "idle"
    assert calls == []


def test_busy_generator_skips_the_tick(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)
    lock = try_acquire(lock_path(tmp_path / "db", GENERATOR_LOCK))
    assert lock is not None
    calls: list[tuple[str, int, str]] = []
    try:
        outcome = profile_refill.fn(starter=_recorder(calls))
    finally:
        lock.release()

    assert outcome == "generator_busy"
    assert calls == []
    assert _state(tmp_path).last_tick_at is not None
    assert _state(tmp_path).error_streak == 0


def test_starter_failure_returns_start_failed(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)

    def failing(profile_id: str, count: int, content_type: ContentType) -> None:
        raise RuntimeError("prefect down")

    outcome = profile_refill.fn(starter=failing)

    assert outcome == "start_failed"
    assert _state(tmp_path).error_streak == 1
    assert any(
        record["level"].name == "ERROR" and "prefect down" in record["message"]
        for record in log_records
    )


def test_repeated_start_failures_trip_the_step(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)

    def failing(profile_id: str, count: int, content_type: ContentType) -> None:
        raise RuntimeError("prefect down")

    assert profile_refill.fn(starter=failing) == "start_failed"
    assert profile_refill.fn(starter=failing) == "start_failed"
    outcome = profile_refill.fn(starter=failing)

    state = _state(tmp_path)
    assert outcome == "trip:dating/profile_2"
    assert state.error_streak == 3
    assert state.trip_reason is not None
    assert _mode(tmp_path) is StepMode.MANUAL


def test_reset_after_trip_returns_the_step_to_auto_and_starts_again(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)

    def failing(profile_id: str, count: int, content_type: ContentType) -> None:
        raise RuntimeError("prefect down")

    for _ in range(3):
        profile_refill.fn(starter=failing)
    assert _mode(tmp_path) is StepMode.MANUAL

    reset_step(
        tmp_path,
        "dating/profile_2",
        StepName.GENERATION,
        config=_config(),
    )
    calls: list[tuple[str, int, str]] = []
    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:dating/profile_2"
    assert calls == [("dating/profile_2", 2, "video")]
    assert _mode(tmp_path) is StepMode.AUTO
    assert _state(tmp_path).trip_reason is None


def test_started_batch_without_new_stock_counts_as_idle_and_trips(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)
    calls: list[tuple[str, int, str]] = []

    assert profile_refill.fn(starter=_recorder(calls)) == "started:dating/profile_2"

    outcomes = [profile_refill.fn(starter=_recorder(calls)) for _ in range(6)]

    assert outcomes[:-1] == ["started:dating/profile_2"] * 5
    assert outcomes[-1] == "trip:dating/profile_2"
    state = _state(tmp_path)
    assert state.idle_ticks == 6
    assert state.trip_reason is not None
    assert _mode(tmp_path) is StepMode.MANUAL
    assert profile_refill.fn(starter=_recorder(calls)) == "disabled"


def test_idle_tick_does_not_trip_before_the_limit(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)

    profile_refill.fn(starter=_recorder([]))
    outcome = profile_refill.fn(starter=_recorder([]))

    assert outcome == "started:dating/profile_2"
    assert _state(tmp_path).idle_ticks == 1
    assert _state(tmp_path).trip_reason is None
    assert _mode(tmp_path) is StepMode.AUTO


def test_manual_profile_does_not_take_part(tmp_path: Path) -> None:
    _make_profile(tmp_path, "a", "profile_1")
    _make_profile(tmp_path, "b", "profile_1")
    _set_step(tmp_path, "a/profile_1", mode=StepMode.MANUAL, target=5, refill_at=0)
    _set_step(tmp_path, "b/profile_1", target=4, refill_at=0)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "started:b/profile_1"
    assert calls == [("b/profile_1", 4, "video")]


def test_profile_without_settings_row_is_ignored(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "deleted/profile_1", target=2, refill_at=0)
    calls: list[tuple[str, int, str]] = []

    outcome = profile_refill.fn(starter=_recorder(calls))

    assert outcome == "disabled"
    assert calls == []


def test_new_stock_since_the_last_sync_counts_as_success(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=1)

    profile_refill.fn(starter=_recorder([]))
    _touch_stock(tmp_path, 1)
    outcome = profile_refill.fn(starter=_recorder([]))

    assert outcome == "started:dating/profile_2"
    state = _state(tmp_path)
    assert state.idle_ticks == 0
    assert state.error_streak == 0


def test_uniq_manual_profile_is_never_started(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    calls: list[tuple[str, int, str]] = []
    uniq_calls: list[tuple[str, int]] = []

    outcome = profile_refill.fn(
        starter=_recorder(calls),
        uniq_starter=_uniq_recorder(uniq_calls),
    )

    assert outcome == "started:dating/profile_2"
    assert uniq_calls == []
    assert _uniq_state(tmp_path).last_tick_at is None


def test_uniq_auto_starts_the_canary_without_generation(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=3, refill_at=1)
    _seed_source(tmp_path)
    calls: list[tuple[str, int, str]] = []
    uniq_calls: list[tuple[str, int]] = []

    outcome = profile_refill.fn(
        starter=_recorder(calls),
        uniq_starter=_uniq_recorder(uniq_calls),
    )

    assert outcome == "uniq_started:dating/profile_2"
    assert calls == []
    assert uniq_calls == [("dating/profile_2", 3)]
    assert _uniq_state(tmp_path).last_success_at is not None


def test_uniq_and_generation_start_independently(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", target=2, refill_at=0)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=3, refill_at=1)
    _seed_source(tmp_path)
    calls: list[tuple[str, int, str]] = []
    uniq_calls: list[tuple[str, int]] = []

    outcome = profile_refill.fn(
        starter=_recorder(calls),
        uniq_starter=_uniq_recorder(uniq_calls),
    )

    assert outcome == "started:dating/profile_2|uniq_started:dating/profile_2"
    assert calls == [("dating/profile_2", 2, "video")]
    assert uniq_calls == [("dating/profile_2", 3)]


def test_uniq_auto_without_sources_leaves_an_explicit_reason(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=3, refill_at=1)
    uniq_calls: list[tuple[str, int]] = []

    outcome = profile_refill.fn(uniq_starter=_uniq_recorder(uniq_calls))

    assert outcome == "uniq_no_sources:dating/profile_2"
    assert uniq_calls == []
    assert _uniq_state(tmp_path).idle_ticks == 1


def test_uniq_auto_at_target_is_idle(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=3, refill_at=2)
    _touch_stock(tmp_path, 3)
    uniq_calls: list[tuple[str, int]] = []

    outcome = profile_refill.fn(uniq_starter=_uniq_recorder(uniq_calls))

    assert outcome == "uniq_idle"
    assert uniq_calls == []
    assert _uniq_state(tmp_path).last_progress_at is not None


def test_busy_uniq_lock_defers_the_canary(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=2, refill_at=0)
    _seed_source(tmp_path)
    lock = try_acquire(lock_path(tmp_path / "db", UNIQ_LOCK))
    assert lock is not None
    uniq_calls: list[tuple[str, int]] = []
    try:
        outcome = profile_refill.fn(uniq_starter=_uniq_recorder(uniq_calls))
    finally:
        lock.release()

    assert outcome == "uniq_busy"
    assert uniq_calls == []
    assert _uniq_state(tmp_path).last_tick_at is not None
    assert _uniq_state(tmp_path).error_streak == 0


def test_repeated_uniq_start_failures_trip_the_step(tmp_path: Path) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=2, refill_at=0)
    _seed_source(tmp_path)

    def failing(profile_id: str, count: int) -> None:
        raise RuntimeError("prefect down")

    assert profile_refill.fn(uniq_starter=failing) == "uniq_start_failed"
    assert profile_refill.fn(uniq_starter=failing) == "uniq_start_failed"
    outcome = profile_refill.fn(uniq_starter=failing)

    state = _uniq_state(tmp_path)
    assert outcome == "uniq_trip"
    assert state.error_streak == 3
    assert state.trip_reason is not None
    assert _uniq_mode(tmp_path) is StepMode.MANUAL


def test_reset_after_uniq_trip_keeps_manual_and_does_not_restart_the_canary(
    tmp_path: Path,
) -> None:
    _make_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_2", mode=StepMode.MANUAL)
    _set_step(tmp_path, "dating/profile_2", step=StepName.UNIQ, target=2, refill_at=0)
    _seed_source(tmp_path)

    def failing(profile_id: str, count: int) -> None:
        raise RuntimeError("prefect down")

    for _ in range(3):
        profile_refill.fn(uniq_starter=failing)
    assert _uniq_mode(tmp_path) is StepMode.MANUAL

    reset_step(
        tmp_path,
        "dating/profile_2",
        StepName.UNIQ,
        config=_config(),
    )
    calls: list[tuple[str, int]] = []
    outcome = profile_refill.fn(uniq_starter=_uniq_recorder(calls))

    assert outcome == "disabled"
    assert calls == []
    assert _uniq_mode(tmp_path) is StepMode.MANUAL
    assert _uniq_state(tmp_path).trip_reason is None
