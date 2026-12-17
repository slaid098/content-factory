"""One tick of the local text and assembly queues."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import (
    make_profile,
    make_uniq_profile,
    seed_text_profile,
)

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db import generator_runs, generator_texts
from content_factory.db.connection import connect
from content_factory.db.profile_text import record_title
from content_factory.db.steps import get_settings, get_state, upsert_settings
from content_factory.exceptions.generator import ProfileError, QaError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.journal import (
    GENERATION_PRODUCERS,
    RUN_KIND_GENERATION,
    RUN_KIND_UNIQ,
    JournalPlanItem,
)
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
)
from content_factory.services.generator import postprocess, queue, service
from content_factory.services.steps import service as steps_service
from content_factory.utils.run_id import profile_run_dir

_PROFILE = "dating/profile_2"
_RUN_ID = "20260101T000000Z"
_UNIQ_PROFILE = "uniq/shorts_ru"
_UNIQ_RUN = "20260102T000000Z"
_NOW = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_LANE = {
    "run_kind": RUN_KIND_GENERATION,
    "producers": GENERATION_PRODUCERS,
    "profiles": (_PROFILE,),
}


def _settings(
    step: StepName = StepName.TEXT,
    *,
    mode: StepMode = StepMode.AUTO,
    limit: int = 5,
    max_errors: int = 3,
) -> StepSettings:
    return StepSettings(
        profile_id=_PROFILE,
        step=step,
        mode=mode,
        target=20,
        refill_at=2,
        limit=limit,
        max_errors=max_errors,
        max_idle_ticks=6,
    )


def _profile(tmp_path: Path) -> Path:
    make_profile(tmp_path / PROFILES_DIR)
    return tmp_path / PROFILES_DIR


def _profile_without_legacy_text(tmp_path: Path) -> None:
    """Remove legacy text files and point profile checks and Jade at absent files."""
    root = _profile(tmp_path)
    directory = root / "dating" / "profile_2"
    (directory / "text_prompt.txt").unlink()
    path = directory / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["jade"] = {"rubric": "jade_rubric.txt"}
    data["checks"] = [
        {
            "id": "legacy",
            "kind": "llm",
            "stage": "text",
            "rubric": "text_check.md",
            "criteria": {"hook": "крючок"},
        }
    ]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def _run_dir(tmp_path: Path, file: str = "a.mp4") -> Path:
    return profile_run_dir(tmp_path / "generated", "ru", "dating_profile_2", _RUN_ID)


def _connect(tmp_path: Path) -> Connection:
    return connect(tmp_path / DB_DIR / DB_FILENAME)


def _seed(
    tmp_path: Path,
    files: tuple[str, ...] = ("a.mp4",),
    *,
    profile: str = _PROFILE,
    source: bool = True,
) -> None:
    """Insert downloaded items with real source files unless asked otherwise."""
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=(profile,),
            count=1,
            content_type="video",
            now=_NOW.isoformat(),
        )
        generator_runs.insert_plan(
            connection,
            _RUN_ID,
            tuple(
                JournalPlanItem(
                    profile=profile,
                    file=file,
                    producer="vast",
                    type="video",
                    look_id="c01",
                    seed=7,
                    frames=119,
                )
                for file in files
            ),
            _NOW.isoformat(),
        )
        for file in files:
            path = _run_dir(tmp_path, file) / "source" / file
            if source:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"video")
            generator_runs.mark_downloaded(
                connection,
                run_id=_RUN_ID,
                profile=profile,
                file=file,
                source_path=str(path),
                now=_NOW.isoformat(),
            )
        connection.commit()
    finally:
        connection.close()


def _rows(tmp_path: Path) -> list[generator_runs.GeneratorItemRow]:
    return _rows_of(tmp_path, _RUN_ID)


def _rows_of(tmp_path: Path, run_id: str) -> list[generator_runs.GeneratorItemRow]:
    connection = _connect(tmp_path)
    try:
        return generator_runs.list_items(connection, run_id)
    finally:
        connection.close()


def _text_ready(tmp_path: Path, file: str = "a.mp4") -> None:
    connection = _connect(tmp_path)
    try:
        generator_runs.claim_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=file,
            now=_NOW.isoformat(),
            **_LANE,
        )
        generator_runs.mark_text_ready(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=file,
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def _tick(
    tmp_path: Path,
    *,
    step: StepName = StepName.TEXT,
    run_kind: str = RUN_KIND_GENERATION,
    producers: str | tuple[str, ...] = GENERATION_PRODUCERS,
    scheduled: bool = True,
    handler: queue.ItemHandler | None = None,
) -> queue.TickReport:
    connection = _connect(tmp_path)
    try:
        return service.tick(
            connection,
            step=step,
            run_kind=run_kind,
            producers=producers,
            data_dir=tmp_path,
            output_dir=tmp_path / "generated",
            uniq_output_dir=tmp_path / "uniq",
            config=_CONFIG,
            now=_NOW,
            scheduled=scheduled,
            handler=handler or (lambda profile, item, run_dir: None),
        )
    finally:
        connection.close()


def _seed_uniq(tmp_path: Path, file: str = "u.mp4") -> None:
    """Insert one downloaded item of the uniq lane and its profile."""
    make_uniq_profile(tmp_path / PROFILES_DIR, text=True)
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_UNIQ_RUN,
            profiles=(_UNIQ_PROFILE,),
            count=1,
            content_type="video",
            now=_NOW.isoformat(),
            run_kind=RUN_KIND_UNIQ,
        )
        generator_runs.insert_plan(
            connection,
            _UNIQ_RUN,
            (
                JournalPlanItem(
                    profile=_UNIQ_PROFILE,
                    file=file,
                    producer="uniq",
                    type="video",
                    frames=119,
                ),
            ),
            _NOW.isoformat(),
        )
        path = (
            profile_run_dir(tmp_path / "uniq", "ru", "uniq_shorts_ru", _UNIQ_RUN) / "source" / file
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        generator_runs.mark_downloaded(
            connection,
            run_id=_UNIQ_RUN,
            profile=_UNIQ_PROFILE,
            file=file,
            source_path=str(path),
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def test_generation_tick_never_takes_uniq_rows(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    _seed_uniq(tmp_path)

    report = _tick(tmp_path)

    assert (report.claimed, report.advanced) == (1, 1)
    uniq_row = _rows_of(tmp_path, _UNIQ_RUN)[0]
    assert uniq_row.status == generator_runs.DOWNLOADED


def test_uniq_tick_never_takes_generation_rows(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    _seed_uniq(tmp_path)

    report = _tick(tmp_path, run_kind=RUN_KIND_UNIQ, producers=("uniq",))

    assert (report.claimed, report.advanced) == (1, 1)
    assert _rows(tmp_path)[0].status == generator_runs.DOWNLOADED
    uniq_row = _rows_of(tmp_path, _UNIQ_RUN)[0]
    assert uniq_row.status == generator_runs.TEXT_READY


def test_uniq_tick_output_dir_picks_the_uniq_root(tmp_path: Path) -> None:
    _seed_uniq(tmp_path)
    calls: list[Path] = []

    def handler(profile: Any, item: Any, run_dir: Path) -> None:
        del profile, item
        calls.append(run_dir)

    _tick(
        tmp_path,
        run_kind=RUN_KIND_UNIQ,
        producers=("uniq",),
        handler=handler,
    )

    assert calls == [profile_run_dir(tmp_path / "uniq", "ru", "uniq_shorts_ru", _UNIQ_RUN)]


def test_text_tick_writes_the_text_and_moves_the_item(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    calls: list[tuple[str, Path]] = []

    def handler(profile: Any, item: Any, run_dir: Path) -> None:
        del profile
        calls.append((item.file, run_dir))

    report = _tick(tmp_path, handler=handler)

    assert calls == [("a.mp4", _run_dir(tmp_path))]
    assert (report.claimed, report.advanced, report.failed) == (1, 1, 0)
    assert report.code() == "done:1"
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.TEXT_READY
    assert row.final_path is None


def test_assembly_tick_records_the_final_path(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    _text_ready(tmp_path)

    def handler(profile: Any, item: Any, run_dir: Path) -> Path:
        del profile
        return run_dir / "final" / item.file

    report = _tick(tmp_path, step=StepName.ASSEMBLY, handler=handler)

    assert (report.claimed, report.advanced, report.failed) == (1, 1, 0)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_DONE
    assert row.final_path == str(_run_dir(tmp_path) / "final" / "a.mp4")


def test_assembly_tick_of_a_text_profile_skips_downloaded_items(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path, ("a.mp4", "b.mp4"))
    _text_ready(tmp_path, "b.mp4")
    connection = _connect(tmp_path)
    try:
        upsert_settings(
            connection,
            _settings(StepName.ASSEMBLY, limit=1),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[str] = []

    def handler(profile: Any, item: Any, run_dir: Path) -> Path:
        del profile
        calls.append(item.file)
        return run_dir / "final" / item.file

    report = _tick(tmp_path, step=StepName.ASSEMBLY, handler=handler)

    assert calls == ["b.mp4"]
    assert report.code() == "done:1"
    assert {row.file: row.status for row in _rows(tmp_path)} == {
        "a.mp4": generator_runs.DOWNLOADED,
        "b.mp4": generator_runs.ITEM_DONE,
    }


def test_scheduled_tick_skips_a_manual_profile(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        upsert_settings(connection, _settings(mode=StepMode.MANUAL), _NOW.isoformat())
        connection.commit()
    finally:
        connection.close()

    def forbidden(*args: object) -> None:
        del args
        raise AssertionError("a manual profile is not processed by the schedule")

    report = _tick(tmp_path, handler=forbidden)

    assert (report.claimed, report.skipped) == (0, 1)
    assert report.code() == "disabled"
    assert _rows(tmp_path)[0].status == generator_runs.DOWNLOADED
    connection = _connect(tmp_path)
    try:
        state = get_state(connection, _PROFILE, StepName.TEXT)
    finally:
        connection.close()
    assert state.last_tick_at == _NOW.isoformat()


def test_manual_tick_processes_a_manual_profile(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        upsert_settings(connection, _settings(mode=StepMode.MANUAL), _NOW.isoformat())
        connection.commit()
    finally:
        connection.close()

    report = _tick(tmp_path, scheduled=False)

    assert (report.claimed, report.advanced, report.skipped) == (1, 1, 0)
    assert _rows(tmp_path)[0].status == generator_runs.TEXT_READY


def test_transient_failure_returns_the_item_to_the_queue(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)

    def handler(profile: Any, item: Any, run_dir: Path) -> None:
        del profile, item, run_dir
        raise QaError("модель недоступна")

    report = _tick(tmp_path, handler=handler)

    assert (report.claimed, report.advanced, report.failed) == (1, 0, 1)
    assert report.code() == "failed:1"
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.DOWNLOADED
    assert row.error == "QaError: модель недоступна"


def test_one_broken_item_does_not_stop_the_others(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path, ("a.mp4", "b.mp4"))

    def handler(profile: Any, item: Any, run_dir: Path) -> None:
        del profile, run_dir
        if item.file == "a.mp4":
            raise QaError("модель недоступна")

    report = _tick(tmp_path, handler=handler)

    assert (report.claimed, report.advanced, report.failed) == (2, 1, 1)
    assert report.code() == "partial:1/1"
    rows = {row.file: row for row in _rows(tmp_path)}
    assert rows["a.mp4"].status == generator_runs.DOWNLOADED
    assert rows["b.mp4"].status == generator_runs.TEXT_READY


def test_missing_source_fails_the_item(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path, source=False)

    report = _tick(tmp_path)

    assert (report.claimed, report.advanced, report.failed) == (1, 0, 1)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_FAILED
    assert row.error is not None
    assert "исходник не найден" in row.error


def test_downloaded_returns_a_postprocessing_item_to_the_queue(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    source = _run_dir(tmp_path) / "source" / "a.mp4"
    final = _run_dir(tmp_path) / "final" / "a.mp4"
    connection = _connect(tmp_path)
    try:
        generator_runs.mark_postprocessing(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            final_path=str(final),
            now=_NOW.isoformat(),
        )
        generator_runs.mark_downloaded(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            source_path=str(source),
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.DOWNLOADED
    assert row.source_path == str(source)


def _advance_to(connection: Connection, status: str, tmp_path: Path) -> None:
    """Move the seeded item to *status* through the real queue transitions."""
    now = _NOW.isoformat()
    if status == generator_runs.DOWNLOADED:
        return
    if status == generator_runs.ITEM_FAILED:
        generator_runs.mark_failed(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="сломалось",
            now=now,
        )
        return
    if status == generator_runs.POSTPROCESSING:
        generator_runs.mark_postprocessing(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            final_path=str(_run_dir(tmp_path) / "final" / "a.mp4"),
            now=now,
        )
        return
    generator_runs.claim_text(
        connection,
        run_id=_RUN_ID,
        profile=_PROFILE,
        file="a.mp4",
        now=now,
        **_LANE,
    )
    if status == generator_runs.TEXT_RUNNING:
        return
    generator_runs.mark_text_ready(
        connection,
        run_id=_RUN_ID,
        profile=_PROFILE,
        file="a.mp4",
        now=now,
    )
    if status == generator_runs.TEXT_READY:
        return
    generator_runs.claim_assembly(
        connection,
        run_id=_RUN_ID,
        profile=_PROFILE,
        file="a.mp4",
        now=now,
        **_LANE,
    )
    if status == generator_runs.ASSEMBLING:
        return
    generator_runs.mark_assembled(
        connection,
        run_id=_RUN_ID,
        profile=_PROFILE,
        file="a.mp4",
        final_path="/tmp/final.mp4",
        now=now,
    )


@pytest.mark.parametrize(
    "status",
    [
        generator_runs.DOWNLOADED,
        generator_runs.POSTPROCESSING,
        generator_runs.TEXT_RUNNING,
        generator_runs.TEXT_READY,
        generator_runs.ASSEMBLING,
        generator_runs.ITEM_DONE,
        generator_runs.ITEM_FAILED,
    ],
)
def test_retry_does_not_reset_a_progressed_item(tmp_path: Path, status: str) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    source = _run_dir(tmp_path) / "source" / "a.mp4"
    connection = _connect(tmp_path)
    try:
        _advance_to(connection, status, tmp_path)
        generator_runs.mark_retry(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="нет доступных источников uniq",
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    row = _rows(tmp_path)[0]
    assert row.status == status
    assert row.source_path == str(source)


def test_retry_moves_planned_and_keeps_a_retry_item_in_the_queue(tmp_path: Path) -> None:
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=(_PROFILE,),
            count=1,
            content_type="video",
            now=_NOW.isoformat(),
        )
        generator_runs.insert_plan(
            connection,
            _RUN_ID,
            (
                JournalPlanItem(
                    profile=_PROFILE,
                    file="a.mp4",
                    producer="vast",
                    type="video",
                    look_id="c01",
                    seed=7,
                    frames=119,
                ),
            ),
            _NOW.isoformat(),
        )
        generator_runs.mark_retry(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="нет доступных источников uniq",
            now=_NOW.isoformat(),
        )
        connection.commit()
        assert _rows(tmp_path)[0].status == generator_runs.RETRY

        generator_runs.mark_retry(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="движок недоступен",
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.RETRY
    assert row.error == "движок недоступен"
    assert row.source_path is None


def test_profile_error_fails_the_item(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)

    def handler(profile: Any, item: Any, run_dir: Path) -> None:
        del profile, item, run_dir
        raise ProfileError("сломанный рецепт")

    _tick(tmp_path, handler=handler)

    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_FAILED
    assert row.error == "сломанный рецепт"


def test_missing_profile_fails_its_rows(tmp_path: Path) -> None:
    _seed(tmp_path, profile="dating/missing")

    report = _tick(tmp_path)

    assert (report.claimed, report.failed) == (0, 1)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_FAILED
    assert row.error is not None
    assert "не найден или сломан" in row.error


def test_zero_limit_takes_nothing(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        upsert_settings(connection, _settings(limit=0), _NOW.isoformat())
        connection.commit()
    finally:
        connection.close()

    report = _tick(tmp_path)

    assert (report.claimed, report.advanced) == (0, 0)
    assert report.code() == "idle"
    assert _rows(tmp_path)[0].status == generator_runs.DOWNLOADED


def test_limit_takes_only_the_configured_batch(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path, ("a.mp4", "b.mp4"))
    connection = _connect(tmp_path)
    try:
        upsert_settings(connection, _settings(limit=1), _NOW.isoformat())
        connection.commit()
    finally:
        connection.close()

    report = _tick(tmp_path)

    assert (report.claimed, report.advanced) == (1, 1)
    statuses = sorted(row.status for row in _rows(tmp_path))
    assert statuses == [generator_runs.DOWNLOADED, generator_runs.TEXT_READY]


def test_stale_claims_are_released_before_listing(tmp_path: Path) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        generator_runs.claim_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now="2025-01-01T00:00:00+00:00",
            **_LANE,
        )
        connection.commit()
    finally:
        connection.close()

    report = _tick(tmp_path)

    assert report.released == 1
    assert report.advanced == 1
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.TEXT_READY


def test_guard_trips_and_skips_the_next_scheduled_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        upsert_settings(
            connection,
            _settings(max_errors=1),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setattr(steps_service, "send_critical", lambda *args, **kwargs: None)

    def failed(profile: Any, item: Any, run_dir: Path) -> None:
        del profile, item, run_dir
        raise QaError("модель недоступна")

    first = _tick(tmp_path, handler=failed)
    second = _tick(tmp_path)

    assert first.tripped == (_PROFILE,)
    assert first.code() == f"trip:{_PROFILE}"
    connection = _connect(tmp_path)
    try:
        stored = get_settings(connection, _PROFILE, StepName.TEXT, _CONFIG)
    finally:
        connection.close()
    assert stored.mode is StepMode.MANUAL
    assert (second.claimed, second.skipped) == (0, 1)
    assert second.tripped == ()
    assert second.code() == "disabled"
    assert _rows(tmp_path)[0].status == generator_runs.DOWNLOADED


def test_empty_queue_is_idle(tmp_path: Path) -> None:
    _profile(tmp_path)

    report = _tick(tmp_path)

    assert report.claimed == 0
    assert report.code() == "idle"


def test_unknown_step_is_rejected(tmp_path: Path) -> None:
    _profile(tmp_path)

    with pytest.raises(ValueError, match="не является локальной очередью"):
        _tick(tmp_path, step=StepName.GENERATION)


@pytest.mark.parametrize(
    ("report", "code"),
    [
        (queue.TickReport(StepName.TEXT, tripped=("p",)), "trip:p"),
        (queue.TickReport(StepName.TEXT, skipped=1), "disabled"),
        (queue.TickReport(StepName.TEXT, skipped=1, released=2), "idle"),
        (queue.TickReport(StepName.TEXT), "idle"),
        (queue.TickReport(StepName.TEXT, claimed=2, failed=2), "failed:2"),
        (queue.TickReport(StepName.TEXT, claimed=3, advanced=2, failed=1), "partial:2/1"),
        (queue.TickReport(StepName.TEXT, claimed=3, advanced=3), "done:3"),
    ],
)
def test_report_code(report: queue.TickReport, code: str) -> None:
    assert report.code() == code


class _QueueWriter:
    """Text client fake used by queue ticks with the real text handler."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.calls = 0
        self.prompts: list[str] = []

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del user_prompt
        self.prompts.append(system_prompt)
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        return answer


def _queue_settings() -> Any:
    return SimpleNamespace(
        model="writer-model",
        judge_model="judge-model",
        reasoning_effort="none",
        judge_reasoning_effort="high",
        output_dir=Path("/tmp/generated"),
        uniq_output_dir=Path("/tmp/uniq"),
    )


def _tick_with_text_handler(
    tmp_path: Path, answers: list[str], monkeypatch: pytest.MonkeyPatch
) -> queue.TickReport:
    writer = _QueueWriter(answers)
    monkeypatch.setattr(postprocess.texts, "TextClient", lambda *args, **kwargs: writer)
    connection = _connect(tmp_path)
    try:
        handler = postprocess.make_text_handler(
            _queue_settings(),
            connection=connection,
            record=lambda provenance: generator_texts.save_text(connection, provenance),
        )
        return service.tick(
            connection,
            step=StepName.TEXT,
            run_kind=RUN_KIND_GENERATION,
            producers=GENERATION_PRODUCERS,
            data_dir=tmp_path,
            output_dir=tmp_path / "generated",
            uniq_output_dir=tmp_path / "uniq",
            config=_CONFIG,
            now=_NOW,
            scheduled=True,
            handler=handler,
        )
    finally:
        connection.close()


def test_text_tick_uses_db_prompts_and_records_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    profile_id = seed_text_profile(tmp_path, _PROFILE, cards=(("main", "Промпт из БД."),))
    writer_answer = "<result><block>Заголовок из БД</block><block>напиши мне</block></result>"

    report = _tick_with_text_handler(tmp_path, [writer_answer], monkeypatch)

    assert (report.claimed, report.advanced, report.failed) == (1, 1, 0)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.TEXT_READY
    card = _run_dir(tmp_path) / "text" / "a.json"
    assert card.is_file()
    connection = _connect(tmp_path)
    try:
        stored = generator_texts.load_text(connection, _RUN_ID, _PROFILE, "a.mp4")
        titles = connection.execute(
            "SELECT title, source FROM profile_titles WHERE profile_id = ?",
            (profile_id,),
        ).fetchall()
    finally:
        connection.close()
    assert stored is not None
    assert stored.title == "Заголовок из БД"
    assert stored.prompt_card_id == "main"
    assert [tuple(title) for title in titles] == [("Заголовок из БД", "text")]


def test_text_tick_title_exhaustion_releases_item_to_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path)
    _seed(tmp_path)
    profile_id = seed_text_profile(tmp_path, _PROFILE)
    connection = _connect(tmp_path)
    try:
        record_title(connection, profile_id, "Повтор", "import")
    finally:
        connection.close()
    answer = "<result><block>Повтор</block><block>напиши мне</block></result>"

    report = _tick_with_text_handler(tmp_path, [answer], monkeypatch)

    assert (report.claimed, report.advanced, report.failed) == (1, 0, 1)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.DOWNLOADED
    assert row.error is not None and "TextError" in row.error


def test_text_tick_without_db_cards_fails_the_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path)
    _seed(tmp_path)

    report = _tick_with_text_handler(tmp_path, ["unused"], monkeypatch)

    assert (report.claimed, report.advanced, report.failed) == (1, 0, 1)
    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_FAILED
    assert row.error is not None and "нет текстовых карточек" in row.error


def test_text_tick_uses_db_data_without_legacy_text_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile_without_legacy_text(tmp_path)
    _seed(tmp_path)
    check = ProfileCheck(
        id="db_judge",
        kind="llm",
        enabled=True,
        stage="text",
        prompt="Рубрика из БД.",
        criteria=("hook",),
    )
    profile_id = seed_text_profile(
        tmp_path,
        _PROFILE,
        cards=(("main", "Тема: {{topic}}."),),
        checks=(check,),
        topics=("Тема из БД",),
    )
    writer_answer = "<result><block>Заголовок из БД</block><block>напиши мне</block></result>"
    judge_answer = '{"scores": {"hook": 9}, "reasons": {"hook": "ok"}}'

    report = _tick_with_text_handler(tmp_path, [writer_answer, judge_answer], monkeypatch)

    assert (report.claimed, report.advanced, report.failed) == (1, 1, 0)
    assert _rows(tmp_path)[0].status == generator_runs.TEXT_READY
    card = _run_dir(tmp_path) / "text" / "a.json"
    assert card.is_file()
    connection = _connect(tmp_path)
    try:
        stored = generator_texts.load_text(connection, _RUN_ID, _PROFILE, "a.mp4")
        titles = connection.execute(
            "SELECT title, source FROM profile_titles WHERE profile_id = ?",
            (profile_id,),
        ).fetchall()
    finally:
        connection.close()
    assert stored is not None
    assert stored.topic_text == "Тема из БД"
    assert stored.check_results[0]["check_id"] == "db_judge"
    assert [tuple(title) for title in titles] == [("Заголовок из БД", "text")]


def test_text_tick_reuses_saved_card_without_legacy_text_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile_without_legacy_text(tmp_path)
    _seed(tmp_path)
    card = _run_dir(tmp_path) / "text" / "a.json"
    card.parent.mkdir(parents=True)
    saved = '{"blocks": [{"lines": ["Сохранённый текст"]}, {"lines": ["напиши мне"]}]}'
    card.write_text(saved, encoding="utf-8")

    report = _tick_with_text_handler(
        tmp_path,
        ["<result><block>Новый</block><block>новый</block></result>"],
        monkeypatch,
    )

    assert (report.claimed, report.advanced, report.failed) == (1, 1, 0)
    assert _rows(tmp_path)[0].status == generator_runs.TEXT_READY
    assert card.read_text(encoding="utf-8") == saved
    assert not card.with_name("a.meta.json").exists()
