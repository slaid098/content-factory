"""Read-only text report: SQL joins, tolerant parsing and pure rendering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import Connection, connect, connect_readonly
from content_factory.db.generator_texts import list_report_rows
from content_factory.schemas.generator.text_report import TextReport, TextReportRow
from content_factory.services.generator.text_report import (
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


def _row(**overrides: object) -> TextReportRow:
    """Build one report row with the default accepted-card values."""
    data: dict[str, object] = {
        "stock_stem": "stem_new",
        "title": "Новое название",
        "score": 90,
        "scores": {"hook": 9, "scene": 8},
        "failed": (),
        "writer_model": "ergo",
        "judge_model": "deepseek-v4.1-flash",
        "prompt_sha256": _PROMPT,
        "rubric_sha256": _RUBRIC,
        "created_at": _CREATED_NEW,
        "text_json": _text_json(("новый блок", "вторая строка"), ("третий блок",)),
    }
    data.update(overrides)
    return TextReportRow(**data)  # type: ignore[arg-type]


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


def _read_rows(
    db_path: Path,
    *,
    profile: str = _PROFILE,
    limit: int = 20,
) -> list[TextReportRow]:
    """Read report rows through the database door."""
    connection = connect_readonly(db_path)
    try:
        return list_report_rows(connection, profile, limit)
    finally:
        connection.close()


def test_list_report_rows_joins_titles_and_keeps_only_done_items(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    rows = _read_rows(tmp_path / DB_DIR / DB_FILENAME)
    report = build_report(_PROFILE, rows)

    assert [item.stock_stem for item in report.items] == ["stem_new", "stem_old"]
    newest = rows[0]
    assert newest.title == "Новое название"
    assert newest.score == 90
    assert newest.scores == {"hook": 9, "scene": 8}
    assert newest.failed == ()
    assert newest.writer_model == "ergo"
    assert newest.judge_model == "deepseek-v4.1-flash"
    assert newest.prompt_sha256 == _PROMPT
    assert newest.rubric_sha256 == _RUBRIC
    assert newest.created_at == _CREATED_NEW
    assert report.items[0].blocks == (("новый блок", "вторая строка"), ("третий блок",))
    assert rows[1].title == "Старое название"
    assert rows[1].failed == ("hook",)


def test_list_report_rows_sorts_by_created_at_then_stem(tmp_path: Path) -> None:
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

    rows = _read_rows(db_path)

    assert [row.stock_stem for row in rows] == ["stem_b", "stem_a"]


def test_list_report_rows_applies_the_limit(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    rows = _read_rows(tmp_path / DB_DIR / DB_FILENAME, limit=1)

    assert [row.stock_stem for row in rows] == ["stem_new"]


def test_list_report_rows_tolerates_null_score_title_and_empty_blocks(
    tmp_path: Path,
) -> None:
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

    row = _read_rows(db_path)[0]
    item = build_report(_PROFILE, [row]).items[0]

    assert row.title is None
    assert row.score is None
    assert row.scores == {}
    assert row.failed == ()
    assert row.judge_model is None
    assert row.rubric_sha256 is None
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

    rows = _read_rows(db_path)
    report = build_report(_PROFILE, rows)

    assert [row.stock_stem for row in rows] == ["stem_broken", "stem_shape"]
    broken, shape = report.items
    assert broken.scores == {}
    assert broken.failed == ()
    assert broken.blocks == ()
    assert shape.scores == {}
    assert shape.failed == ()
    assert shape.blocks == ()
    assert shape.title == "Неверная форма"


def test_empty_database_has_no_rows(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    connection.close()

    assert _read_rows(db_path) == []


def test_non_positive_limit_reads_nothing(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    assert _read_rows(tmp_path / DB_DIR / DB_FILENAME, limit=0) == []


def test_other_profile_has_no_rows(tmp_path: Path) -> None:
    _seed(tmp_path / DB_DIR / DB_FILENAME)

    assert _read_rows(tmp_path / DB_DIR / DB_FILENAME, profile="dating/profile_2") == []


def test_build_report_keeps_row_order_and_profile() -> None:
    first = _row(stock_stem="stem_a")
    second = _row(stock_stem="stem_b")

    report = build_report(_PROFILE, [second, first])

    assert report.profile == _PROFILE
    assert [item.stock_stem for item in report.items] == ["stem_b", "stem_a"]


def test_build_report_of_no_rows_is_empty() -> None:
    assert build_report(_PROFILE, []) == TextReport(profile=_PROFILE, items=())


@pytest.mark.parametrize(
    "text_json",
    [
        "{not json",
        '"просто строка"',
        '{"blocks": "нет"}',
        '{"blocks": [{"lines": "нет"}]}',
        '{"blocks": [{"lines": [1]}]}',
    ],
)
def test_build_report_tolerates_broken_text_json(text_json: str) -> None:
    item = build_report(_PROFILE, [_row(text_json=text_json)]).items[0]

    assert item.blocks == ()
    assert item.title == "Новое название"
    assert item.stock_stem == "stem_new"


def test_render_text_contains_score_title_and_blocks() -> None:
    report = build_report(_PROFILE, [_row()])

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


def test_render_text_marks_missing_values() -> None:
    report = build_report(
        _PROFILE,
        [
            _row(
                score=None,
                title=None,
                failed=(),
                judge_model=None,
                rubric_sha256=None,
                text_json=_text_json(),
            )
        ],
    )

    text = render_text(report)

    assert "—  —" in text
    assert "judge=—" in text
    assert "rubric=—" in text
    assert "failed=—" in text


def test_render_text_of_empty_report_names_the_profile() -> None:
    report = TextReport(profile=_PROFILE, items=())

    assert render_text(report) == f"нет текстов для {_PROFILE}"


def test_render_json_matches_the_contract() -> None:
    payload = json.loads(render_json(build_report(_PROFILE, [_row()])))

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


def test_list_report_rows_falls_back_to_stored_text_title(tmp_path: Path) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        _add_text(
            connection,
            run_id="run-new",
            file="new.mp4",
            stem="stem_new",
            created_at=_CREATED_NEW,
        )
        connection.execute(
            "UPDATE generator_texts SET title = ?, topic_text = ?, check_results = ? "
            "WHERE stock_stem = ?",
            ("Заголовок из текста", "Тема карточки", "{not json", "stem_new"),
        )
        connection.commit()
    finally:
        connection.close()

    row = _read_rows(db_path)[0]

    assert row.title == "Заголовок из текста"
    assert row.stock_stem == "stem_new"
