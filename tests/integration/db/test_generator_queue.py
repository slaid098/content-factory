"""Transitions and queues of generator items in the operational database."""

from __future__ import annotations

from pathlib import Path

from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.schemas.generator.journal import (
    GENERATION_PRODUCERS,
    RUN_KIND_GENERATION,
    RUN_KIND_UNIQ,
    JournalPlanItem,
)

_RUN_ID = "20260101T000000Z"
_PROFILE = "dating/profile_2"
_PROFILE_B = "dating/profile_3"
_NOW = "2026-01-01T00:00:00+00:00"
_OLD = "2025-12-31T00:00:00+00:00"
_LANE = {
    "run_kind": RUN_KIND_GENERATION,
    "producers": GENERATION_PRODUCERS,
    "profiles": (_PROFILE, _PROFILE_B),
}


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
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        assert not generator_runs.claim_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        assert generator_runs.mark_text_ready(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
        )
        assert generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        assert not generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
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
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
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
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        generator_runs.mark_text_ready(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
        )
        generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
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
        rows = generator_runs.list_by_status(connection, generator_runs.DOWNLOADED, 5, **_LANE)
        own = generator_runs.list_by_status(
            connection, generator_runs.DOWNLOADED, 1, profile=_PROFILE, **_LANE
        )
        profiles = generator_runs.list_profiles_by_status(
            connection, generator_runs.DOWNLOADED, **_LANE
        )
        empty = generator_runs.list_by_status(connection, generator_runs.DOWNLOADED, 0, **_LANE)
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
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="b.mp4",
            now=_NOW,
            **_LANE,
        )
        generator_runs.mark_text_ready(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="b.mp4",
            now=_NOW,
        )
        generator_runs.claim_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="b.mp4",
            now=_NOW,
            **_LANE,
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
            text_profiles=(_PROFILE, _PROFILE_B),
            **_LANE,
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
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        released = generator_runs.release_stale(
            connection,
            now=_NOW,
            stale_before=_OLD,
            error="захват просрочен",
            text_profiles=(_PROFILE, _PROFILE_B),
            **_LANE,
        )
        connection.commit()
    finally:
        connection.close()

    assert released == 0
    assert _rows(tmp_path)[0].status == generator_runs.TEXT_RUNNING


def _seed_lane(
    tmp_path: Path,
    run_id: str,
    items: tuple[JournalPlanItem, ...],
    *,
    run_kind: str,
) -> None:
    """Insert one run of an explicit kind with its planned items."""
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=run_id,
            profiles=tuple(dict.fromkeys(item.profile for item in items)),
            count=1,
            content_type="video",
            now=_NOW,
            run_kind=run_kind,
        )
        generator_runs.insert_plan(connection, run_id, items, _NOW)
        connection.commit()
    finally:
        connection.close()


def test_text_and_assembly_claims_never_cross_lanes(tmp_path: Path) -> None:
    _seed_lane(
        tmp_path,
        "20260101T000000Z",
        (_item("a.mp4"),),
        run_kind=RUN_KIND_GENERATION,
    )
    _seed_lane(
        tmp_path,
        "20260102T000000Z",
        (JournalPlanItem(profile=_PROFILE, file="u.mp4", producer="uniq", type="video"),),
        run_kind=RUN_KIND_UNIQ,
    )
    connection = _connect(tmp_path)
    try:
        for run_id, file in (("20260101T000000Z", "a.mp4"), ("20260102T000000Z", "u.mp4")):
            generator_runs.mark_downloaded(
                connection,
                run_id=run_id,
                profile=_PROFILE,
                file=file,
                source_path=f"/source/{file}",
                now=_NOW,
            )
        assert not generator_runs.claim_text(
            connection,
            run_id="20260102T000000Z",
            profile=_PROFILE,
            file="u.mp4",
            now=_NOW,
            run_kind=RUN_KIND_GENERATION,
            producers=GENERATION_PRODUCERS,
            profiles=(_PROFILE,),
        )
        assert not generator_runs.claim_text(
            connection,
            run_id="20260101T000000Z",
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            run_kind=RUN_KIND_UNIQ,
            producers=("uniq",),
            profiles=(_PROFILE,),
        )
        assert generator_runs.claim_text(
            connection,
            run_id="20260102T000000Z",
            profile=_PROFILE,
            file="u.mp4",
            now=_NOW,
            run_kind=RUN_KIND_UNIQ,
            producers=("uniq",),
            profiles=(_PROFILE,),
        )
        assert generator_runs.claim_text(
            connection,
            run_id="20260101T000000Z",
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            run_kind=RUN_KIND_GENERATION,
            producers=GENERATION_PRODUCERS,
            profiles=(_PROFILE,),
        )
        connection.commit()
    finally:
        connection.close()


def test_assembly_without_text_takes_downloaded_and_releases_it_back(tmp_path: Path) -> None:
    _downloaded(tmp_path)
    connection = _connect(tmp_path)
    try:
        assert not generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
            text_ready=True,
        )
        assert generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
            text_ready=False,
        )
        assert generator_runs.release_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            error="ffmpeg",
            now=_NOW,
            text_ready=False,
        )
        connection.commit()
        assert _rows(tmp_path)[0].status == generator_runs.DOWNLOADED
        assert generator_runs.claim_text(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
        )
        assert generator_runs.mark_text_ready(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
        )
        assert generator_runs.claim_assembly(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file="a.mp4",
            now=_NOW,
            **_LANE,
            text_ready=True,
        )
        connection.commit()
    finally:
        connection.close()


def test_orphan_items_are_listed_and_never_claimed(tmp_path: Path) -> None:
    _seed_lane(
        tmp_path,
        "20260102T000000Z",
        (JournalPlanItem(profile=_PROFILE, file="o.mp4", producer="vast", type="video"),),
        run_kind="legacy",
    )
    connection = _connect(tmp_path)
    try:
        generator_runs.mark_downloaded(
            connection,
            run_id="20260102T000000Z",
            profile=_PROFILE,
            file="o.mp4",
            source_path="/source/o.mp4",
            now=_NOW,
        )
        assert generator_runs.count_orphan_items(connection) == 1
        assert [row.file for row in generator_runs.list_orphan_items(connection)] == ["o.mp4"]
        row = generator_runs.list_orphan_items(connection)[0]
        assert row.run_kind == "legacy"
        assert not generator_runs.claim_text(
            connection,
            run_id=row.run_id,
            profile=row.profile,
            file=row.file,
            now=_NOW,
            **_LANE,
        )
        assert (
            generator_runs.list_by_status(connection, generator_runs.DOWNLOADED, 5, **_LANE) == []
        )
        connection.commit()
    finally:
        connection.close()


def test_release_stale_touches_only_its_lane(tmp_path: Path) -> None:
    _seed_lane(
        tmp_path,
        "20260101T000000Z",
        (_item("a.mp4"),),
        run_kind=RUN_KIND_GENERATION,
    )
    _seed_lane(
        tmp_path,
        "20260102T000000Z",
        (JournalPlanItem(profile=_PROFILE, file="u.mp4", producer="uniq", type="video"),),
        run_kind=RUN_KIND_UNIQ,
    )
    connection = _connect(tmp_path)
    try:
        for run_id, file in (("20260101T000000Z", "a.mp4"), ("20260102T000000Z", "u.mp4")):
            generator_runs.mark_downloaded(
                connection,
                run_id=run_id,
                profile=_PROFILE,
                file=file,
                source_path=f"/source/{file}",
                now=_NOW,
            )
            generator_runs.claim_text(
                connection,
                run_id=run_id,
                profile=_PROFILE,
                file=file,
                now=_NOW,
                run_kind=RUN_KIND_GENERATION if file == "a.mp4" else RUN_KIND_UNIQ,
                producers=GENERATION_PRODUCERS if file == "a.mp4" else ("uniq",),
                profiles=(_PROFILE,),
            )
        connection.execute(
            "UPDATE generator_items SET updated_at = ? WHERE status = ?",
            (_OLD, generator_runs.TEXT_RUNNING),
        )
        released = generator_runs.release_stale(
            connection,
            now=_NOW,
            stale_before=_NOW,
            error="захват просрочен",
            run_kind=RUN_KIND_GENERATION,
            producers=GENERATION_PRODUCERS,
            profiles=(_PROFILE,),
            text_profiles=(_PROFILE,),
        )
        connection.commit()
        statuses = {
            row.run_id: row.status
            for row in generator_runs.list_items(connection, "20260101T000000Z")
            + generator_runs.list_items(connection, "20260102T000000Z")
        }
    finally:
        connection.close()
    assert released == 1
    assert statuses == {
        "20260101T000000Z": generator_runs.DOWNLOADED,
        "20260102T000000Z": generator_runs.TEXT_RUNNING,
    }
