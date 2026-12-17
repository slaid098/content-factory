"""Uniq canary and shadow flows: isolation, preflight and explicit reasons."""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loguru import logger
from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import add_profile
from tests.unit.generator.helpers import make_programmatic_profile, make_uniq_profile
from tests.unit.production import uniq_fake

from content_factory.config.settings import get_settings
from content_factory.constants import (
    ARCHIVE_DIR,
    BUFFER_DIR,
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    SOURCES_DIR,
    UNIQUE_DIR,
)
from content_factory.db import generator_runs, uniq, uniq_retention
from content_factory.db import uniq_qc as uniq_qc_store
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.lock import (
    GENERATOR_LOCK,
    SOURCE_IMPORT_LOCK,
    UNIQ_LOCK,
    UNIQ_SHADOW_LOCK,
    lock_path,
    try_acquire,
)
from content_factory.db.sources import get_source, upsert_source
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state, upsert_settings
from content_factory.db.stock import count_ready
from content_factory.exceptions.generator import GeneratorError
from content_factory.flows.assembly_batch.flow import assembly_batch
from content_factory.flows.generator_recovery.flow import generator_recovery
from content_factory.flows.text_batch import flow as text_module
from content_factory.flows.text_batch.flow import text_batch
from content_factory.flows.uniq_batch import batch as batch_module
from content_factory.flows.uniq_batch.flow import uniq_batch
from content_factory.flows.uniq_qc.flow import uniq_qc
from content_factory.flows.uniq_shadow.flow import uniq_shadow
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ
from content_factory.schemas.generator.uniqueizer import SourceCandidate
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings
from content_factory.services.generator import postprocess, profile_checks
from content_factory.services.generator import publish as generator_publish
from content_factory.services.incidents import list_incidents
from content_factory.services.production import uniq as uniq_production
from content_factory.services.production import uniq_qc as uniq_qc_service
from content_factory.services.steps import service
from content_factory.services.stock import sync_stock

_PROFILE = "uniq/shorts_ru"
_SLUG = "uniq_shorts_ru"
_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC).isoformat()
_CONFIG = GeneratorConfig(target=20, refill_at=2)


@pytest.fixture(autouse=True)
def _quiet_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the flows away from Telegram."""
    monkeypatch.setattr(
        service,
        "_send_trip_alert",
        lambda _connection, _text, now: now,
    )
    monkeypatch.setattr(service, "save_alert_time", lambda *_args, **_kwargs: None)


@pytest.fixture(autouse=True)
def _measured_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measure every fake MP4 as the profile-length video without ffprobe."""
    monkeypatch.setattr(
        uniq_production,
        "probe_media",
        lambda path, **kwargs: SimpleNamespace(frames=119),
    )


@pytest.fixture(autouse=True)
def _measured_media(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the QC probe consistent facts for the fake sources and copies."""

    def probe(path: Path, **kwargs: Any) -> SimpleNamespace:
        del kwargs
        return SimpleNamespace(
            path=path,
            frames=119,
            duration=5.0,
            width=1080,
            height=1920,
            has_video=True,
            has_audio=False,
            size=path.stat().st_size,
        )

    monkeypatch.setattr(uniq_qc_service, "probe_media", probe)
    monkeypatch.setattr(uniq_qc_service, "_ffprobe_available", lambda: True)


@pytest.fixture(autouse=True)
def _sqlite_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep these tests on the local SQLite backend."""
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    engine: Path | None,
    *,
    scenario: str = "success",
    install: bool = True,
    content_id: Path | None = None,
    content_id_scenario: str = "checked",
) -> Path | None:
    """Point the process settings at an isolated data directory and engine."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(data_dir / "generated"))
    monkeypatch.setenv("GENERATOR_UNIQ_OUTPUT_DIR", str(data_dir / "uniq"))
    monkeypatch.setenv("GENERATOR_UNIQ_SHADOW_DIR", str(data_dir / "shadow"))
    monkeypatch.setenv("GENERATOR_UNIQ_WORK_DIR", str(data_dir / "uniq-work"))
    monkeypatch.setenv("GENERATOR_UNIQ_TIMEOUT", "2")
    if content_id is None:
        content_id = uniq_fake.install_content_id(
            data_dir / "fake-content-id.py",
            content_id_scenario,
        )
    monkeypatch.setenv("GENERATOR_CONTENT_ID_EXECUTABLE", str(content_id))
    monkeypatch.setenv("FAKE_CONTENT_ID_SCENARIO", content_id_scenario)
    if engine is None:
        monkeypatch.delenv("GENERATOR_UNIQ_EXECUTABLE", raising=False)
        get_settings.cache_clear()
        return None
    installed = uniq_fake.install(engine, scenario) if install else engine
    monkeypatch.setenv("GENERATOR_UNIQ_EXECUTABLE", str(installed))
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", scenario)
    get_settings.cache_clear()
    return installed


def _set_step(
    data_dir: Path,
    *,
    profile_id: str = _PROFILE,
    mode: StepMode = StepMode.AUTO,
    target: int = 2,
    refill_at: int = 0,
    max_errors: int = 3,
    max_idle_ticks: int = 6,
) -> None:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=StepName.UNIQ,
                mode=mode,
                target=target,
                refill_at=refill_at,
                limit=1,
                max_errors=max_errors,
                max_idle_ticks=max_idle_ticks,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _seed_source(
    data_dir: Path,
    name: str = "clip_01.mp4",
    *,
    profile_id: str = _PROFILE,
) -> Path:
    """Create one source file and its row."""
    content = name.encode()
    slug = profile_id.replace("/", "_")
    path = data_dir / SOURCES_DIR / "ru" / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=path.relative_to(data_dir).as_posix(),
                language="ru",
                profile_id=profile_id,
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _stock(data_dir: Path, count: int, *, profile_id: str = _PROFILE) -> None:
    """Create *count* ready stock files of a uniq profile with their titles."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for index in range(count):
            stem = f"stock_{index}"
            relative = f"{CONTENT_DIR}/uniq/ru/{stem}.mp4"
            file = data_dir / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"video")
            connection.execute(
                """
                INSERT INTO stock_items (
                    path, language, niche, content_type, profile_id, size, created_at
                ) VALUES (?, 'ru', 'uniq', 'video', ?, 5, ?)
                """,
                (relative, profile_id, _NOW),
            )
        connection.commit()
    finally:
        connection.close()
    for index in range(count):
        add_title(data_dir / DB_DIR / DB_FILENAME, f"stock_{index}", f"Название {index}")


def _claim(
    data_dir: Path,
    *,
    status: str = uniq.RUNNING,
    lease_until: str = "2099-01-01T00:00:00+00:00",
    journaled: int = 0,
    copy_index: int = 1,
) -> None:
    """Insert one uniq claim without its journal item."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.execute(
            """
            INSERT INTO uniq_claims (
                language, profile_id, source_path, copy_index, source_sha256,
                attempt, status, item, run_id, owner, lease_until, journaled,
                created_at, updated_at
            ) VALUES ('ru', ?, 'sources/ru/uniq_shorts_ru/clip_01.mp4', ?, 'hash',
                      1, ?, 'item.mp4', 'run', 'owner', ?, ?, ?, ?)
            """,
            (_PROFILE, copy_index, status, lease_until, journaled, _NOW, _NOW),
        )
        connection.commit()
    finally:
        connection.close()


def _outcome(result: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in result.split() if "=" in part)


def _run_qc(profile: str = _PROFILE, *, allow_unchecked: bool = False) -> str:
    """Run one manual QC tick for *profile*."""
    return uniq_qc.fn(profile, allow_unchecked_content_id=allow_unchecked)


def _failed_item(data_dir: Path, *, profile_id: str = _PROFILE) -> None:
    """Insert one closed uniq run with a terminal failed item."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.execute(
            """
            INSERT INTO generator_runs (
                run_id, status, profiles, count, started_at, updated_at, run_kind
            ) VALUES ('failed-run', 'done', ?, 1, ?, ?, ?)
            """,
            (f'["{profile_id}"]', _NOW, _NOW, RUN_KIND_UNIQ),
        )
        connection.execute(
            """
            INSERT INTO generator_items (
                run_id, profile, file, producer, type, status, updated_at
            ) VALUES ('failed-run', ?, 'failed.mp4', 'uniq', 'video', ?, ?)
            """,
            (profile_id, generator_runs.ITEM_FAILED, _NOW),
        )
        connection.commit()
    finally:
        connection.close()


def _old_cli_engine(path: Path) -> Path:
    """Write an engine with the legacy ``--job/--result`` contract."""
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if sys.argv[1:] == ['render', '--help']:\n"
        "    print('usage: render --job JOB --result RESULT')\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _manifest_engine(path: Path, known: list[str]) -> Path:
    """Write an engine whose ``profiles --json`` lists only *known* ids."""
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1:] == ['render', '--help']:\n"
        "    print('usage: render --input --output --profile --copy-index "
        "--attempt --result')\n"
        "    raise SystemExit(0)\n"
        "if sys.argv[1:] == ['profiles', '--json']:\n"
        f"    print(json.dumps({{'profiles': [{{'id': item}} for item in {known!r}]}}))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _settings(data_dir: Path) -> Any:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return read_step_settings(connection, _PROFILE, StepName.UNIQ, _CONFIG)
    finally:
        connection.close()


def _state(data_dir: Path) -> Any:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return get_state(connection, _PROFILE, StepName.UNIQ)
    finally:
        connection.close()


def test_batch_renders_only_auto_profiles_into_its_own_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(_PROFILE, 1)

    run = _outcome(result)
    assert run["status"] == "retry"
    assert run["generated"] == "1"
    root = tmp_path / "uniq"
    run_dir = root / "ru" / _SLUG / run["run"]
    published = run_dir / "source" / f"{_SLUG}_{run['run']}_001_uniq.mp4"
    assert published.is_file()
    assert published.with_name(published.name + ".uniq.json").is_file()
    assert (run_dir / "run.json").is_file()
    assert list((tmp_path / "generated").iterdir()) == []
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        row = generator_runs.get_run(connection, run["run"])
        cursor = uniq.get_uniq_cursor(connection, "ru", _PROFILE)
        source_row = get_source(connection, source.relative_to(tmp_path).as_posix())
        claims = uniq.list_claims(connection, _PROFILE)
        items = generator_runs.list_items(connection, run["run"])
    finally:
        connection.close()
    assert row is not None
    assert cursor == source.relative_to(tmp_path).as_posix()
    assert source_row is not None and source_row.use_count == 1
    assert [claim.status for claim in claims] == [uniq.COMPLETED]
    assert [item.status for item in items] == [generator_runs.QC_PENDING]


def test_canary_copy_gets_frames_and_reaches_stock_after_text_and_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful uniq copy keeps its frame count and reaches profile stock."""
    make_uniq_profile(tmp_path / PROFILES_DIR, text=True)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(_PROFILE, 1)
    outcome = _outcome(result)
    assert outcome["status"] == "retry"
    run_id = outcome["run"]
    assert _run_qc().startswith("qc:passed=1")

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    assert item.frames == 119
    assert item.status == generator_runs.DOWNLOADED

    def write_card(profile: Any, item: Any, run_dir: Path) -> None:
        path = run_dir / "text" / f"{Path(item.file).stem}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"blocks": [{"lines": ["Текст копии"]}]}\n', encoding="utf-8")

    mixes: list[tuple[Path | None, bool]] = []

    def mix(
        profile: Any,
        overlay: Any,
        source: Path,
        output: Path,
        audio: Path | None,
        *,
        keep_audio: bool = False,
    ) -> None:
        del profile, overlay
        mixes.append((audio, keep_audio))
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output)

    def check(path: Path, expected: float, expect_audio: bool = False) -> Any:
        del expected, expect_audio
        return SimpleNamespace(duration=119 / 24, path=path)

    monkeypatch.setattr(text_module, "make_text_handler", lambda *args, **kwargs: write_card)
    monkeypatch.setattr(postprocess.overlay, "mix", mix)
    monkeypatch.setattr(
        postprocess.media,
        "probe",
        lambda path: SimpleNamespace(width=1080, height=1920, duration=119 / 24, has_audio=True),
    )
    monkeypatch.setattr(postprocess.qa, "check_video", check)

    assert text_batch.fn("uniq", "uniq", scheduled_tick=False) == "done:1"
    assert assembly_batch.fn("uniq", "uniq", scheduled_tick=False) == "done:1"
    assert mixes == [(None, True)]

    published = tmp_path / CONTENT_DIR / "dating" / "ru" / item.file
    assert published.is_file()
    sync_stock(tmp_path)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert (
            count_ready(
                connection,
                tmp_path / DB_DIR / DB_FILENAME,
                _PROFILE,
                needs_title=False,
            )
            == 1
        )
        done = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    assert done.status == generator_runs.ITEM_DONE
    assert done.final_path == str(tmp_path / "uniq" / "ru" / _SLUG / run_id / "final" / item.file)


def test_flow_llm_check_without_text_uses_vision_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uniq QC auto-selects vision frames for an LLM check without an artifact."""
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        checks=[
            {
                "id": "vision_qc",
                "kind": "llm",
                "stage": "qc",
                "criteria": ["clarity"],
                "pass_score": 70,
                "frames": 2,
            }
        ],
    )
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    run_dir = tmp_path / "uniq" / "ru" / _SLUG / outcome["run"]
    published = next((run_dir / "source").glob("*.mp4"))
    assert not (run_dir / "text" / f"{published.stem}.json").exists()
    probes: list[Path] = []
    frames: list[float] = []

    def probe(path: Path, *, timeout: float = 20.0) -> Any:
        del timeout
        probes.append(path)
        return SimpleNamespace(
            path=path,
            duration=5.0,
            width=1080,
            height=1920,
            has_video=True,
            has_audio=False,
            size=path.stat().st_size,
        )

    def frame_png(path: Path, seconds: float, *, timeout: float = 20.0) -> bytes:
        del path, timeout
        frames.append(seconds)
        return f"png-{seconds}".encode()

    monkeypatch.setattr(profile_checks.media, "probe", probe)
    monkeypatch.setattr(profile_checks.media, "frame_png", frame_png)
    requests: list[dict[str, Any]] = []
    answer = json.dumps({"scores": {"clarity": 9}, "reasons": {"clarity": "ясно"}})

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"content": answer}}]}, request=request
        )

    real_client = httpx.Client

    def client(*, timeout: float | None = None, **kwargs: Any) -> httpx.Client:
        del kwargs
        return real_client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(profile_checks.httpx, "Client", client)

    result = _run_qc()

    assert result.startswith("qc:passed=1")
    assert probes == [published]
    assert len(frames) == 2
    assert len(requests) == 1
    content = requests[0]["messages"][1]["content"]
    assert len([part for part in content if part["type"] == "image_url"]) == 2


def test_canary_copy_without_text_reaches_stock_after_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uniq pipeline without ``text`` sends its copy straight to assembly."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(_PROFILE, 1)
    outcome = _outcome(result)
    assert outcome["status"] == "retry"
    run_id = outcome["run"]
    assert _run_qc().startswith("qc:passed=1")

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    assert item.frames == 119
    assert item.status == generator_runs.TEXT_READY

    def check(path: Path, expected: float, expect_audio: bool = False) -> Any:
        del expected, expect_audio
        return SimpleNamespace(duration=119 / 24, path=path)

    monkeypatch.setattr(
        postprocess.media,
        "probe",
        lambda path: SimpleNamespace(width=1080, height=1920, duration=119 / 24, has_audio=True),
    )
    monkeypatch.setattr(postprocess.qa, "check_video", check)
    monkeypatch.setattr(
        postprocess.overlay,
        "mix_music",
        lambda *args, **kwargs: pytest.fail("uniq never replaces the source audio"),
    )

    assert assembly_batch.fn("uniq", "uniq", scheduled_tick=False) == "done:1"

    published = tmp_path / CONTENT_DIR / "dating" / "ru" / item.file
    assert published.is_file()
    sync_stock(tmp_path)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert (
            count_ready(
                connection,
                tmp_path / DB_DIR / DB_FILENAME,
                _PROFILE,
                needs_title=False,
            )
            == 1
        )
        done = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    assert done.status == generator_runs.ITEM_DONE
    assert done.final_path == str(tmp_path / "uniq" / "ru" / _SLUG / run_id / "final" / item.file)


def test_qc_selects_only_uniq_profiles_with_a_qc_block(
    tmp_path: Path,
) -> None:
    """Generation, programmatic and a uniq profile without ``qc`` stay out."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        "uniq/shorts_en",
        pipeline=["uniq", "assembly"],
    )
    add_profile(tmp_path, name="profile_2")
    make_programmatic_profile(tmp_path / PROFILES_DIR, "script/shorts_ru")

    profiles = uniq_qc_service.qc_profiles(tmp_path)

    assert [profile.id for profile in profiles] == ["uniq/shorts_ru"]


def test_qc_quality_failure_returns_the_claim_and_item_to_the_producer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced MP4 never reaches the text queue and starts a new render."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    published = (
        tmp_path
        / "uniq"
        / "ru"
        / _SLUG
        / outcome["run"]
        / "source"
        / f"{_SLUG}_{outcome['run']}_001_uniq.mp4"
    )
    published.write_bytes(b"replaced after commit")

    assert "retried=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc_store.read_qc(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        item = generator_runs.list_items(connection, outcome["run"])[0]
        in_flight = generator_runs.count_in_flight_items(connection, _PROFILE)
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc_store.RETRY
    assert claim is not None and claim.status == uniq.RETRY
    assert claim.published_path is None
    assert item.status == generator_runs.RETRY
    assert in_flight == 0


def test_qc_retry_after_a_withdrawn_pass_returns_the_released_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass withdrawn at publish must not pin its released item in flight."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert _run_qc().startswith("qc:passed=1")

    published = (
        tmp_path
        / "uniq"
        / "ru"
        / _SLUG
        / outcome["run"]
        / "source"
        / f"{_SLUG}_{outcome['run']}_001_uniq.mp4"
    )
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, outcome["run"])[0]
    finally:
        connection.close()
    assert item.status == generator_runs.TEXT_READY

    published.write_bytes(b"replaced after the pass")
    with pytest.raises(GeneratorError, match="MP4"):
        generator_publish._claim_uniqueization(item, tmp_path)

    assert "retried=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc_store.read_qc(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        item = generator_runs.list_items(connection, outcome["run"])[0]
        in_flight = generator_runs.count_in_flight_items(connection, _PROFILE)
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc_store.RETRY
    assert claim is not None and claim.status == uniq.RETRY
    assert claim.published_path is None
    assert item.status == generator_runs.RETRY
    assert in_flight == 0

    second = _outcome(uniq_batch.fn(_PROFILE, 1))
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        new_item = generator_runs.list_items(connection, second["run"])[0]
    finally:
        connection.close()
    assert claim is not None and claim.attempt == 2
    assert claim.run_id == second["run"]
    assert new_item.status == generator_runs.QC_PENDING


def test_qc_transient_probe_failure_keeps_the_item_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing probe is retried on the same artifact, not re-rendered."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    monkeypatch.setattr(uniq_qc_service, "_ffprobe_available", lambda: False)

    assert "retried=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc_store.read_qc(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        item = generator_runs.list_items(connection, outcome["run"])[0]
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc_store.RETRY
    assert claim is not None and claim.status == uniq.COMPLETED
    assert item.status == generator_runs.QC_PENDING


def test_qc_quality_failure_is_requeued_when_the_claim_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale quality verdict requeues the check instead of leaving it running."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    published = (
        tmp_path
        / "uniq"
        / "ru"
        / _SLUG
        / outcome["run"]
        / "source"
        / f"{_SLUG}_{outcome['run']}_001_uniq.mp4"
    )
    published.write_bytes(b"replaced after commit")
    monkeypatch.setattr(uniq_qc_store, "retry_quality", lambda *_args, **_kwargs: False)

    assert "retried=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc_store.read_qc(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        item = generator_runs.list_items(connection, outcome["run"])[0]
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc_store.RETRY
    assert qc.reason == "claim uniq сменил item во время QC"
    assert claim is not None and claim.status == uniq.COMPLETED
    assert item.status == generator_runs.QC_PENDING


def test_qc_source_failure_is_requeued_when_the_claim_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale source verdict requeues the check instead of closing the row."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    source.write_bytes(b"replaced source")
    monkeypatch.setattr(uniq_qc_store, "fail_qc", lambda *_args, **_kwargs: False)

    assert "retried=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc_store.read_qc(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        claim = uniq.read_claim(
            connection,
            _PROFILE,
            source.relative_to(tmp_path).as_posix(),
            1,
        )
        item = generator_runs.list_items(connection, outcome["run"])[0]
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc_store.RETRY
    assert qc.reason == "claim uniq сменил item во время QC"
    assert claim is not None and claim.status == uniq.COMPLETED
    assert item.status == generator_runs.QC_PENDING


def test_scheduled_qc_failure_stops_only_the_qc_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken QC check pauses its own step and leaves the render auto."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _configure(monkeypatch, tmp_path, None)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        for step, target in ((StepName.UNIQ, 2), (StepName.UNIQ_QC, 0)):
            upsert_settings(
                connection,
                StepSettings(
                    profile_id=_PROFILE,
                    step=step,
                    mode=StepMode.AUTO,
                    target=target,
                    refill_at=0,
                    limit=1,
                    max_errors=1,
                    max_idle_ticks=6,
                ),
                _NOW,
            )
        connection.commit()
    finally:
        connection.close()

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise DatabaseError("database is down")

    monkeypatch.setattr(uniq_qc_store, "claim_due", broken)

    with pytest.raises(DatabaseError, match="database is down"):
        uniq_qc.fn(scheduled_tick=True)

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc = read_step_settings(connection, _PROFILE, StepName.UNIQ_QC, _CONFIG)
        uniq_step = read_step_settings(connection, _PROFILE, StepName.UNIQ, _CONFIG)
        state = get_state(connection, _PROFILE, StepName.UNIQ_QC)
    finally:
        connection.close()
    assert qc.mode is StepMode.MANUAL
    assert state.trip_reason is not None
    assert uniq_step.mode is StepMode.AUTO
    assert state.error_streak == 1


def test_scheduled_tick_does_not_start_a_manual_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert not (tmp_path / "uniq").exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert generator_runs.list_unfinished_runs(connection) == []
    finally:
        connection.close()


def test_manual_run_ignores_the_mode_and_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual run is an explicit request, not a scheduled tick."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL, target=0)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(_PROFILE, 1)

    outcome = _outcome(result)
    assert outcome["status"] == "retry"
    assert outcome["generated"] == "1"
    assert (tmp_path / "uniq" / "ru" / _SLUG / outcome["run"]).is_dir()


def test_scheduled_tick_renders_the_target_deficit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=2)
    _seed_source(tmp_path, "clip_01.mp4")
    _seed_source(tmp_path, "clip_02.mp4")
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    assert outcome["status"] == "retry"
    assert outcome["generated"] == "2"
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
    finally:
        connection.close()
    assert run is not None
    assert run.count == 2
    assert run.profiles == (_PROFILE,)


def test_scheduled_tick_subtracts_stock_and_live_claims_from_the_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=3)
    _seed_source(tmp_path)
    _stock(tmp_path, 1)
    _claim(tmp_path, status=uniq.RUNNING)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
    finally:
        connection.close()
    assert run is not None
    assert run.count == 1


def test_scheduled_tick_ignores_an_expired_claim_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=2)
    _seed_source(tmp_path)
    _claim(tmp_path, status=uniq.RUNNING, lease_until="2020-01-01T00:00:00+00:00")
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
        claims = uniq.list_claims(connection, _PROFILE)
    finally:
        connection.close()
    assert run is not None
    assert run.count == 2
    assert [claim.status for claim in claims] == [uniq.COMPLETED]


def test_scheduled_tick_counts_a_journaled_item_instead_of_its_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=3)
    _seed_source(tmp_path, "clip_01.mp4")
    _seed_source(tmp_path, "clip_02.mp4")
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    first = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert first["generated"] == "1"
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        connection.execute("UPDATE uniq_claims SET journaled = 0")
        connection.commit()
    finally:
        connection.close()

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
    finally:
        connection.close()
    assert run is not None
    # The crash window claim and its QC-pending item hold one slot together.
    assert run.count == 2


def test_scheduled_tick_uses_the_target_not_the_refill_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=3, refill_at=2)
    _stock(tmp_path, 2)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
    finally:
        connection.close()
    assert run is not None
    assert run.count == 1


def test_scheduled_tick_is_idle_when_stock_reaches_the_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=2)
    _stock(tmp_path, 2)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert not (tmp_path / "uniq").exists()


def test_scheduled_tick_skips_auto_with_a_zero_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=0)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert not (tmp_path / "uniq").exists()


def test_scheduled_tick_without_profiles_is_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert not (tmp_path / "uniq").exists()


def test_scheduled_tick_takes_the_first_auto_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR, "a/shorts_ru")
    make_uniq_profile(tmp_path / PROFILES_DIR, "b/shorts_ru")
    _set_step(tmp_path, profile_id="a/shorts_ru")
    _set_step(tmp_path, profile_id="b/shorts_ru")
    _seed_source(tmp_path, profile_id="a/shorts_ru")
    _seed_source(tmp_path, profile_id="b/shorts_ru")
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        result = uniq_batch.fn(scheduled_tick=True)
    finally:
        logger.remove(sink)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
    finally:
        connection.close()
    assert run is not None
    assert run.profiles == ("a/shorts_ru",)
    assert any("больше одного профиля" in message for message in messages)


def test_scheduled_tick_ignores_a_foreign_auto_row_without_the_uniq_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generation profile with a leftover auto uniq row is never selected."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL, target=2)
    add_profile(tmp_path, name="profile_2")
    _set_step(tmp_path, profile_id="dating/profile_2", mode=StepMode.AUTO, target=2)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert not (tmp_path / "uniq").exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert generator_runs.list_unfinished_runs(connection) == []
    finally:
        connection.close()


def test_scheduled_tick_does_not_hold_quota_for_a_failed_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=1)
    _seed_source(tmp_path)
    _failed_item(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    outcome = _outcome(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, outcome["run"])
        in_flight = generator_runs.count_in_flight_items(connection, _PROFILE)
    finally:
        connection.close()
    assert run is not None
    assert run.count == 1
    assert in_flight == 1
    assert outcome["generated"] == "1"


def test_scheduled_no_sources_ticks_move_the_guard_and_pause_the_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=2, max_idle_ticks=2)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    first = uniq_batch.fn(scheduled_tick=True)

    assert first == f"no_sources:{_PROFILE}"
    state = _state(tmp_path)
    assert state.idle_ticks == 1
    assert state.last_tick_at is not None
    assert _settings(tmp_path).mode is StepMode.AUTO

    second = uniq_batch.fn(scheduled_tick=True)

    assert second == f"no_sources:{_PROFILE}"
    state = _state(tmp_path)
    assert state.idle_ticks == 2
    assert state.trip_reason is not None
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"


def test_scheduled_retry_ticks_move_the_guard_and_pause_the_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=1, max_idle_ticks=2)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="failed")

    first = uniq_batch.fn(scheduled_tick=True)

    assert "status=retry" in first
    state = _state(tmp_path)
    assert state.idle_ticks == 1
    assert _settings(tmp_path).mode is StepMode.AUTO

    # The retry claim fills the target, but the next tick still resumes it.
    second = uniq_batch.fn(scheduled_tick=True)

    assert "status=retry" in second
    state = _state(tmp_path)
    assert state.idle_ticks == 2
    assert state.trip_reason is not None
    assert _settings(tmp_path).mode is StepMode.MANUAL
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claims = uniq.list_claims(connection, _PROFILE)
    finally:
        connection.close()
    assert [claim.status for claim in claims] == [uniq.RETRY]
    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"


def test_scheduled_success_records_the_successful_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, target=1)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_batch.fn(scheduled_tick=True)

    assert "status=retry" in result
    assert "generated=1" in result
    state = _state(tmp_path)
    assert state.last_tick_at is not None
    assert state.last_success_at is not None
    assert state.error_streak == 0
    assert state.idle_ticks == 0


def test_batch_reports_an_empty_source_queue_without_a_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_batch.fn(_PROFILE, 1) == f"no_sources:{_PROFILE}"
    assert not (tmp_path / "uniq").exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert generator_runs.list_unfinished_runs(connection) == []
    finally:
        connection.close()


def test_batch_preflight_pauses_an_old_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(
        monkeypatch,
        tmp_path,
        _old_cli_engine(tmp_path / "old-engine.py"),
        install=False,
    )

    result = uniq_batch.fn(_PROFILE, 1)

    assert result.startswith("preflight:")
    assert "несовместимый CLI" in result
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert _state(tmp_path).trip_reason is not None
    assert not (tmp_path / "uniq").exists()


def test_batch_preflight_pauses_a_missing_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, None)
    monkeypatch.setenv("GENERATOR_UNIQ_EXECUTABLE", str(tmp_path / "missing-engine"))

    result = uniq_batch.fn(_PROFILE, 1)

    assert result.startswith("preflight:")
    assert "недоступен" in result
    assert _settings(tmp_path).mode is StepMode.MANUAL


def test_batch_preflight_checks_the_engine_profile_not_the_cf_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(
        monkeypatch,
        tmp_path,
        _manifest_engine(tmp_path / "manifest-engine.py", ["uniq/other-v1"]),
        install=False,
    )

    result = uniq_batch.fn(_PROFILE, 1)

    assert result.startswith("preflight:")
    assert "не знает profile" in result
    assert "uniq/segment-speed-v1" in result
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert not (tmp_path / "uniq").exists()


def test_shadow_writes_only_to_its_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    result = uniq_shadow.fn(_PROFILE, 1)

    run = _outcome(result)
    assert run["status"] == "done"
    shadow_run = tmp_path / "shadow" / "ru" / _SLUG / run["run"]
    published = shadow_run / "source" / f"{_SLUG}_{run['run']}_001_uniq.mp4"
    assert published.is_file()
    assert published.with_name(published.name + ".uniq.json").is_file()
    assert not (shadow_run / "run.json").exists()
    assert list((tmp_path / CONTENT_DIR).iterdir()) == []
    assert list((tmp_path / ARCHIVE_DIR).iterdir()) == []
    assert not (tmp_path / UNIQUE_DIR / "ru" / _SLUG / BUFFER_DIR).exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert generator_runs.get_run(connection, run["run"]) is None
        assert uniq.get_uniq_cursor(connection, "ru", _PROFILE) is None
        assert uniq.list_claims(connection, _PROFILE) == []
        source_row = get_source(connection, source.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert source_row is not None and source_row.use_count == 0
    assert _settings(tmp_path).mode is StepMode.MANUAL


def test_shadow_relative_root_passes_absolute_paths_and_downloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GENERATOR_UNIQ_SHADOW_DIR", "./app_data/uniq-shadow")
    argv_path = tmp_path / "engine-argv.json"
    monkeypatch.setenv("FAKE_UNIQ_ARGV", str(argv_path))
    get_settings.cache_clear()

    result = uniq_shadow.fn(_PROFILE, 1)

    run = _outcome(result)
    assert run["status"] == "done"
    assert run["generated"] == "1"
    argv = json.loads(argv_path.read_text(encoding="utf-8"))
    assert argv[argv.index("--profile") + 1] == "uniq/segment-speed-v1"
    paths = {flag: Path(argv[argv.index(flag) + 1]) for flag in ("--input", "--output", "--result")}
    assert all(path.is_absolute() for path in paths.values())
    assert paths["--output"].is_file()
    assert paths["--result"].is_file()
    shadow_run = tmp_path / "app_data" / "uniq-shadow" / "ru" / _SLUG / run["run"]
    published = shadow_run / "source" / f"{_SLUG}_{run['run']}_001_uniq.mp4"
    assert published.is_file()
    assert published.with_name(published.name + ".uniq.json").is_file()
    assert not (shadow_run / "app_data").exists()


def test_shadow_preflight_failure_keeps_the_manual_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(
        monkeypatch,
        tmp_path,
        _old_cli_engine(tmp_path / "old-engine.py"),
        install=False,
    )

    result = uniq_shadow.fn(_PROFILE, 1)

    assert result.startswith("preflight:")
    assert not (tmp_path / "shadow").exists()
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert _state(tmp_path).trip_reason is None


def test_shadow_preflight_checks_the_engine_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(
        monkeypatch,
        tmp_path,
        _manifest_engine(tmp_path / "manifest-engine.py", ["uniq/other-v1"]),
        install=False,
    )

    result = uniq_shadow.fn(_PROFILE, 1)

    assert result.startswith("preflight:")
    assert "uniq/segment-speed-v1" in result
    assert not (tmp_path / "shadow").exists()


def test_shadow_reports_an_empty_source_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    assert uniq_shadow.fn(_PROFILE, 1) == f"no_sources:{_PROFILE}"
    assert not (tmp_path / "shadow").exists()


def test_batch_keeps_a_retryable_engine_error_for_the_next_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="failed")

    result = uniq_batch.fn(_PROFILE, 1)

    assert "status=retry" in result
    assert "generated=0" in result
    assert _settings(tmp_path).mode is StepMode.AUTO


def test_batch_pauses_on_a_permanent_engine_contract_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="permanent")

    result = uniq_batch.fn(_PROFILE, 1)

    assert result.startswith("paused:")
    assert "unknown effect" in result
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert _state(tmp_path).trip_reason is not None


def test_shadow_keeps_a_permanent_engine_error_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="permanent")

    result = uniq_shadow.fn(_PROFILE, 1)

    assert "status=failed" in result
    run = _outcome(result)
    published = (
        tmp_path
        / "shadow"
        / "ru"
        / _SLUG
        / run["run"]
        / "source"
        / f"{_SLUG}_{run['run']}_001_uniq.mp4"
    )
    assert not published.exists()
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert _state(tmp_path).trip_reason is None


def test_shadow_leaves_a_retryable_engine_error_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="failed")

    result = uniq_shadow.fn(_PROFILE, 1)

    assert "status=retry" in result
    assert _settings(tmp_path).mode is StepMode.MANUAL
    assert _state(tmp_path).trip_reason is None


def test_batch_does_not_share_the_generation_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    lock = try_acquire(lock_path(tmp_path / DB_DIR, GENERATOR_LOCK))
    assert lock is not None
    try:
        result = uniq_batch.fn(_PROFILE, 1)
    finally:
        lock.release()

    assert "status=retry" in result
    assert "generated=1" in result


def test_manual_switch_keeps_created_files_and_stops_new_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    first = _outcome(uniq_batch.fn(_PROFILE, 1))
    run_dir = tmp_path / "uniq" / "ru" / _SLUG / first["run"]
    created = [path for path in run_dir.rglob("*") if path.is_file()]
    assert created

    _set_step(tmp_path, mode=StepMode.MANUAL)

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"
    assert all(path.is_file() for path in created)
    second = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert second["status"] == "retry"


def test_batch_returns_source_busy_without_a_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    lock = try_acquire(lock_path(tmp_path / DB_DIR, SOURCE_IMPORT_LOCK))
    assert lock is not None
    try:
        assert uniq_batch.fn(_PROFILE, 1) == "source_busy"
    finally:
        lock.release()

    assert not (tmp_path / "uniq").exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert generator_runs.list_unfinished_runs(connection) == []
        assert uniq.list_claims(connection, _PROFILE) == []
        assert uniq.get_uniq_cursor(connection, "ru", _PROFILE) is None
        source_row = get_source(connection, source.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert source_row is not None and source_row.use_count == 0


def test_shadow_returns_source_busy_without_a_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    source = _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    lock = try_acquire(lock_path(tmp_path / DB_DIR, SOURCE_IMPORT_LOCK))
    assert lock is not None
    try:
        assert uniq_shadow.fn(_PROFILE, 1) == "source_busy"
    finally:
        lock.release()

    assert not (tmp_path / "shadow").exists()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert uniq.list_claims(connection, _PROFILE) == []
        source_row = get_source(connection, source.relative_to(tmp_path).as_posix())
    finally:
        connection.close()
    assert source_row is not None and source_row.use_count == 0


def test_batch_does_not_take_the_source_lock_when_uniq_is_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    own = try_acquire(lock_path(tmp_path / DB_DIR, UNIQ_LOCK))
    assert own is not None
    try:
        assert uniq_batch.fn(_PROFILE, 1) == "uniq_busy"
        source = try_acquire(lock_path(tmp_path / DB_DIR, SOURCE_IMPORT_LOCK))
        assert source is not None
        source.release()
    finally:
        own.release()


def test_shadow_does_not_take_the_source_lock_when_shadow_is_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    own = try_acquire(lock_path(tmp_path / DB_DIR, UNIQ_SHADOW_LOCK))
    assert own is not None
    try:
        assert uniq_shadow.fn(_PROFILE, 1) == "shadow_busy"
        source = try_acquire(lock_path(tmp_path / DB_DIR, SOURCE_IMPORT_LOCK))
        assert source is not None
        source.release()
    finally:
        own.release()


def test_batch_holds_the_source_lock_before_reading_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    seen = []

    def check(data_dir: Path, profiles: Any) -> list[str]:
        source = try_acquire(lock_path(data_dir / DB_DIR, SOURCE_IMPORT_LOCK))
        seen.append(source is None)
        if source is not None:
            source.release()
        return []

    monkeypatch.setattr(batch_module, "missing_sources", check)

    result = uniq_batch.fn(_PROFILE, 1)

    assert seen == [True]
    assert "status=retry" in result


class _RecoveryProvider:
    """Vast.ai account with no instances; recovery must not rent or destroy."""

    def list_instances(self) -> list[dict[str, Any]]:
        return []

    def destroy_instance(self, contract_id: str) -> bool:
        raise AssertionError(f"recovery must not destroy {contract_id}")

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        raise AssertionError(f"recovery must not inspect {contract_id}")

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        raise AssertionError("recovery must not rent")

    def create_instance(self, config: dict[str, Any]) -> str:
        raise AssertionError("recovery must not rent")


def test_recovery_does_not_resume_an_active_uniq_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    seen: list[str] = []
    original = batch_module._run_pipeline

    def slow_pipeline(journal: Any, context: Any, run_id: str) -> Any:
        seen.append(run_id)
        entered.set()
        if not release.wait(10):
            raise AssertionError("uniq pipeline was not released")
        return original(journal, context, run_id)

    monkeypatch.setattr(batch_module, "_run_pipeline", slow_pipeline)

    def run_batch() -> None:
        try:
            uniq_batch.fn(_PROFILE, 1)
        except BaseException as ex:  # pragma: no cover - reported through errors
            errors.append(ex)

    thread = threading.Thread(target=run_batch)
    thread.start()
    run_id = ""
    try:
        assert entered.wait(10)
        run_id = seen[0]
        connection = connect(tmp_path / DB_DIR / DB_FILENAME)
        try:
            row = generator_runs.get_run(connection, run_id)
            items = generator_runs.list_items(connection, run_id)
        finally:
            connection.close()
        assert row is not None
        assert row.status == "running"
        assert row.run_kind == RUN_KIND_UNIQ
        assert items == []
        run_dir = tmp_path / "uniq" / "ru" / _SLUG / run_id
        assert not (run_dir / "run.json").exists()

        assert generator_recovery.fn(provider=_RecoveryProvider()) == (
            "destroyed=0 lost=0 failed=0"
        )

        connection = connect(tmp_path / DB_DIR / DB_FILENAME)
        try:
            still_running = generator_runs.get_run(connection, run_id)
            items = generator_runs.list_items(connection, run_id)
        finally:
            connection.close()
        assert still_running is not None
        assert still_running.status == "running"
        assert items == []
        assert not (run_dir / "run.json").exists()
    finally:
        release.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert errors == []
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        finished = generator_runs.get_run(connection, run_id)
    finally:
        connection.close()
    assert finished is not None
    assert finished.status == "retry"
    assert (tmp_path / "uniq" / "ru" / _SLUG / run_id / "run.json").is_file()


def test_next_tick_supersedes_a_retry_run_and_keeps_its_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry run is terminal for itself; its claim waits for a fresh run."""
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path, mode=StepMode.MANUAL, target=0)
    _seed_source(tmp_path)
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="failed")

    first = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert first["status"] == "retry"
    run_id = first["run"]
    report_path = tmp_path / "uniq" / "ru" / _SLUG / run_id / "run.json"
    assert json.loads(report_path.read_text(encoding="utf-8"))["status"] == "retry"

    assert uniq_batch.fn(scheduled_tick=True) == "uniq_idle"

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        run = generator_runs.get_run(connection, run_id)
        items = generator_runs.list_items(connection, run_id)
        claims = uniq.list_claims(connection, _PROFILE)
    finally:
        connection.close()
    assert run is not None
    assert run.status == "failed"
    assert run.error == "retry_superseded"
    assert [item.status for item in items] == [generator_runs.RETRY]
    assert [claim.status for claim in claims] == [uniq.RETRY]
    assert json.loads(report_path.read_text(encoding="utf-8"))["status"] == "failed"

    second = _outcome(uniq_batch.fn(_PROFILE, 1))

    assert second["status"] == "retry"
    assert second["run"] != run_id


def _published_path(tmp_path: Path, run_id: str) -> Path:
    """Return the published copy path of one rendered uniq run."""
    return tmp_path / "uniq" / "ru" / _SLUG / run_id / "source" / f"{_SLUG}_{run_id}_001_uniq.mp4"


def _qc_row(data_dir: Path, source_path: str, copy_index: int) -> Any:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return uniq_qc_store.read_qc(connection, _PROFILE, source_path, copy_index)
    finally:
        connection.close()


def _attempt_rows(data_dir: Path, source_path: str, copy_index: int | None = None) -> Any:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return uniq_qc_store.list_attempts(connection, _PROFILE, source_path, copy_index)
    finally:
        connection.close()


def test_qc_stub_is_retried_and_canary_flag_accepts_not_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(
        monkeypatch,
        tmp_path,
        tmp_path / "fake-engine.py",
        content_id_scenario="stub",
    )
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))

    assert "retried=1" in _run_qc()
    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.RETRY
    assert qc.content_id_status == "not_checked"
    assert qc.content_id_reason == "content_id_engine_not_connected"
    assert _attempt_rows(tmp_path, relative, 1) == []
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, outcome["run"])[0]
        still = uniq.read_claim(connection, _PROFILE, relative, 1)
    finally:
        connection.close()
    assert item.status == generator_runs.QC_PENDING
    assert still is not None and still.status == uniq.COMPLETED

    assert _run_qc(allow_unchecked=True).startswith("qc:passed=1")
    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.PASSED
    assert qc.content_id_status == "not_checked"
    attempts = _attempt_rows(tmp_path, relative, 1)
    assert [(row.attempt, row.status) for row in attempts] == [(1, "not_checked")]
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, outcome["run"])[0]
        passed = uniq_qc_store.count_passed(
            connection,
            profile_id=_PROFILE,
            source_path=relative,
            source_sha256=hashlib.sha256(b"clip_01.mp4").hexdigest(),
        )
    finally:
        connection.close()
    assert item.status == generator_runs.TEXT_READY
    assert passed == 1


def test_qc_resolves_relative_published_path_with_separate_uniq_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        extra={"content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.5}},
    )
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    engine_cwd = tmp_path / "engine-cwd"
    engine_cwd.mkdir()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GENERATOR_UNIQ_OUTPUT_DIR", "./uniq")
    monkeypatch.setenv("GENERATOR_UNIQ_CWD", str(engine_cwd))
    monkeypatch.setenv("FAKE_CONTENT_ID_REQUIRE_FILES", "1")
    get_settings.cache_clear()

    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, relative, 1)
    finally:
        connection.close()
    assert claim is not None and claim.published_path
    assert not Path(claim.published_path).is_absolute()
    assert _published_path(tmp_path, outcome["run"]).is_file()

    assert _run_qc().startswith("qc:passed=1")
    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.PASSED
    assert qc.content_id_status == "checked"


def test_qc_content_id_failure_is_transient_retry_without_attempt_or_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(
        monkeypatch,
        tmp_path,
        tmp_path / "fake-engine.py",
        content_id_scenario="exit",
    )
    outcome = _outcome(uniq_batch.fn(_PROFILE, 1))

    assert "retried=1" in _run_qc()
    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.RETRY
    assert qc.content_id_status == "error"
    assert qc.reason and "content-id" in qc.reason
    assert _attempt_rows(tmp_path, relative, 1) == []
    assert list_incidents(settings=get_settings()) == []
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        item = generator_runs.list_items(connection, outcome["run"])[0]
        claim = uniq.read_claim(connection, _PROFILE, relative, 1)
        state = get_state(connection, _PROFILE, StepName.UNIQ_QC)
    finally:
        connection.close()
    assert item.status == generator_runs.QC_PENDING
    assert claim is not None and claim.status == uniq.COMPLETED
    assert state.tripped_at is None


def test_qc_similarity_thresholds_and_sibling_max_then_terminal_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        extra={"content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.4}},
    )
    _set_step(tmp_path)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=_PROFILE,
                step=StepName.UNIQ_QC,
                mode=StepMode.AUTO,
                target=0,
                refill_at=0,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    alerts: list[str] = []

    def send_alert(_connection: Any, text: str, now: Any) -> Any:
        alerts.append(text)
        return now

    monkeypatch.setattr(service, "_send_trip_alert", send_alert)

    monkeypatch.setenv("FAKE_CONTENT_ID_MAP", json.dumps({str(source): 0.5}))
    first = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert _run_qc().startswith("qc:passed=1")
    first_qc = _qc_row(tmp_path, relative, 1)
    assert first_qc is not None
    assert first_qc.status == uniq_qc_store.PASSED
    assert first_qc.similarity_original == 0.5
    assert first_qc.similarity_max_sibling is None
    first_published = _published_path(tmp_path, first["run"])

    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps({str(source): 0.2, str(first_published): 0.4}),
    )
    second = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert _run_qc().startswith("qc:passed=1")
    second_qc = _qc_row(tmp_path, relative, 2)
    assert second_qc is not None
    assert second_qc.status == uniq_qc_store.PASSED
    assert second_qc.similarity_original == 0.2
    assert second_qc.similarity_max_sibling == 0.4
    second_published = _published_path(tmp_path, second["run"])

    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps(
            {
                str(source): 0.2,
                str(first_published): 0.1,
                str(second_published): 0.41,
            }
        ),
    )
    third = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "retried=1" in _run_qc()
    third_qc = _qc_row(tmp_path, relative, 3)
    assert third_qc is not None
    assert third_qc.status == uniq_qc_store.RETRY
    assert third_qc.similarity_original == 0.2
    assert third_qc.similarity_max_sibling == 0.41
    assert third_qc.reason and "соседн" in third_qc.reason
    first_attempt = _attempt_rows(tmp_path, relative, 3)
    assert [
        (row.attempt, row.status, row.similarity_original, row.similarity_max_sibling)
        for row in first_attempt
    ] == [(1, "failed", 0.2, 0.41)]

    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps(
            {
                str(source): 0.51,
                str(first_published): 0.1,
                str(second_published): 0.1,
            }
        ),
    )
    second_run = _outcome(uniq_batch.fn(_PROFILE, 1))
    assert second_run["run"] != third["run"]
    assert "retried=1" in _run_qc()
    second_attempt = _attempt_rows(tmp_path, relative, 3)
    assert [(row.attempt, row.status) for row in second_attempt] == [
        (1, "failed"),
        (2, "failed"),
    ]
    assert "оригинал" in (second_attempt[1].reason or "")

    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps(
            {
                str(source): 0.9,
                str(first_published): 0.1,
                str(second_published): 0.1,
            }
        ),
    )
    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "failed=1" in _run_qc()
    third_qc = _qc_row(tmp_path, relative, 3)
    assert third_qc is not None
    assert third_qc.status == uniq_qc_store.FAILED
    assert third_qc.content_id_status == "rejected"
    attempts = _attempt_rows(tmp_path, relative, 3)
    assert [(row.attempt, row.status) for row in attempts] == [
        (1, "failed"),
        (2, "failed"),
        (3, "failed"),
    ]
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, relative, 3)
        settings = read_step_settings(connection, _PROFILE, StepName.UNIQ_QC, _CONFIG)
        state = get_state(connection, _PROFILE, StepName.UNIQ_QC)
    finally:
        connection.close()
    assert claim is not None and claim.status == uniq.FAILED
    assert settings.mode is StepMode.MANUAL
    assert state.tripped_at is not None
    assert state.trip_reason and "за 3 попыток" in state.trip_reason
    incidents = list_incidents(settings=get_settings())
    assert len(incidents) == 1
    meta = incidents[0].meta
    assert meta.error_class == "uniq_qc_failed"
    assert meta.profile_id == _PROFILE
    assert meta.metadata["source_path"] == relative
    assert meta.metadata["copy_index"] == 3
    assert meta.metadata["attempts"] == 3
    assert meta.metadata["reason"]
    assert len(alerts) == 1
    assert _PROFILE in alerts[0]
    assert "3 попыток" in alerts[0]


def test_qc_failed_attempt_write_is_atomic_with_quality_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        extra={"content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.5}},
    )
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")
    monkeypatch.setenv("FAKE_CONTENT_ID_MAP", json.dumps({str(source): 0.9}))

    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "retried=1" in _run_qc()
    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "retried=1" in _run_qc()
    _outcome(uniq_batch.fn(_PROFILE, 1))

    original = uniq_qc_store._write_attempt

    def broken(*args: Any, **kwargs: Any) -> None:
        raise DatabaseError("attempt write failed")

    monkeypatch.setattr(uniq_qc_store, "_write_attempt", broken)
    assert "retried=1" in _run_qc()

    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.RETRY
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 1)] == [
        (1, "failed"),
        (2, "failed"),
    ]
    assert list_incidents(settings=get_settings()) == []
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, relative, 1)
    finally:
        connection.close()
    assert claim is not None
    assert claim.status == uniq.COMPLETED
    assert claim.attempt == 3

    monkeypatch.setattr(uniq_qc_store, "_write_attempt", original)
    assert "failed=1" in _run_qc()
    qc = _qc_row(tmp_path, relative, 1)
    assert qc is not None
    assert qc.status == uniq_qc_store.FAILED
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 1)] == [
        (1, "failed"),
        (2, "failed"),
        (3, "failed"),
    ]
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, relative, 1)
    finally:
        connection.close()
    assert claim is not None
    assert claim.status == uniq.FAILED
    incidents = list_incidents(settings=get_settings())
    assert len(incidents) == 1
    assert incidents[0].meta.metadata["attempts"] == 3


def test_qc_quality_attempts_ignore_transient_engine_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(
        tmp_path / PROFILES_DIR,
        extra={"content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.5}},
    )
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py", scenario="failed")

    first = uniq_batch.fn(_PROFILE, 1)
    assert "status=retry" in first

    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    monkeypatch.setenv("FAKE_CONTENT_ID_MAP", json.dumps({str(source): 0.9}))

    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "retried=1" in _run_qc()
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 1)] == [
        (1, "failed"),
    ]
    assert list_incidents(settings=get_settings()) == []

    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "retried=1" in _run_qc()
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 1)] == [
        (1, "failed"),
        (2, "failed"),
    ]
    assert list_incidents(settings=get_settings()) == []

    _outcome(uniq_batch.fn(_PROFILE, 1))
    assert "failed=1" in _run_qc()
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 1)] == [
        (1, "failed"),
        (2, "failed"),
        (3, "failed"),
    ]
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, relative, 1)
    finally:
        connection.close()
    assert claim is not None
    assert claim.status == uniq.FAILED
    incidents = list_incidents(settings=get_settings())
    assert len(incidents) == 1
    assert incidents[0].meta.metadata["attempts"] == 3


def test_qc_copy_limit_rejects_fourth_copy_waiting_with_third_in_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    for _ in range(2):
        _outcome(uniq_batch.fn(_PROFILE, 1))
        assert "passed=1" in _run_qc()

    _outcome(uniq_batch.fn(_PROFILE, 1))
    _outcome(uniq_batch.fn(_PROFILE, 1))
    result = _run_qc()
    assert "passed=1" in result
    assert "failed=1" in result

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        passed = uniq_qc_store.count_passed(
            connection,
            profile_id=_PROFILE,
            source_path=relative,
            source_sha256=hashlib.sha256(b"clip_01.mp4").hexdigest(),
        )
        third_qc = uniq_qc_store.read_qc(connection, _PROFILE, relative, 3)
        fourth_qc = uniq_qc_store.read_qc(connection, _PROFILE, relative, 4)
        fourth_claim = uniq.read_claim(connection, _PROFILE, relative, 4)
    finally:
        connection.close()
    assert passed == 3
    assert third_qc is not None and third_qc.status == uniq_qc_store.PASSED
    assert fourth_qc is not None and fourth_qc.status == uniq_qc_store.FAILED
    assert fourth_qc.reason and "лимит" in fourth_qc.reason
    assert fourth_claim is not None and fourth_claim.status == uniq.FAILED
    assert list_incidents(settings=get_settings()) == []


def test_exhausted_source_closes_waiting_retry_claim_and_allows_attempt_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    for _ in range(2):
        _outcome(uniq_batch.fn(_PROFILE, 1))
        assert "passed=1" in _run_qc()

    third = _outcome(uniq_batch.fn(_PROFILE, 1))
    _outcome(uniq_batch.fn(_PROFILE, 1))
    third_published = _published_path(tmp_path, third["run"])
    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps({str(third_published): 0.9, "*": 0.1}),
    )

    result = _run_qc()
    assert "retried=1" in result
    assert "passed=1" in result
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        qc3 = uniq_qc_store.read_qc(connection, _PROFILE, relative, 3)
        qc4 = uniq_qc_store.read_qc(connection, _PROFILE, relative, 4)
        now = datetime.now(UTC)
        before_active = uniq.count_active_claims(connection, _PROFILE, now)
        before_resumable = uniq.count_resumable_claims(connection, _PROFILE, now)
    finally:
        connection.close()
    assert qc3 is not None and qc3.status == uniq_qc_store.RETRY
    assert qc4 is not None and qc4.status == uniq_qc_store.PASSED
    assert before_active == 1
    assert before_resumable == 1

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        next_claim = uniq.claim_next(
            connection,
            language="ru",
            profile_id=_PROFILE,
            owner="producer",
            now=datetime.now(UTC),
            lease_seconds=600,
            item="next_1.mp4",
            run_id="next-run",
            attempt_root=tmp_path / "uniq-work" / "attempts",
        )
        claim3 = uniq.read_claim(connection, _PROFILE, relative, 3)
        qc3 = uniq_qc_store.read_qc(connection, _PROFILE, relative, 3)
        item3 = generator_runs.list_items(connection, third["run"])[0]
        now = datetime.now(UTC)
        after_active = uniq.count_active_claims(connection, _PROFILE, now)
        after_resumable = uniq.count_resumable_claims(connection, _PROFILE, now)
    finally:
        connection.close()
    assert next_claim is None
    assert claim3 is not None and claim3.status == uniq.FAILED
    assert claim3.error and "исчерпан" in claim3.error
    assert qc3 is not None and qc3.status == uniq_qc_store.FAILED
    assert qc3.reason and "исчерпан" in qc3.reason
    assert item3.status == generator_runs.ITEM_FAILED
    assert after_active == 0
    assert after_resumable == 0
    assert [(row.attempt, row.status) for row in _attempt_rows(tmp_path, relative, 3)] == [
        (1, "failed"),
    ]
    attempt_dirs = list((tmp_path / "uniq-work" / "attempts").glob("*/attempt-1"))
    assert attempt_dirs

    deleted = uniq_retention.cleanup(
        tmp_path / DB_DIR / DB_FILENAME,
        datetime.now(UTC) + timedelta(days=8),
        work_dir=tmp_path / "uniq-work",
    )
    assert deleted >= 1
    assert _attempt_rows(tmp_path, relative, 3) == []
    assert list((tmp_path / "uniq-work" / "attempts").glob("*/attempt-1")) == []


def test_qc_copy_limit_is_checked_before_content_id_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR)
    _set_step(tmp_path)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=_PROFILE,
                step=StepName.UNIQ_QC,
                mode=StepMode.AUTO,
                target=0,
                refill_at=0,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    source = _seed_source(tmp_path)
    relative = source.relative_to(tmp_path).as_posix()
    _configure(monkeypatch, tmp_path, tmp_path / "fake-engine.py")

    for _ in range(2):
        _outcome(uniq_batch.fn(_PROFILE, 1))
        assert "passed=1" in _run_qc()

    _outcome(uniq_batch.fn(_PROFILE, 1))
    fourth = _outcome(uniq_batch.fn(_PROFILE, 1))
    fourth_published = _published_path(tmp_path, fourth["run"])
    monkeypatch.setenv(
        "FAKE_CONTENT_ID_MAP",
        json.dumps({str(fourth_published): 0.9, "*": 0.1}),
    )
    monkeypatch.setattr(uniq_qc_service, "_QUEUE_LIMIT", 1)
    assert "passed=1" in _run_qc()
    monkeypatch.setattr(uniq_qc_service, "_QUEUE_LIMIT", 50)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Content ID не должен вызываться сверх лимита копий")

    monkeypatch.setattr(uniq_qc_service, "check_content_id", forbidden)
    assert "failed=1" in _run_qc()

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        fourth_qc = uniq_qc_store.read_qc(connection, _PROFILE, relative, 4)
        fourth_claim = uniq.read_claim(connection, _PROFILE, relative, 4)
        item = generator_runs.list_items(connection, fourth["run"])[0]
        settings_row = read_step_settings(connection, _PROFILE, StepName.UNIQ_QC, _CONFIG)
        state = get_state(connection, _PROFILE, StepName.UNIQ_QC)
    finally:
        connection.close()
    assert fourth_qc is not None and fourth_qc.status == uniq_qc_store.FAILED
    assert fourth_qc.reason and "лимит" in fourth_qc.reason
    assert fourth_claim is not None and fourth_claim.status == uniq.FAILED
    assert item.status == generator_runs.ITEM_FAILED
    assert _attempt_rows(tmp_path, relative, 4) == []
    assert list_incidents(settings=get_settings()) == []
    assert settings_row.mode is StepMode.AUTO
    assert state.tripped_at is None
