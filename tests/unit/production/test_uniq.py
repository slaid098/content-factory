"""Independent uniq producer: external engine contract, claims and recovery."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.generator.helpers import make_uniq_profile
from tests.unit.production import uniq_fake

from content_factory.config.settings import GeneratorSettings, get_settings
from content_factory.constants import (
    BUFFER_DIR,
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    SOURCES_DIR,
    UNIQUE_DIR,
)
from content_factory.db import uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.sources import get_cursor, get_source, mark_missing, upsert_source
from content_factory.exceptions.generator import (
    GeneratorError,
    ProfileError,
    UniqPermanentError,
    UniqRetryableError,
)
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    LayerOutcome,
    PipelineContext,
    PipelineResult,
)
from content_factory.schemas.generator.uniq import (
    UniqError,
    UniqResult,
    UniqStatus,
    error_code,
    error_text,
    supports_schema_version,
)
from content_factory.schemas.generator.uniqueizer import SourceCandidate
from content_factory.services.generator import load_uniq_profile
from content_factory.services.generator import publish as generator_publish
from content_factory.services.production import uniq as uniq_production
from content_factory.services.production.recipe import read_recipe
from content_factory.services.production.reports import build_report
from content_factory.services.production.uniq import UniqProducer
from content_factory.services.production.uniq_engine import classify_status, sha256_file

_PROFILE = "uniq/shorts_ru"
_SLUG = "uniq_shorts_ru"
_LANGUAGE = "ru"
_RUN_ID = "20260101T000000Z"
_RUN_START = datetime(2026, 1, 1, tzinfo=UTC)
_NOW = _RUN_START.isoformat()
_LAYER = Layer("uniq", "uniq", (), ArtifactKind.VIDEO)


class _Journal:
    """Fast journal double that records the calls of the producer."""

    def __init__(self) -> None:
        self.sources: list[tuple[str, str, str]] = []
        self.frames: list[int | None] = []
        self.retries: list[tuple[str, str, str]] = []

    def downloaded(
        self,
        run_id: str,
        profile: str,
        file: str,
        source: str,
        frames: int | None = None,
        *,
        text_ready: bool = False,
    ) -> None:
        """Record one valid source and its measured frame count."""
        self.sources.append((profile, file, source))
        self.frames.append(frames)

    def qc_pending(
        self,
        run_id: str,
        profile: str,
        file: str,
        source: str,
        frames: int | None = None,
        *,
        seed: int | None = None,
        attempt: int | None = None,
    ) -> None:
        """Record one rendered source that waits for the QC gate."""
        del run_id, seed, attempt
        self.sources.append((profile, file, source))
        self.frames.append(frames)

    def retry(self, run_id: str, profile: str, file: str, error: str) -> None:
        """Record one retryable item."""
        self.retries.append((profile, file, error))


@pytest.fixture(autouse=True)
def _sqlite_backend(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep these unit tests on the local SQLite backend."""
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _measured_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every rendered fake MP4 the frame count of a real probe."""
    monkeypatch.setattr(
        uniq_production,
        "probe_media",
        lambda path, **kwargs: SimpleNamespace(frames=119),
    )


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Create the profile and return an isolated data directory."""
    make_uniq_profile(tmp_path / PROFILES_DIR, "uniq/shorts_ru")
    return tmp_path


def _engine(tmp_path: Path, scenario: str) -> Path:
    """Write the fake engine of *scenario*."""
    return uniq_fake.install(tmp_path / "fake-engine.py", scenario)


def _settings(
    tmp_path: Path,
    engine: Path,
    *,
    timeout: int = 2,
    lease_seconds: int = 3600,
) -> GeneratorSettings:
    """Build generator settings pointed at the fake engine."""
    return GeneratorSettings(
        output_dir=tmp_path / "generated",
        uniq_executable=str(engine),
        uniq_timeout=timeout,
        uniq_work_dir=tmp_path / "uniq-work",
        uniq_lease_seconds=lease_seconds,
    )


def _context(
    tmp_path: Path,
    engine: Path,
    *,
    count: int = 1,
    journal: Any = None,
    run_id: str = _RUN_ID,
    timeout: int = 2,
    lease_seconds: int = 3600,
    now: datetime = _RUN_START,
) -> PipelineContext:
    """Build one producer context."""
    return PipelineContext(
        profiles=(SimpleNamespace(name=_PROFILE),),
        count=count,
        data_dir=tmp_path,
        settings=_settings(tmp_path, engine, timeout=timeout, lease_seconds=lease_seconds),
        run_id=run_id,
        now=now,
        journal=journal,
    )


def _ensure_profile(data_dir: Path) -> None:
    """Create the test profile only when the data directory has none yet."""
    if (data_dir / PROFILES_DIR / _PROFILE / "profile.yaml").is_file():
        return
    make_uniq_profile(data_dir / PROFILES_DIR, _PROFILE)


def _seed_sources(data_dir: Path, count: int = 2) -> list[Path]:
    """Create source files and their rows in the legacy source table."""
    _ensure_profile(data_dir)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    paths: list[Path] = []
    try:
        for index in range(1, count + 1):
            name = f"clip_{index:02d}.mp4"
            path = data_dir / SOURCES_DIR / _LANGUAGE / _SLUG / name
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f"source-{name}".encode()
            path.write_bytes(content)
            upsert_source(
                connection,
                SourceCandidate(
                    path=path.relative_to(data_dir).as_posix(),
                    language=_LANGUAGE,
                    profile_id=_PROFILE,
                    sha256=hashlib.sha256(content).hexdigest(),
                    size=len(content),
                    duration=5.0,
                ),
                _NOW,
            )
            paths.append(path)
        connection.commit()
    finally:
        connection.close()
    return paths


def _produce(
    tmp_path: Path,
    engine: Path,
    *,
    count: int = 1,
    journal: Any = None,
    run_id: str = _RUN_ID,
    timeout: int = 2,
    lease_seconds: int = 3600,
    now: datetime = _RUN_START,
    producer: UniqProducer | None = None,
) -> tuple[tuple[Any, ...], PipelineContext]:
    """Plan and produce one uniq layer."""
    context = _context(
        tmp_path,
        engine,
        count=count,
        journal=journal,
        run_id=run_id,
        timeout=timeout,
        lease_seconds=lease_seconds,
        now=now,
    )
    runner = UniqProducer() if producer is None else producer
    context.planned["uniq"] = runner.plan_layer(_LAYER, context)
    return runner.produce_layer(_LAYER, (), context), context


def _db_rows(data_dir: Path) -> tuple[str | None, list[Any]]:
    """Return the uniq cursor and claims of the profile."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return (
            uniq.get_uniq_cursor(connection, _LANGUAGE, _PROFILE),
            uniq.list_claims(connection, _PROFILE),
        )
    finally:
        connection.close()


def _source_row(data_dir: Path, path: Path) -> Any:
    """Return the source row of one file."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return get_source(connection, path.relative_to(data_dir).as_posix())
    finally:
        connection.close()


def _legacy_cursor(data_dir: Path) -> str | None:
    """Return the cursor of the legacy uniqueizer namespace."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return get_cursor(connection, _LANGUAGE, _PROFILE)
    finally:
        connection.close()


def _outputs(tmp_path: Path, run_id: str = _RUN_ID) -> list[Path]:
    """Return the ready MP4 files of the profile run."""
    directory = tmp_path / "generated" / _LANGUAGE / _SLUG / run_id / "source"
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.suffix == ".mp4" and not path.name.startswith(".")
    )


def _argv(log: Path) -> list[str]:
    """Read the argv recorded by the fake engine."""
    return json.loads(log.read_text(encoding="utf-8"))


def test_success_publishes_only_after_validation_and_journal(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    log = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_UNIQ_ARGV", str(log))
    source = _seed_sources(data_dir, 1)[0]
    journal = _Journal()

    produced, _ = _produce(data_dir, _engine(tmp_path, "success"), journal=journal)

    assert produced[0].meta["status"] == "qc_pending"
    assert produced[0].meta["frames"] == 119
    output = produced[0].path
    assert output.is_file() and output.stat().st_size > 0
    assert output.parent.name == "source"
    sidecar = output.parent / f"{output.name}.uniq.json"
    assert sidecar.is_file()
    assert sha256_file(output) == produced[0].meta["output_sha256"]
    assert journal.sources == [(_PROFILE, output.name, str(output))]
    assert journal.frames == [119]
    cursor, claims = _db_rows(data_dir)
    assert cursor == source.relative_to(data_dir).as_posix()
    assert len(claims) == 1
    assert claims[0].status == uniq.COMPLETED
    assert claims[0].copy_index == 1
    assert claims[0].journaled is True
    assert _source_row(data_dir, source).use_count == 1
    assert _legacy_cursor(data_dir) is None
    argv = _argv(log)
    assert argv[:2] == ["render", "--input"]
    assert str(source) in argv
    assert argv[argv.index("--profile") + 1] == "uniq/segment-speed-v1"
    assert argv[argv.index("--copy-index") + 1] == "1"
    assert argv[argv.index("--attempt") + 1] == "1"
    assert argv[argv.index("--output") + 1].endswith("attempt-1/output.mp4")
    assert argv[argv.index("--result") + 1].endswith("attempt-1/result.json")
    assert not {
        "--seed",
        "--effects",
        "--ranges",
        "--opacity",
        "--filter-graph",
        "--title",
        "--description",
    } & set(argv)


def test_unmeasured_copy_is_retryable_and_not_published(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy without a measurable frame count never reaches the journal."""
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    monkeypatch.setattr(uniq_production, "probe_media", lambda path, **kwargs: None)
    source = _seed_sources(data_dir, 1)[0]
    journal = _Journal()

    produced, _ = _produce(data_dir, _engine(tmp_path, "success"), journal=journal)

    assert produced[0].meta["status"] == "retry"
    assert "число кадров" in str(produced[0].meta["error"])
    assert journal.sources == []
    assert _outputs(data_dir) == []
    _, claims = _db_rows(data_dir)
    assert (claims[0].copy_index, claims[0].attempt, claims[0].status) == (1, 1, uniq.RETRY)
    assert _source_row(data_dir, source).use_count == 0


def test_qc_failure_is_retryable_and_next_attempt_uses_a_new_seed(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "qc_failed")
    source = _seed_sources(data_dir, 1)[0]
    engine = _engine(tmp_path, "qc_failed")
    journal = _Journal()
    first, _ = _produce(data_dir, engine, journal=journal)
    assert first[0].meta["status"] == "retry"
    assert journal.sources == []
    cursor, claims = _db_rows(data_dir)
    assert cursor is None
    assert len(claims) == 1
    assert (claims[0].copy_index, claims[0].attempt, claims[0].status) == (1, 1, uniq.RETRY)
    assert _source_row(data_dir, source).use_count == 0
    assert _outputs(data_dir) == []

    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    second, _ = _produce(data_dir, engine, journal=journal)
    assert second[0].meta["status"] == "qc_pending"
    assert second[0].meta["seed"] == 102
    assert len(journal.sources) == 1
    _, claims = _db_rows(data_dir)
    assert (claims[0].copy_index, claims[0].attempt, claims[0].status) == (1, 2, uniq.COMPLETED)


def test_timeout_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "timeout")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "timeout"), timeout=1)
    assert produced[0].meta["status"] == "retry"
    assert "не уложился" in str(produced[0].meta["error"])
    assert _db_rows(data_dir)[1][0].status == uniq.RETRY


def test_malformed_result_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "malformed")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "malformed"))
    assert produced[0].meta["status"] == "retry"
    assert _db_rows(data_dir)[1][0].status == uniq.RETRY
    assert _outputs(data_dir) == []


def test_engine_failed_result_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "failed")
    source = _seed_sources(data_dir, 1)[0]
    journal = _Journal()
    produced, _ = _produce(data_dir, _engine(tmp_path, "failed"), journal=journal)
    assert produced[0].meta["status"] == "retry"
    assert "временный сбой ffmpeg" in str(produced[0].meta["error"])
    assert journal.sources == []
    assert journal.retries == []
    cursor, claims = _db_rows(data_dir)
    assert cursor is None
    assert len(claims) == 1
    assert (claims[0].copy_index, claims[0].attempt, claims[0].status) == (1, 1, uniq.RETRY)
    assert _source_row(data_dir, source).use_count == 0
    assert _outputs(data_dir) == []


def test_v2_completed_result_is_accepted_and_kept_raw(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_success")
    _seed_sources(data_dir, 1)

    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_success"))

    assert produced[0].meta["status"] == "qc_pending"
    assert produced[0].meta["engine_version"] == "fake-1"
    assert produced[0].meta["output_sha256"] == sha256_file(produced[0].path)
    sidecar = produced[0].path.with_name(f"{produced[0].path.name}.uniq.json")
    raw = json.loads(sidecar.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert raw["vendor"] == {"engine": "fake"}
    _, claims = _db_rows(data_dir)
    assert claims[0].status == uniq.COMPLETED
    assert json.loads(claims[0].result_json) == raw


def test_v2_failed_error_object_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_failed")
    _seed_sources(data_dir, 1)

    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_failed"))

    assert produced[0].meta["status"] == "retry"
    assert "временный сбой ffmpeg" in str(produced[0].meta["error"])
    assert _db_rows(data_dir)[1][0].status == uniq.RETRY


def test_v2_permanent_error_code_is_not_retried(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A neutral message keeps its permanent classification through the code."""
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_permanent")
    _seed_sources(data_dir, 1)

    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_permanent"))

    assert produced[0].meta["status"] == "failed"
    error = str(produced[0].meta["error"])
    assert "unknown_profile" in error
    assert "движок не знает выбранный профиль" in error
    assert _db_rows(data_dir)[1][0].status == uniq.FAILED


def test_v2_qc_failure_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_qc_failed")
    _seed_sources(data_dir, 1)

    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_qc_failed"))

    assert produced[0].meta["status"] == "retry"
    assert "QC" in str(produced[0].meta["error"])
    assert _db_rows(data_dir)[1][0].status == uniq.RETRY


def test_v2_result_is_revalidated_for_stock_publication(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_success")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_success"))
    item = SimpleNamespace(profile=_PROFILE, run_id=_RUN_ID, file=produced[0].item)

    with pytest.raises(GeneratorError, match="QC uniq"):
        generator_publish._claim_uniqueization(item, data_dir)

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, produced[0].meta["source"], 1)
        assert claim is not None and claim.result_json is not None
        due = uniq_qc.claim_due(
            connection,
            owner="test",
            now=_RUN_START,
            lease_seconds=60,
            profiles=(_PROFILE,),
        )
        assert len(due) == 1
        assert uniq_qc.pass_qc(
            connection,
            due[0],
            owner="test",
            output_sha256=claim.output_sha256 or "",
            result_sha256=hashlib.sha256(claim.result_json.encode()).hexdigest(),
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            source_path=claim.published_path or "",
            release_status="downloaded",
            frames=119,
            now=_RUN_START,
        )
    finally:
        connection.close()

    uniqueization = generator_publish._claim_uniqueization(item, data_dir)

    assert uniqueization.engine_version == "fake-1"
    assert uniqueization.recipe_version == "recipe-1"
    assert uniqueization.seed == 101
    assert uniqueization.qc == {"passed": True, "checks": {"frames": 12}}
    assert uniqueization.source_path == produced[0].meta["source"]


def test_replaced_mp4_withdraws_a_passed_qc_row(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stock gate sends changed bytes back to the QC queue."""
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "v2_success")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "v2_success"))
    item = SimpleNamespace(profile=_PROFILE, run_id=_RUN_ID, file=produced[0].item)

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.read_claim(connection, _PROFILE, produced[0].meta["source"], 1)
        assert claim is not None and claim.result_json is not None
        due = uniq_qc.claim_due(
            connection,
            owner="test",
            now=_RUN_START,
            lease_seconds=60,
            profiles=(_PROFILE,),
        )
        assert len(due) == 1
        assert uniq_qc.pass_qc(
            connection,
            due[0],
            owner="test",
            output_sha256=claim.output_sha256 or "",
            result_sha256=hashlib.sha256(claim.result_json.encode()).hexdigest(),
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            source_path=claim.published_path or "",
            release_status="downloaded",
            frames=119,
            now=_RUN_START,
        )
        published = Path(claim.published_path or "")
    finally:
        connection.close()

    published.write_bytes(b"replaced after QC")

    with pytest.raises(GeneratorError, match="MP4"):
        generator_publish._claim_uniqueization(item, data_dir)

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        qc = uniq_qc.read_qc(connection, _PROFILE, produced[0].meta["source"], 1)
    finally:
        connection.close()
    assert qc is not None and qc.status == uniq_qc.RETRY
    assert "MP4" in (qc.reason or "")


@pytest.mark.parametrize("engine_kind", ["missing", "not-executable"])
def test_unavailable_engine_is_retryable(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_kind: str,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    journal = _Journal()
    engine = tmp_path / "engine"
    if engine_kind == "not-executable":
        engine.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        engine.chmod(0o644)
    produced, _ = _produce(data_dir, engine, journal=journal)
    assert produced[0].meta["status"] == "retry"
    assert "движок uniq" in str(produced[0].meta["error"])
    assert journal.sources == []
    assert journal.retries == []
    cursor, claims = _db_rows(data_dir)
    assert cursor is None
    assert len(claims) == 1
    assert claims[0].status == uniq.RETRY
    assert _source_row(data_dir, source).use_count == 0
    assert _outputs(data_dir) == []


def test_empty_and_hash_mismatch_outputs_are_not_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for scenario in ("empty", "sha_mismatch"):
        data_dir = tmp_path / scenario
        monkeypatch.setenv("FAKE_UNIQ_SCENARIO", scenario)
        _seed_sources(data_dir, 1)
        journal = _Journal()
        produced, _ = _produce(data_dir, _engine(data_dir, scenario), journal=journal)
        assert produced[0].meta["status"] == "retry"
        assert journal.sources == []
        assert _outputs(data_dir) == []
        assert _db_rows(data_dir)[1][0].status == uniq.RETRY


def test_permanent_engine_error_is_not_retried(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "permanent")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "permanent"))
    assert produced[0].meta["status"] == "failed"
    assert "unknown effect" in str(produced[0].meta["error"])
    assert _db_rows(data_dir)[1][0].status == uniq.FAILED


def test_incompatible_schema_is_permanent(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "bad_schema")
    _seed_sources(data_dir, 1)
    produced, _ = _produce(data_dir, _engine(tmp_path, "bad_schema"))
    assert produced[0].meta["status"] == "failed"
    assert "schema_version" in str(produced[0].meta["error"])
    assert _db_rows(data_dir)[1][0].status == uniq.FAILED


def test_crash_after_output_adopts_the_valid_attempt_on_the_next_pass(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "crash_after_output")
    _seed_sources(data_dir, 1)
    engine = _engine(tmp_path, "crash_after_output")
    first, _ = _produce(data_dir, engine)
    assert first[0].meta["status"] == "retry"
    assert _db_rows(data_dir)[1][0].status == uniq.RETRY
    assert _outputs(data_dir) == []

    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    second, _ = _produce(data_dir, engine)
    assert second[0].meta["status"] == "qc_pending"
    _, claims = _db_rows(data_dir)
    assert (claims[0].attempt, claims[0].status) == (2, uniq.COMPLETED)
    assert claims[0].journaled is True
    assert _outputs(data_dir) == [second[0].path]


def test_source_disappearance_cancels_the_attempt_without_moving_the_cursor(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    source.unlink()
    produced, _ = _produce(data_dir, _engine(tmp_path, "success"))
    assert produced[0].meta["status"] == "retry"
    cursor, claims = _db_rows(data_dir)
    assert cursor is None
    assert claims[0].status == uniq.SOURCE_FAILED
    assert _source_row(data_dir, source).missing_at is not None
    assert _outputs(data_dir) == []


def test_source_hash_change_cancels_the_attempt_without_moving_the_cursor(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    source.write_bytes(b"replaced")
    produced, _ = _produce(data_dir, _engine(tmp_path, "success"))
    assert produced[0].meta["status"] == "retry"
    cursor, claims = _db_rows(data_dir)
    assert cursor is None
    assert claims[0].status == uniq.SOURCE_FAILED
    assert _source_row(data_dir, source).use_count == 0
    assert _outputs(data_dir) == []


def test_returned_source_is_claimed_again_with_the_same_content(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    content = source.read_bytes()
    source.unlink()
    first, _ = _produce(data_dir, _engine(tmp_path, "success"))
    assert first[0].meta["status"] == "retry"
    assert _db_rows(data_dir)[1][0].status == uniq.SOURCE_FAILED
    assert _source_row(data_dir, source).missing_at is not None

    source.write_bytes(content)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=source.relative_to(data_dir).as_posix(),
                language=_LANGUAGE,
                profile_id=_PROFILE,
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    second, _ = _produce(
        data_dir,
        _engine(tmp_path, "success"),
        run_id="20260101T000001Z",
    )

    assert second[0].meta["status"] == "qc_pending"
    _, claims = _db_rows(data_dir)
    assert claims[0].status == uniq.COMPLETED
    assert claims[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert _source_row(data_dir, source).use_count == 1


def test_reimported_source_version_is_claimed_again(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    source.write_bytes(b"replaced")
    first, _ = _produce(data_dir, _engine(tmp_path, "success"))
    assert first[0].meta["status"] == "retry"
    assert _db_rows(data_dir)[1][0].status == uniq.SOURCE_FAILED

    content = b"reimported-version"
    source.write_bytes(content)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=source.relative_to(data_dir).as_posix(),
                language=_LANGUAGE,
                profile_id=_PROFILE,
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    second, _ = _produce(
        data_dir,
        _engine(tmp_path, "success"),
        run_id="20260101T000001Z",
    )

    assert second[0].meta["status"] == "qc_pending"
    assert second[0].path.is_file()
    _, claims = _db_rows(data_dir)
    assert claims[0].copy_index == 1
    assert claims[0].attempt == 1
    assert claims[0].status == uniq.COMPLETED
    assert claims[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert _source_row(data_dir, source).use_count == 1


def test_new_source_version_reuses_a_completed_copy_index(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    source = _seed_sources(data_dir, 1)[0]
    engine = _engine(tmp_path, "success")
    first, _ = _produce(data_dir, engine)
    assert first[0].meta["status"] == "qc_pending"
    assert _source_row(data_dir, source).use_count == 1

    content = b"second-version"
    source.write_bytes(content)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=source.relative_to(data_dir).as_posix(),
                language=_LANGUAGE,
                profile_id=_PROFILE,
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    second, _ = _produce(
        data_dir,
        engine,
        run_id="20260101T000001Z",
    )

    assert second[0].meta["status"] == "qc_pending"
    _, claims = _db_rows(data_dir)
    assert claims[0].copy_index == 1
    assert claims[0].status == uniq.COMPLETED
    assert claims[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert _source_row(data_dir, source).use_count == 1


def test_orphan_and_legacy_buffer_files_are_not_ready_output(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    run_dir = data_dir / "generated" / _LANGUAGE / _SLUG / _RUN_ID
    orphan = run_dir / "source" / "orphan.mp4"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")
    legacy = data_dir / UNIQUE_DIR / _LANGUAGE / _SLUG / BUFFER_DIR / "clip_001.mp4"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    journal = _Journal()

    produced, _ = _produce(data_dir, _engine(tmp_path, "success"), journal=journal)

    assert produced[0].meta["status"] == "retry"
    assert journal.sources == []
    assert orphan.read_bytes() == b"orphan"
    assert legacy.read_bytes() == b"legacy"
    assert _db_rows(data_dir) == (None, [])


def test_dry_run_and_plan_do_not_touch_the_cursor_or_directories(
    tmp_path: Path,
    data_dir: Path,
) -> None:
    engine = _engine(tmp_path, "success")
    context = replace(_context(data_dir, engine), dry_run=True)
    producer = UniqProducer()
    planned = producer.plan_layer(_LAYER, context)
    assert len(planned) == 1
    assert not planned[0].path.parent.exists()
    assert _db_rows(data_dir) == (None, [])
    assert not (data_dir / "uniq-work").exists()
    assert _outputs(data_dir) == []


def test_concurrent_producers_never_share_one_logical_copy(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    _seed_sources(data_dir, 3)
    engine = _engine(tmp_path, "success")
    results: list[tuple[Any, ...]] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(_produce(data_dir, engine, count=2)[0])
        except BaseException as ex:  # pragma: no cover - reported below
            errors.append(ex)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    _, claims = _db_rows(data_dir)
    keys = [(claim.source_path, claim.copy_index) for claim in claims]
    assert len(keys) == len(set(keys))
    completed = [claim for claim in claims if claim.status == uniq.COMPLETED]
    downloaded = [
        artifact
        for artifacts in results
        for artifact in artifacts
        if artifact.meta["status"] == "qc_pending"
    ]
    assert len(completed) == len(downloaded)
    assert len({artifact.path for artifact in downloaded}) == len(downloaded)
    for artifact in downloaded:
        assert artifact.path.is_file()
        assert (artifact.path.parent / f"{artifact.path.name}.uniq.json").is_file()


def test_live_claim_is_not_stolen_when_the_run_start_is_old(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    _seed_sources(data_dir, 1)
    engine = _engine(tmp_path, "success")
    run_start = _RUN_START
    claimed_at = run_start + timedelta(hours=2)
    lease = 60
    first = UniqProducer(clock=lambda: claimed_at)
    second = UniqProducer(clock=lambda: claimed_at + timedelta(seconds=1))
    started = threading.Event()
    release = threading.Event()
    stolen = threading.Event()
    real_run_engine = uniq_production.run_engine
    first_call = True

    def blocking(*args: Any, **kwargs: Any) -> Any:
        nonlocal first_call
        if first_call:
            first_call = False
            started.set()
            assert release.wait(10)
            return real_run_engine(*args, **kwargs)
        stolen.set()
        raise UniqRetryableError("второй producer вошёл в render")

    monkeypatch.setattr(uniq_production, "run_engine", blocking)
    results: list[tuple[Any, ...]] = []
    errors: list[BaseException] = []

    def run_first() -> None:
        try:
            results.append(
                _produce(
                    data_dir,
                    engine,
                    producer=first,
                    lease_seconds=lease,
                    now=run_start,
                )[0]
            )
        except BaseException as ex:  # pragma: no cover - reported below
            errors.append(ex)

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert started.wait(10)
        _, claims = _db_rows(data_dir)
        assert len(claims) == 1
        assert claims[0].status == uniq.RUNNING
        assert datetime.fromisoformat(claims[0].lease_until) == claimed_at + timedelta(
            seconds=lease
        )

        second_artifacts, _ = _produce(
            data_dir,
            engine,
            producer=second,
            lease_seconds=lease,
            run_id="20260101T000001Z",
            now=run_start + timedelta(seconds=lease + 1),
        )
        assert second_artifacts[0].meta["status"] == "retry"
        assert not stolen.is_set()
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert errors == []
    assert results[0][0].meta["status"] == "qc_pending"
    _, claims = _db_rows(data_dir)
    assert claims[0].status == uniq.COMPLETED
    assert datetime.fromisoformat(claims[0].lease_until) == claimed_at + timedelta(seconds=lease)


def test_completed_claim_is_adoptable_only_after_journal_grace(
    tmp_path: Path,
    data_dir: Path,
) -> None:
    source = _seed_sources(data_dir, 1)[0]
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        claim = uniq.claim_next(
            connection,
            language=_LANGUAGE,
            profile_id=_PROFILE,
            owner="first",
            now=_RUN_START,
            lease_seconds=60,
            item="a.mp4",
            run_id=_RUN_ID,
            attempt_root=tmp_path / "attempts",
        )
        assert claim is not None
        assert uniq.complete_claim(
            connection,
            claim,
            output_sha256="a" * 64,
            result_json="{}",
            published_path=tmp_path / "out.mp4",
            published_result_path=tmp_path / "out.json",
            now=_RUN_START,
            lease_seconds=60,
        )
        mark_missing(connection, [source.relative_to(data_dir).as_posix()], _NOW)
        connection.commit()
        args = {
            "language": _LANGUAGE,
            "profile_id": _PROFILE,
            "owner": "second",
            "lease_seconds": 60,
            "item": "b.mp4",
            "run_id": "20260101T000001Z",
            "attempt_root": tmp_path / "attempts",
        }
        assert uniq.claim_next(connection, now=_RUN_START + timedelta(seconds=30), **args) is None
        adopted = uniq.claim_next(
            connection,
            now=_RUN_START + timedelta(seconds=61),
            **args,
        )
        assert adopted is not None
        assert adopted.copy_index == claim.copy_index
        assert adopted.status == uniq.COMPLETED
    finally:
        connection.close()


def test_second_copy_uses_the_next_copy_index(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    log = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_UNIQ_ARGV", str(log))
    _seed_sources(data_dir, 1)
    engine = _engine(tmp_path, "success")
    _produce(data_dir, engine)
    second, _ = _produce(data_dir, engine, run_id="20260101T000001Z")
    assert second[0].meta["status"] == "qc_pending"
    argv = _argv(log)
    assert argv[argv.index("--copy-index") + 1] == "2"
    assert argv[argv.index("--attempt") + 1] == "1"
    assert second[0].meta["seed"] == 201


def test_existing_destination_is_quarantined_not_overwritten(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_UNIQ_SCENARIO", "success")
    _seed_sources(data_dir, 1)
    name = f"{_SLUG}_{_RUN_ID}_001_uniq.mp4"
    destination = data_dir / "generated" / _LANGUAGE / _SLUG / _RUN_ID / "source" / name
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"foreign")
    journal = _Journal()

    produced, _ = _produce(data_dir, _engine(tmp_path, "success"), journal=journal)

    assert produced[0].meta["status"] == "qc_pending"
    assert destination.read_bytes() != b"foreign"
    quarantine = destination.parent / ".quarantine"
    assert [path.read_bytes() for path in quarantine.iterdir()] == [b"foreign"]
    assert len(journal.sources) == 1


def test_unknown_profile_is_a_permanent_error(tmp_path: Path, data_dir: Path) -> None:
    context = replace(
        _context(data_dir, _engine(tmp_path, "success")),
        profiles=(SimpleNamespace(name="missing/profile_9"),),
    )
    with pytest.raises(UniqPermanentError, match="не найден"):
        UniqProducer().plan_layer(_LAYER, context)


def test_profile_without_engine_profile_is_a_permanent_error(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR, _PROFILE, engine_profile="")
    with pytest.raises(ProfileError):
        load_uniq_profile(_PROFILE, tmp_path / PROFILES_DIR)
    with pytest.raises(UniqPermanentError, match="engine_profile"):
        uniq_production._render_copy(
            _settings(tmp_path, _engine(tmp_path, "success")),
            tmp_path / "source.mp4",
            tmp_path / "output.mp4",
            tmp_path / "result.json",
            _PROFILE,
            1,
            attempt=1,
            attempt_dir=tmp_path / "attempt",
            engine_profile="",
        )


def test_contract_keeps_unknown_fields_and_rejects_incomplete_results() -> None:
    base = {
        "schema_version": 1,
        "status": "completed",
        "engine_version": "engine-1",
        "output_sha256": "a" * 64,
        "qc": {"passed": True, "vendor": {"score": 0.9}},
        "seed": 11,
        "recipe_version": "recipe-1",
        "effects": [{"name": "grain"}],
        "params": {"crf": 18},
        "timings_ms": {"render": 10},
        "future": {"field": 1},
    }
    result = UniqResult.model_validate(base)
    assert result.status is UniqStatus.COMPLETED
    assert result.model_extra == {"future": {"field": 1}}
    with pytest.raises(ValueError, match="qc.passed"):
        UniqResult.model_validate({**base, "qc": {"passed": False}})
    with pytest.raises(ValueError, match="error"):
        UniqResult.model_validate({"schema_version": 1, "status": "failed"})
    assert UniqResult.model_validate({"schema_version": 1, "status": "qc_failed"}).status is (
        UniqStatus.QC_FAILED
    )
    v2 = UniqResult.model_validate({**base, "schema_version": 2})
    assert v2.schema_version == 2
    assert supports_schema_version(2) is True
    assert supports_schema_version("2") is True
    assert supports_schema_version(3) is False


def test_v2_error_object_normalizes_text_and_code() -> None:
    model = UniqResult.model_validate(
        {
            "schema_version": 2,
            "status": "failed",
            "error": {
                "code": "unknown_profile",
                "message": "профиль не найден",
                "retryable": False,
            },
        }
    )
    assert isinstance(model.error, UniqError)
    assert model.error.model_extra == {"retryable": False}
    assert error_text(model) == "unknown_profile: профиль не найден"
    assert error_code(model) == "unknown_profile"
    assert isinstance(classify_status(model), UniqPermanentError)

    retry = UniqResult.model_validate(
        {
            "schema_version": 2,
            "status": "failed",
            "error": {"code": "ffmpeg_transient", "message": "сбой ffmpeg"},
        }
    )
    assert isinstance(classify_status(retry), UniqRetryableError)
    with pytest.raises(ValueError, match="error"):
        UniqResult.model_validate(
            {"schema_version": 2, "status": "failed", "error": {"code": "", "message": ""}}
        )


def test_recipe_rejects_uniq_and_engine_owned_keys(tmp_path: Path) -> None:
    identity = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
    }
    with pytest.raises(ProfileError, match="независимый шаг"):
        read_recipe(
            {
                **identity,
                "production": [{"producer": "uniq", "type": "video"}],
            },
            _PROFILE,
        )
    with pytest.raises(ProfileError, match="ключи движка uniq"):
        read_recipe({**identity, "seed": 7}, _PROFILE)


def test_reports_mark_retry_non_terminal(tmp_path: Path) -> None:
    artifact = Artifact(
        item="a.mp4",
        profile=_PROFILE,
        kind=ArtifactKind.VIDEO,
        path=tmp_path / "a.mp4",
        media_type="video/mp4",
        meta={"status": "retry", "error": "нет источников"},
    )
    result = PipelineResult(
        layers=(LayerOutcome("uniq", (), (), (artifact,)),),
        artifacts=(),
        failures=(),
    )
    context = _context(tmp_path, _engine(tmp_path, "success"))
    report = build_report(SimpleNamespace(name=_PROFILE), (_LAYER,), context, result)
    assert report.items[0].status.value == "retry"
    assert report.status.value == "retry"
    assert report.totals.generated == 0
    assert report.totals.failed == 0
