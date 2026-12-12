"""Transitions and queues of generator items in the operational database."""

from __future__ import annotations

from pathlib import Path

from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.schemas.generator.journal import JournalPlanItem

_RUN_ID = "20260101T000000Z"
_PROFILE = "dating/profile_2"
_PROFILE_B = "dating/profile_3"
_NOW = "2026-01-01T00:00:00+00:00"
_OLD = "2025-12-31T00:00:00+00:00"


def _connect(tmp_path: Path):
    return connect(tmp_path / "db" / "db.sqlite3")


def _item(file: str, profile: str = _PROFILE) -> JournalPlanItem:
    return JournalPlanItem(
        profile=profile,
        file=file,
        producer="vast",
        type="video",
        look_id="c01",
        seed=7,
        frames=119,
    )


def _seed(tmp_path: Path, items: tuple[JournalPlanItem, ...]) -> None:
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=tuple(dict.fromkeys(item.profile for item in items)),
            count=1,
            content_type="video",
            now=_NOW,
        )
        generator_runs.insert_plan(connection, _RUN_ID, items, _NOW)
        connection.commit()
    finally:
        connection.close()


def _rows(tmp_path: Path) -> list[generator_runs.GeneratorItemRow]:
    connection = _connect(tmp_path)
    try:
        return generator_runs.list_items(connection, _RUN_ID)
    finally:
        connection.close()


def _downloaded(tmp_path: Path, file: str = "a.mp4") -> str:
    _seed(tmp_path, (_item(file),))
    source = str(tmp_path / "source" / file)
    connection = _connect(tmp_path)
    try:
        generator_runs.mark_downloaded(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=file,
            source_path=source,
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    return source


def test_mark_downloaded_records_measured_frames_without_losing_planned_ones(
    tmp_path: Path,
) -> None:
    _seed(tmp_path, (_item("a.mp4"),))
    connection = _connect(tmp_path)
    try:
        generator_runs.mark_downloaded(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            source_path="/source/a.mp4",
            frames=42,
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    assert _rows(tmp_path)[0].frames == 42

    connection = _connect(tmp_path)
    try:
        generator_runs.mark_downloaded(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            source_path="/source/a.mp4",
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    assert _rows(tmp_path)[0].frames == 42


def test_text_and_assembly_claims_move_one_item_to_done(tmp_path: Path) -> None:
    source = _downloaded(tmp_path)
    connection = _connect(tmp_path)
    try:
        assert generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert not generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert generator_runs.mark_text_ready(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert generator_runs.claim_assembly(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert not generator_runs.claim_assembly(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert generator_runs.mark_assembled(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            final_path=str(tmp_path / "final" / "a.mp4"),
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()

    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.ITEM_DONE
    assert row.source_path == source
    assert row.final_path == str(tmp_path / "final" / "a.mp4")


def test_release_returns_items_to_their_queues_with_the_error(tmp_path: Path) -> None:
    _downloaded(tmp_path)
    connection = _connect(tmp_path)
    try:
        generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert generator_runs.release_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="модель недоступна",
            now=_NOW,
        )
        generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        generator_runs.mark_text_ready(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        generator_runs.claim_assembly(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        assert generator_runs.release_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="ffmpeg упал",
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()

    row = _rows(tmp_path)[0]
    assert row.status == generator_runs.TEXT_READY
    assert row.error == "ffmpeg упал"


def test_list_by_status_sorts_and_limits_each_profile(tmp_path: Path) -> None:
    _seed(
        tmp_path,
        (
            _item("b.mp4"),
            _item("a.mp4"),
            _item("c.mp4", profile=_PROFILE_B),
        ),
    )
    connection = _connect(tmp_path)
    try:
        for file, profile in (("b.mp4", _PROFILE), ("a.mp4", _PROFILE), ("c.mp4", _PROFILE_B)):
            generator_runs.mark_downloaded(
                connection,
                run_id=_RUN_ID,
                profile=profile,
                file=file,
                source_path=f"/source/{file}",
                now=_NOW,
            )
        connection.commit()
        rows = generator_runs.list_by_status(connection, generator_runs.DOWNLOADED, 5)
        own = generator_runs.list_by_status(
            connection, generator_runs.DOWNLOADED, 1, profile=_PROFILE
        )
        profiles = generator_runs.list_profiles_by_status(connection, generator_runs.DOWNLOADED)
        empty = generator_runs.list_by_status(connection, generator_runs.DOWNLOADED, 0)
    finally:
        connection.close()

    assert [row.file for row in rows] == ["a.mp4", "b.mp4", "c.mp4"]
    assert [row.file for row in own] == ["a.mp4"]
    assert profiles == [_PROFILE, _PROFILE_B]
    assert empty == []


def test_stale_claims_of_both_queues_are_released(tmp_path: Path) -> None:
    _seed(tmp_path, (_item("a.mp4"), _item("b.mp4")))
    connection = _connect(tmp_path)
    try:
        for file in ("a.mp4", "b.mp4"):
            generator_runs.mark_downloaded(
                connection,
                run_id=_RUN_ID,
                profile=_PROFILE,
                file=file,
                source_path=f"/source/{file}",
                now=_NOW,
            )
        generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="b.mp4", now=_NOW
        )
        generator_runs.mark_text_ready(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="b.mp4", now=_NOW
        )
        generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        generator_runs.claim_assembly(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="b.mp4", now=_NOW
        )
        connection.execute(
            "UPDATE generator_items SET updated_at = ? WHERE status IN (?, ?)",
            (_OLD, generator_runs.TEXT_RUNNING, generator_runs.ASSEMBLING),
        )
        released = generator_runs.release_stale(
            connection,
            now=_NOW,
            stale_before=_NOW,
            error="захват просрочен",
        )
        connection.commit()
    finally:
        connection.close()

    rows = {row.file: row for row in _rows(tmp_path)}
    assert released == 2
    assert rows["a.mp4"].status == generator_runs.DOWNLOADED
    assert rows["b.mp4"].status == generator_runs.TEXT_READY
    assert rows["a.mp4"].error == "захват просрочен"
    assert rows["b.mp4"].error == "захват просрочен"


def test_fresh_claim_is_not_released(tmp_path: Path) -> None:
    _downloaded(tmp_path)
    connection = _connect(tmp_path)
    try:
        generator_runs.claim_text(
            connection, run_id=_RUN_ID, profile=_PROFILE, file="a.mp4", now=_NOW
        )
        released = generator_runs.release_stale(
            connection,
            now=_NOW,
            stale_before=_OLD,
            error="захват просрочен",
        )
        connection.commit()
    finally:
        connection.close()

    assert released == 0
    assert _rows(tmp_path)[0].status == generator_runs.TEXT_RUNNING
