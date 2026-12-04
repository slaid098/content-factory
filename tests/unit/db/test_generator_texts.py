"""Text provenance rows: insert, round-trip and the no-overwrite rule."""

from __future__ import annotations

import json
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.generator_texts import load_text, save_text
from content_factory.schemas.generator.text import TextProvenance

_RUN_ID = "20260101T000000Z"
_PROFILE = "dating/profile_2"
_FILE = f"dating_profile_2_{_RUN_ID}_001.mp4"
_TEXT_JSON = '{\n  "blocks": [\n    {\n      "lines": [\n        "Текст"\n      ]\n    }\n  ]\n}\n'


def _provenance(**overrides: object) -> TextProvenance:
    data: dict[str, object] = {
        "run_id": _RUN_ID,
        "profile": _PROFILE,
        "file": _FILE,
        "stock_stem": "dating_profile_2_20260101T000000Z_001",
        "text_json": _TEXT_JSON,
        "writer_model": "writer-model",
        "judge_model": "judge-model",
        "prompt_sha256": "prompt-hash",
        "rubric_sha256": "rubric-hash",
        "verdict_score": 88,
        "verdict_scores": {"hook": 9, "scene": 8},
        "verdict_reasons": {"hook": "цепляет", "scene": "сцена"},
        "verdict_failed": (),
        "attempts": 2,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    data.update(overrides)
    return TextProvenance(**data)  # type: ignore[arg-type]


def test_save_text_and_load_round_trip(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        provenance = _provenance()
        save_text(connection, provenance)

        loaded = load_text(connection, _RUN_ID, _PROFILE, _FILE)
    finally:
        connection.close()

    assert loaded == provenance
    assert loaded is not None
    assert json.loads(loaded.text_json)["blocks"][0]["lines"] == ["Текст"]
    assert loaded.verdict_scores == {"hook": 9, "scene": 8}
    assert loaded.verdict_reasons == {"hook": "цепляет", "scene": "сцена"}


def test_missing_row_returns_none(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert load_text(connection, _RUN_ID, _PROFILE, _FILE) is None
    finally:
        connection.close()


def test_jade_disabled_stores_null_verdict_columns(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        provenance = _provenance(
            judge_model=None,
            rubric_sha256=None,
            verdict_score=None,
            verdict_scores={},
            verdict_reasons={},
            verdict_failed=(),
        )
        save_text(connection, provenance)
        row = connection.execute(
            "SELECT judge_model, rubric_sha256, verdict_score, verdict_scores, "
            "verdict_reasons, verdict_failed FROM generator_texts"
        ).fetchone()
        loaded = load_text(connection, _RUN_ID, _PROFILE, _FILE)
    finally:
        connection.close()

    assert row is not None
    assert row[0] is None
    assert row[1] is None
    assert row[2] is None
    assert row[3] is None
    assert row[4] is None
    assert row[5] is None
    assert loaded is not None
    assert loaded.judge_model is None
    assert loaded.rubric_sha256 is None
    assert loaded.verdict_score is None
    assert loaded.verdict_scores == {}
    assert loaded.verdict_reasons == {}
    assert loaded.verdict_failed == ()


def test_verdict_columns_are_json_documents(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        save_text(
            connection,
            _provenance(verdict_failed=("hook", "total"), attempts=4),
        )
        row = connection.execute(
            "SELECT verdict_scores, verdict_reasons, verdict_failed, attempts FROM generator_texts"
        ).fetchone()
    finally:
        connection.close()

    assert row is not None
    assert json.loads(row[0]) == {"hook": 9, "scene": 8}
    assert json.loads(row[1]) == {"hook": "цепляет", "scene": "сцена"}
    assert json.loads(row[2]) == ["hook", "total"]
    assert row[3] == 4


def test_second_save_does_not_overwrite_the_first_row(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        first = _provenance()
        save_text(connection, first)
        save_text(connection, _provenance(attempts=4, writer_model="other"))
        loaded = load_text(connection, _RUN_ID, _PROFILE, _FILE)
        count = connection.execute("SELECT COUNT(*) FROM generator_texts").fetchone()
    finally:
        connection.close()

    assert loaded == first
    assert count is not None
    assert count[0] == 1


def test_same_stock_stem_in_another_run_is_a_separate_row(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        save_text(connection, _provenance())
        save_text(
            connection,
            _provenance(
                run_id="20260102T000000Z",
                file="dating_profile_2_20260102T000000Z_001.mp4",
            ),
        )
        count = connection.execute("SELECT COUNT(*) FROM generator_texts").fetchone()
    finally:
        connection.close()

    assert count is not None
    assert count[0] == 2
