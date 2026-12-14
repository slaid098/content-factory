"""Manual source intake flow: lock, idempotency and uniq-only selection."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import (
    make_profile,
    make_programmatic_profile,
    make_uniq_profile,
)

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, SOURCES_DIR
from content_factory.db.connection import connect
from content_factory.db.lock import SOURCE_IMPORT_LOCK, lock_path, try_acquire
from content_factory.db.sources import get_source, list_sources
from content_factory.flows.source_intake.flow import source_intake
from content_factory.schemas.generator.uniqueizer import ImportResult
from content_factory.services.uniqueizer import importer, intake

_ROOT = Path(__file__).resolve().parents[3]
_PROFILE = "uniq/shorts_ru"


@pytest.fixture(autouse=True)
def _data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the flow at an isolated data directory without PostgreSQL."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fake_media(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat every source file as a readable video and pass the ffprobe gate."""
    monkeypatch.setattr(importer, "probe", lambda _path: SimpleNamespace(duration=5.0))
    monkeypatch.setattr(intake, "ffprobe_reason", lambda: None)


def _source(
    data_dir: Path,
    profile_id: str,
    name: str,
    *,
    language: str = "ru",
    content: bytes | None = None,
) -> Path:
    path = data_dir / SOURCES_DIR / language / profile_id.replace("/", "_") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if content is not None else name.encode())
    return path


def _count(data_dir: Path, table: str) -> int:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        row = connection.execute(f"SELECT COUNT(*) AS total FROM {table}").fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["total"])


def test_source_intake_deployment_has_no_schedule() -> None:
    deployments = yaml.safe_load((_ROOT / "prefect.yaml").read_text(encoding="utf-8"))[
        "deployments"
    ]
    deployment = next(item for item in deployments if item["name"] == "source_intake")

    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert "schedules" not in deployment


def test_flow_imports_only_uniq_slug_folders_and_is_idempotent(tmp_path: Path) -> None:
    profiles = tmp_path / PROFILES_DIR
    make_uniq_profile(profiles)
    make_profile(profiles, "dating/profile_2")
    make_programmatic_profile(profiles, "script/posts_1", profile_type="posts")
    uniq = _source(tmp_path, _PROFILE, "clip.mp4")
    _source(tmp_path, "dating/profile_2", "gen.mp4")
    _source(tmp_path, "script/posts_1", "post.jpg", content=b"photo")

    first = source_intake.fn()
    second = source_intake.fn()

    assert first.startswith("done profiles=1")
    assert "added=1" in first
    assert second.startswith("done profiles=1")
    assert "added=0" in second
    assert "unchanged=1" in second
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        rows = list_sources(connection, "ru", _PROFILE)
        generation = list_sources(connection, "ru", "dating/profile_2")
        posts = list_sources(connection, "ru", "script/posts_1")
        stored = get_source(connection, uniq.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert [item.path for item in rows] == [uniq.relative_to(tmp_path).as_posix()]
    assert rows[0].profile_id == _PROFILE
    assert rows[0].sha256 == hashlib.sha256(b"clip.mp4").hexdigest()
    assert generation == [] and posts == []
    assert stored is not None and stored.use_count == 0
    for table in ("source_cursors", "uniq_claims", "uniq_cursors", "stock_items", "generator_runs"):
        assert _count(tmp_path, table) == 0


def test_flow_marks_missing_after_an_empty_folder_scan(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    path = _source(tmp_path, _PROFILE, "clip.mp4")
    first = source_intake.fn()
    assert "added=1" in first

    path.unlink()
    second = source_intake.fn()

    assert "missing=1" in second
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        stored = get_source(connection, path.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert stored is not None and stored.missing_at is not None


def test_flow_keeps_rows_when_sources_root_is_missing(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    path = _source(tmp_path, _PROFILE, "clip.mp4")
    source_intake.fn()
    (tmp_path / SOURCES_DIR / "ru").rename(tmp_path / "moved-sources")

    result = source_intake.fn()

    assert result.startswith("done profiles=0")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        stored = get_source(connection, path.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert stored is not None and stored.missing_at is None


def test_flow_keeps_rows_when_ffprobe_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    path = _source(tmp_path, _PROFILE, "clip.mp4")
    source_intake.fn()
    path.unlink()
    monkeypatch.setattr(intake, "ffprobe_reason", lambda: "ffprobe не найден в PATH")

    result = source_intake.fn()

    assert result.startswith("preflight:")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        stored = get_source(connection, path.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert stored is not None and stored.missing_at is None


def test_flow_without_uniq_profiles_is_a_noop(tmp_path: Path) -> None:
    profiles = tmp_path / PROFILES_DIR
    make_profile(profiles, "dating/profile_2")
    _source(tmp_path, "dating/profile_2", "gen.mp4")
    (tmp_path / SOURCES_DIR / "russian" / "unknown").mkdir(parents=True)

    assert source_intake.fn().startswith("done profiles=0 added=0")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM source_items").fetchone()[0] == 0
    finally:
        connection.close()


def test_parallel_runs_do_not_scan_at_the_same_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _source(tmp_path, _PROFILE, "clip.mp4")
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    errors: list[BaseException] = []

    def slow_import(data_dir: Path, profiles: Any) -> tuple[ImportResult, ...]:
        calls.append("scan")
        entered.set()
        if not release.wait(10):
            raise AssertionError("the first intake was not released")
        return ()

    monkeypatch.setattr(intake, "import_sources", slow_import)

    def run_first() -> None:
        try:
            source_intake.fn()
        except BaseException as ex:  # pragma: no cover - reported through errors
            errors.append(ex)

    first = threading.Thread(target=run_first)
    first.start()
    try:
        assert entered.wait(10)
        assert source_intake.fn() == "source_busy"
    finally:
        release.set()
        first.join(timeout=10)

    assert not first.is_alive()
    assert errors == []
    assert calls == ["scan"]


def test_busy_lock_does_not_open_the_database(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _source(tmp_path, _PROFILE, "clip.mp4")
    lock = try_acquire(lock_path(tmp_path / DB_DIR, SOURCE_IMPORT_LOCK))
    assert lock is not None
    try:
        assert source_intake.fn() == "source_busy"
    finally:
        lock.release()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM source_items").fetchone()[0] == 0
    finally:
        connection.close()


def test_previous_profiles_stay_committed_when_one_profile_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles = tmp_path / PROFILES_DIR
    make_uniq_profile(profiles, "uniq/shorts_de", extra={"language": "de"})
    make_uniq_profile(profiles, "uniq/shorts_ru")
    stable = _source(tmp_path, "uniq/shorts_de", "clip.mp4", language="de")
    _source(tmp_path, _PROFILE, "a_good.mp4")
    broken = _source(tmp_path, _PROFILE, "b_broken.mp4")

    def fragile_probe(path: Path) -> Any:
        if path.name == broken.name:
            raise RuntimeError("probe broke")
        return SimpleNamespace(duration=5.0)

    monkeypatch.setattr(importer, "probe", fragile_probe)

    with pytest.raises(RuntimeError, match="probe broke"):
        intake.intake_sources(tmp_path)

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        de_rows = list_sources(connection, "de", "uniq/shorts_de")
        ru_rows = list_sources(connection, "ru", _PROFILE)
        stable_row = get_source(connection, stable.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert [item.path for item in de_rows] == [stable.relative_to(tmp_path).as_posix()]
    assert stable_row is not None
    assert ru_rows == []
