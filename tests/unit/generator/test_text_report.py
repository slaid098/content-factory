"""Read-only text report: joins, ordering, tolerant parsing and rendering."""

from __future__ import annotations

import json
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import Connection, connect
from content_factory.services.generator.text_report import (
    TextReport,
    build_report,
    render_json,
    render_text,
)

_PROFILE = "psychology/profile_9"
_CREATED_OLD = "2026-01-01T00:00:00+00:00"
_CREATED_NEW = "2026-01-02T00:00:00+00:00"
_PROMPT = "a" * 64
_RUBRIC = "b" * 64


def _text_json(*blocks: tuple[str, ...]) -> str:
    """Build the saved card document with the given blocks."""
    return json.dumps(
        {"blocks": [{"lines": list(block)} for block in blocks]},
        ensure_ascii=False,
    )


def _add_text(
    connection: Connection,
    *,
    run_id: str,
    file: str,
    stem: str,
    created_at: str,
    profile: str = _PROFILE,
    title: str | None = None,
    status: str = "done",
    score: int | None = 83,
    scores_json: str | None = '{"hook": 9}',
    failed_json: str | None = '["hook"]',
    text_json: str | None = None,
    writer_model: str = "ergo",
    judge_model: str | None = "deepseek-v4.1-flash",
    prompt_sha256: str = _PROMPT,
    rubric_sha256: str | None = _RUBRIC,
    item: bool = True,
) -> None:
    """Insert one item, text row and optional published title."""
    if item:
        connection.execute(
            """
            INSERT INTO generator_items (
                run_id, profile, file, producer, type, status, updated_at
            ) VALUES (?, ?, ?, 'vast', 'video', ?, ?)
            """,
            (run_id, profile, file, status, created_at),
        )
    connection.execute(
        """
        INSERT INTO generator_texts (
            run_id, profile, file, stock_stem, text_json, writer_model,
            judge_model, prompt_sha256, rubric_sha256, verdict_score,
            verdict_scores, verdict_reasons, verdict_failed, attempts, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, ?)
        """,
        (
            run_id,
            profile,
            file,
            stem,
            _text_json(("первая строка", "вторая строка")) if text_json is None else text_json,
            writer_model,
            judge_model,
            prompt_sha256,
            rubric_sha256,
            score,
            scores_json,
            failed_json,
            created_at,
        ),
    )
    if title is not None:
        connection.execute(
            "INSERT INTO titles (sha256, title, norm, created_at) VALUES (?, ?, ?, ?)",
            (stem, title, stem, created_at),
        )


def _seed(db_path: Path) -> None:
    """Create the schema and three publishable cards plus two filtered ones."""
    connection = connect(db_path)
    try:
        _add_text(
            connection,
            run_id="run-old",
            file="old.mp4",
            stem="stem_old",
            created_at=_CREATED_OLD,
            title="Старое название",
            score=70,
            scores_json='{"hook": 7}',
            failed_json='["hook"]',
            text_json=_text_json(("старый блок",)),
        )
        _add_text(
            connection,
            run_id="run-new",
            file="new.mp4",
            stem="stem_new",
            created_at=_CREATED_NEW,
            title="Новое название",
            score=90,
            scores_json='{"hook": 9, "scene": 8}',
            failed_json="[]",
            text_json=_text_json(("новый блок", "вторая строка"), ("третий блок",)),
        )
        _add_text(
            connection,
            run_id="run-failed",
            file="failed.mp4",
            stem="stem_failed",
            created_at="2026-01-03T00:00:00+00:00",
            title="Не дошло до стока",
            status="failed",
        )
        _add_text(
            connection,
            run_id="run-orphan",
            file="orphan.mp4",
            stem="stem_orphan",
            created_at="2026-01-04T00:00:00+00:00",
            title="Нет строки item",
            item=False,
        )
        connection.commit()
    finally:
        connection.close()


def test_report_joins_titles_and_keeps_only_done_items(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    report = build_report(tmp_path, _PROFILE, 20)

    assert [item.stock_stem for item in report.items] == ["stem_new", "stem_old"]
    newest = report.items[0]
    assert newest.title == "Новое название"
    assert newest.score == 90
    assert newest.scores == {"hook": 9, "scene": 8}
    assert newest.failed == ()
    assert newest.writer_model == "ergo"
    assert newest.judge_model == "deepseek-v4.1-flash"
    assert newest.prompt_sha256 == _PROMPT
    assert newest.rubric_sha256 == _RUBRIC
    assert newest.created_at == _CREATED_NEW
    assert newest.blocks == (("новый блок", "вторая строка"), ("третий блок",))
    assert report.items[1].title == "Старое название"
    assert report.items[1].failed == ("hook",)


def test_report_sorts_by_created_at_then_stem(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        for stem in ("stem_a", "stem_b"):
            _add_text(
                connection,
                run_id=f"run-{stem}",
                file=f"{stem}.mp4",
                stem=stem,
                created_at=_CREATED_NEW,
            )
        connection.commit()
    finally:
        connection.close()

    report = build_report(tmp_path, _PROFILE, 20)

    assert [item.stock_stem for item in report.items] == ["stem_b", "stem_a"]


def test_report_applies_the_limit(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    report = build_report(tmp_path, _PROFILE, 1)

    assert [item.stock_stem for item in report.items] == ["stem_new"]


def test_report_tolerates_null_score_title_and_empty_blocks(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        _add_text(
            connection,
            run_id="run-null",
            file="null.mp4",
            stem="stem_null",
            created_at=_CREATED_NEW,
            score=None,
            scores_json=None,
            failed_json=None,
            judge_model=None,
            rubric_sha256=None,
            text_json='{"blocks": []}',
        )
        connection.commit()
    finally:
        connection.close()

    item = build_report(tmp_path, _PROFILE, 20).items[0]

    assert item.title is None
    assert item.score is None
    assert item.scores == {}
    assert item.failed == ()
    assert item.judge_model is None
    assert item.rubric_sha256 is None
    assert item.blocks == ()


def test_broken_json_columns_do_not_hide_the_row(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        _add_text(
            connection,
            run_id="run-broken",
            file="broken.mp4",
            stem="stem_broken",
            created_at=_CREATED_NEW,
            title="Битые поля",
            scores_json="{not json",
            failed_json="[not json",
            text_json="{not json",
        )
        _add_text(
            connection,
            run_id="run-shape",
            file="shape.mp4",
            stem="stem_shape",
            created_at=_CREATED_OLD,
            title="Неверная форма",
            scores_json='{"hook": "ошибка"}',
            failed_json='"hook"',
            text_json='{"blocks": [{"lines": "ошибка"}]}',
        )
        connection.commit()
    finally:
        connection.close()

    report = build_report(tmp_path, _PROFILE, 20)

    assert [item.stock_stem for item in report.items] == ["stem_broken", "stem_shape"]
    broken, shape = report.items
    assert broken.scores == {}
    assert broken.failed == ()
    assert broken.blocks == ()
    assert shape.scores == {}
    assert shape.failed == ()
    assert shape.blocks == ()
    assert shape.title == "Неверная форма"


def test_missing_database_is_an_empty_report(tmp_path: Path) -> None:
    assert build_report(tmp_path, _PROFILE, 20) == TextReport(profile=_PROFILE, items=())


def test_empty_database_is_an_empty_report(tmp_path: Path) -> None:
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    connection.close()

    assert build_report(tmp_path, _PROFILE, 20) == TextReport(profile=_PROFILE, items=())


def test_non_positive_limit_reads_nothing(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    assert build_report(tmp_path, _PROFILE, 0).items == ()


def test_other_profile_has_no_rows(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    assert build_report(tmp_path, "dating/profile_2", 20).items == ()


def test_render_text_contains_score_title_and_blocks(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)
    report = build_report(tmp_path, _PROFILE, 1)

    text = render_text(report)

    assert _CREATED_NEW in text
    assert "90" in text
    assert "Новое название" in text
    assert "writer=ergo" in text
    assert "judge=deepseek-v4.1-flash" in text
    assert "prompt=aaaaaaaa" in text
    assert "rubric=bbbbbbbb" in text
    assert "[1] новый блок" in text
    assert "[1] вторая строка" in text
    assert "[2] третий блок" in text


def test_render_text_marks_missing_values(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        _add_text(
            connection,
            run_id="run-null",
            file="null.mp4",
            stem="stem_null",
            created_at=_CREATED_NEW,
            score=None,
            scores_json=None,
            failed_json=None,
            judge_model=None,
            rubric_sha256=None,
        )
        connection.commit()
    finally:
        connection.close()

    text = render_text(build_report(tmp_path, _PROFILE, 20))

    assert "—  —" in text
    assert "judge=—" in text
    assert "rubric=—" in text
    assert "failed=—" in text


def test_render_text_of_empty_report_names_the_profile() -> None:
    report = TextReport(profile=_PROFILE, items=())

    assert render_text(report) == f"нет текстов для {_PROFILE}"


def test_render_json_matches_the_contract(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)
    report = build_report(tmp_path, _PROFILE, 1)

    payload = json.loads(render_json(report))

    assert payload == {
        "profile": _PROFILE,
        "items": [
            {
                "stock_stem": "stem_new",
                "title": "Новое название",
                "score": 90,
                "scores": {"hook": 9, "scene": 8},
                "failed": [],
                "writer_model": "ergo",
                "judge_model": "deepseek-v4.1-flash",
                "prompt_sha256": _PROMPT,
                "rubric_sha256": _RUBRIC,
                "created_at": _CREATED_NEW,
                "blocks": [["новый блок", "вторая строка"], ["третий блок"]],
            }
        ],
    }


def test_render_json_of_empty_report_is_an_empty_document() -> None:
    report = TextReport(profile=_PROFILE, items=())

    assert json.loads(render_json(report)) == {"profile": _PROFILE, "items": []}
