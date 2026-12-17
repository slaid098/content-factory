"""Storage of profile prompts, checks, topics, titles and text settings."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.profile_text import (
    CheckRecord,
    add_topic,
    get_prompt,
    get_text_settings,
    list_checks,
    list_prompt_versions,
    list_prompts,
    list_topics,
    pick_topic,
    recent_titles,
    record_title,
    title_key,
    upsert_check,
    upsert_prompt,
    upsert_text_settings,
    upsert_topics,
)
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.checks import ProfileCheck

_PROFILE = "profile_9"
_NOW = "2026-12-01T10:00:00+00:00"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    """Open a migrated SQLite database for one test."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        yield connection
    finally:
        connection.close()


def _check(
    check_id: str,
    *,
    position: int = 0,
    stage: str = "text",
    enabled: bool = True,
    **values: object,
) -> ProfileCheck:
    """Build a declarative LLM check with sensible defaults."""
    data: dict[str, object] = {
        "id": check_id,
        "kind": "llm",
        "enabled": enabled,
        "stage": stage,
        "model": "deepseek-v4.1-flash",
        "reasoning_effort": "high",
        "prompt": f"rubric {check_id}",
        "questions": {f"{check_id}_question": "вопрос"},
        "rubric": f"rubric {check_id}",
        "criteria": ("hook", "voice"),
        "criteria_prompts": {"hook": "крючок"},
        "floors": {"hook": 6, "voice": 5},
        "pass_score": 80,
        "thresholds": {"min_length": 0.5},
        "params": {"temperature": 0},
        "attempts": 2,
        "timeout_seconds": 12.5,
    }
    data.update(values)
    return ProfileCheck(**data)  # type: ignore[arg-type]


def test_prompt_versions_append_only_and_skip_unchanged(connection: Connection) -> None:
    first = upsert_prompt(
        connection,
        _PROFILE,
        "text",
        "main",
        "тело v1",
        title="Заголовок",
        description="Описание",
        position=1,
        now="2026-12-01T10:00:00+00:00",
    )
    assert first.body == "тело v1"
    assert first.position == 1
    assert first.enabled is True
    versions = list_prompt_versions(connection, first.id)
    assert [(item.version, item.title, item.description, item.body) for item in versions] == [
        (1, "Заголовок", "Описание", "тело v1"),
    ]

    changed = upsert_prompt(
        connection,
        _PROFILE,
        "text",
        "main",
        "тело v2",
        title="Заголовок",
        description="Описание",
        position=1,
        now="2026-12-01T10:01:00+00:00",
    )
    assert changed.id == first.id
    versions = list_prompt_versions(connection, first.id)
    assert [(item.version, item.body) for item in versions] == [(1, "тело v1"), (2, "тело v2")]
    assert versions[0].created_at == "2026-12-01T10:00:00+00:00"
    assert versions[1].created_at == "2026-12-01T10:01:00+00:00"

    title_changed = upsert_prompt(
        connection,
        _PROFILE,
        "text",
        "main",
        "тело v2",
        title="Другой заголовок",
        description="Описание",
        position=1,
        now="2026-12-01T10:02:00+00:00",
    )
    assert title_changed.title == "Другой заголовок"
    versions = list_prompt_versions(connection, first.id)
    assert [(item.version, item.title) for item in versions] == [
        (1, "Заголовок"),
        (2, "Заголовок"),
        (3, "Другой заголовок"),
    ]

    unchanged = upsert_prompt(
        connection,
        _PROFILE,
        "text",
        "main",
        "тело v2",
        title="Другой заголовок",
        description="Описание",
        position=1,
        now="2026-12-01T10:03:00+00:00",
    )
    assert unchanged.id == first.id
    assert len(list_prompt_versions(connection, first.id)) == 3

    moved = upsert_prompt(
        connection,
        _PROFILE,
        "text",
        "main",
        "тело v2",
        title="Другой заголовок",
        description="Описание",
        position=4,
        now="2026-12-01T10:04:00+00:00",
    )
    assert moved.position == 4
    assert len(list_prompt_versions(connection, first.id)) == 3


def test_list_prompts_orders_filters_and_reads_one(connection: Connection) -> None:
    upsert_prompt(connection, _PROFILE, "text", "b", "B", position=0)
    upsert_prompt(connection, _PROFILE, "text", "a", "A", position=0)
    upsert_prompt(connection, _PROFILE, "text", "c", "C", position=1)
    upsert_prompt(connection, _PROFILE, "text", "hidden", "H", position=2, enabled=False)
    upsert_prompt(connection, _PROFILE, "video", "main", "V", position=0)
    upsert_prompt(connection, "profile_1", "text", "main", "Other", position=0)

    assert [item.card_id for item in list_prompts(connection, _PROFILE, role="text")] == [
        "a",
        "b",
        "c",
    ]
    assert [item.card_id for item in list_prompts(connection, _PROFILE)] == [
        "a",
        "b",
        "main",
        "c",
    ]
    assert [item.card_id for item in list_prompts(connection, _PROFILE, enabled_only=False)] == [
        "a",
        "b",
        "main",
        "c",
        "hidden",
    ]
    assert [item.card_id for item in list_prompts(connection, _PROFILE, role="video")] == ["main"]
    assert get_prompt(connection, _PROFILE, "text", "a") is not None
    assert get_prompt(connection, _PROFILE, "text", "missing") is None


def test_checks_serialize_json_fields_and_filter_by_stage_and_enabled(
    connection: Connection,
) -> None:
    logic = upsert_check(connection, _PROFILE, _check("logic", position=1), position=1)
    assert isinstance(logic, CheckRecord)
    assert logic.id == logic.check_id == "logic"
    jade = upsert_check(connection, _PROFILE, _check("jade", position=0), position=0)
    qc = upsert_check(
        connection,
        _PROFILE,
        _check("mp4", stage="qc", position=0),
        position=0,
    )
    upsert_check(
        connection,
        _PROFILE,
        _check("disabled", position=0, enabled=False),
        position=0,
    )

    raw = connection.execute(
        "SELECT questions, rubric, criteria, criteria_prompts, floors, thresholds, params, "
        "reasoning_effort FROM profile_checks WHERE profile_id = ? AND check_id = ?",
        (_PROFILE, "jade"),
    ).fetchone()
    assert raw is not None
    assert isinstance(raw["questions"], str)
    assert json.loads(raw["questions"]) == {"jade_question": "вопрос"}
    assert raw["rubric"] == "rubric jade"
    assert isinstance(raw["criteria"], str)
    assert json.loads(raw["criteria"]) == ["hook", "voice"]
    assert json.loads(raw["criteria_prompts"]) == {"hook": "крючок"}
    assert json.loads(raw["floors"]) == {"hook": 6, "voice": 5}
    assert json.loads(raw["thresholds"]) == {"min_length": 0.5}
    assert json.loads(raw["params"]) == {"temperature": 0}
    assert raw["reasoning_effort"] == "high"
    assert jade.prompt == "rubric jade"
    assert jade.pass_score == 80
    assert jade.attempts == 2
    assert jade.timeout_seconds == 12.5

    text_checks = list_checks(connection, _PROFILE, stage="text")
    assert [item.check_id for item in text_checks] == ["jade", "logic"]
    assert [item.position for item in text_checks] == [0, 1]
    assert list_checks(connection, _PROFILE, stage="qc") == [qc]
    all_checks = list_checks(connection, _PROFILE, enabled_only=False)
    assert [item.check_id for item in all_checks] == ["disabled", "jade", "mp4", "logic"]
    assert text_checks[0].questions == {"jade_question": "вопрос"}
    assert text_checks[0].rubric == "rubric jade"
    assert text_checks[0].criteria == ("hook", "voice")
    assert text_checks[0].criteria_prompts == {"hook": "крючок"}
    assert text_checks[0].floors == {"hook": 6, "voice": 5}
    assert text_checks[0].thresholds == {"min_length": 0.5}
    assert text_checks[0].params == {"temperature": 0}

    updated = upsert_check(
        connection,
        _PROFILE,
        _check("jade", position=0, pass_score=90, reasoning_effort="low"),
        position=0,
    )
    assert updated.pass_score == 90
    assert updated.reasoning_effort == "low"
    assert len(list_checks(connection, _PROFILE, stage="text")) == 2

    with pytest.raises(ValueError, match="reasoning_effort"):
        upsert_check(connection, _PROFILE, _check("bad", reasoning_effort="medium"))
    with pytest.raises(ValueError, match="pass_score"):
        upsert_check(connection, _PROFILE, _check("bad", pass_score=101))


def test_text_settings_defaults_and_upsert(connection: Connection) -> None:
    defaults = get_text_settings(connection, _PROFILE)
    assert defaults.profile_id == _PROFILE
    assert defaults.writer_model is None
    assert defaults.writer_reasoning_effort is None
    assert defaults.topic_window == 50
    assert defaults.title_window == 50
    assert defaults.updated_at is None

    stored = upsert_text_settings(
        connection,
        _PROFILE,
        writer_model="ergo",
        writer_reasoning_effort="none",
        topic_window=3,
        title_window=2,
        now=_NOW,
    )
    assert stored.writer_model == "ergo"
    assert stored.writer_reasoning_effort == "none"
    assert stored.topic_window == 3
    assert stored.title_window == 2
    assert stored.updated_at == _NOW

    assert get_text_settings(connection, _PROFILE) == stored
    other = get_text_settings(connection, "profile_1")
    assert other.writer_model is None
    assert other.topic_window == 50


def test_topics_are_idempotent_and_keep_usage_history(connection: Connection) -> None:
    assert list_topics(connection, _PROFILE) == []
    assert add_topic(connection, _PROFILE, "тема 1", now=_NOW) is True
    assert add_topic(connection, _PROFILE, "тема 1", now=_NOW) is False
    assert add_topic(connection, _PROFILE, "спящая", active=False, now=_NOW) is True

    inserted = upsert_topics(connection, _PROFILE, ["тема 1", "тема 2", "тема 2", "тема 3"])
    assert inserted == 2
    topics = list_topics(connection, _PROFILE)
    assert [item.text for item in topics] == ["тема 1", "тема 2", "тема 3"]
    assert all(item.active for item in topics)
    assert [item.text for item in list_topics(connection, _PROFILE, active_only=False)] == [
        "тема 1",
        "спящая",
        "тема 2",
        "тема 3",
    ]

    picked = pick_topic(connection, _PROFILE, now="2026-12-01T11:00:00+00:00")
    assert picked is not None
    assert picked.text == "тема 1"
    assert picked.use_count == 1
    assert picked.last_used_at == "2026-12-01T11:00:00+00:00"

    assert upsert_topics(connection, _PROFILE, ["тема 1", "тема 2"]) == 0
    kept = {item.text: item for item in list_topics(connection, _PROFILE)}
    assert kept["тема 1"].last_used_at == "2026-12-01T11:00:00+00:00"
    assert kept["тема 1"].use_count == 1
    assert kept["тема 2"].last_used_at is None
    assert kept["тема 2"].use_count == 0


def test_pick_topic_antirepeat_window_and_exhaustion(connection: Connection) -> None:
    upsert_topics(connection, _PROFILE, ["t1", "t2", "t3"])
    upsert_text_settings(connection, _PROFILE, topic_window=2, title_window=2)

    picked = [
        pick_topic(connection, _PROFILE, now=f"2026-12-0{day}T10:00:00+00:00")
        for day in range(1, 6)
    ]
    assert [item.text if item is not None else None for item in picked] == [
        "t1",
        "t2",
        "t3",
        "t1",
        "t2",
    ]
    assert [item.use_count if item is not None else None for item in picked] == [1, 1, 1, 2, 2]
    assert picked[3] is not None
    assert picked[3].last_used_at == "2026-12-04T10:00:00+00:00"

    stored = {item.text: item for item in list_topics(connection, _PROFILE)}
    assert stored["t1"].use_count == 2
    assert stored["t2"].use_count == 2
    assert stored["t3"].use_count == 1
    assert stored["t3"].last_used_at == "2026-12-03T10:00:00+00:00"

    upsert_topics(connection, "profile_1", ["a", "b"])
    upsert_text_settings(connection, "profile_1", topic_window=5, title_window=5)
    repeat = [
        pick_topic(connection, "profile_1", now=f"2026-12-0{day}T10:00:00+00:00")
        for day in range(1, 4)
    ]
    assert [item.text if item is not None else None for item in repeat] == ["a", "b", "a"]
    assert repeat[2] is not None
    assert repeat[2].use_count == 2

    add_topic(connection, "profile_2", "only", active=False)
    assert pick_topic(connection, "profile_2") is None
    assert pick_topic(connection, "profile_3") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Он ревнует — значит любит", "он ревнует значит любит"),
        ("он ревнует значит любит", "он ревнует значит любит"),
        ("  Привет   мир!!!  ", "привет мир"),
        ("За что ты извиняешься?", "за что ты извиняешься"),
        ("Ёжик в тумане...", "ежик в тумане"),
        ("Что-то новое", "что то новое"),
    ],
)
def test_title_key_normalizes_case_spaces_and_punctuation(raw: str, expected: str) -> None:
    assert title_key(raw) == expected


@pytest.mark.parametrize("raw", ["", "  ", "!!! --- ..."])
def test_title_key_rejects_empty_result(raw: str) -> None:
    with pytest.raises(ValueError, match="заголовок"):
        title_key(raw)


def test_recent_titles_uses_window_and_deduplicates(connection: Connection) -> None:
    upsert_text_settings(connection, _PROFILE, title_window=2)
    assert recent_titles(connection, _PROFILE) == []

    assert record_title(
        connection,
        _PROFILE,
        "Первый заголовок",
        "import",
        now="2026-12-01T10:00:00+00:00",
    )
    assert record_title(
        connection,
        _PROFILE,
        "Второй заголовок!",
        "import",
        now="2026-12-01T10:01:00+00:00",
    )
    assert record_title(
        connection,
        _PROFILE,
        "Третий заголовок",
        "text",
        run_id="run-1",
        file="card.json",
        now="2026-12-01T10:02:00+00:00",
    )
    assert not record_title(
        connection,
        _PROFILE,
        "  второй   заголовок ",
        "import",
        now="2026-12-01T10:03:00+00:00",
    )
    assert record_title(
        connection,
        "profile_1",
        "Первый заголовок",
        "import",
        now="2026-12-01T10:04:00+00:00",
    )

    assert recent_titles(connection, _PROFILE) == ["Третий заголовок", "Второй заголовок!"]
    rows = connection.execute(
        "SELECT title, title_key, source, run_id, file FROM profile_titles "
        "WHERE profile_id = ? ORDER BY id ASC",
        (_PROFILE,),
    ).fetchall()
    assert len(rows) == 3
    assert [str(row["title_key"]) for row in rows] == [
        "первый заголовок",
        "второй заголовок",
        "третий заголовок",
    ]
    assert (rows[2]["source"], rows[2]["run_id"], rows[2]["file"]) == (
        "text",
        "run-1",
        "card.json",
    )

    upsert_text_settings(connection, _PROFILE, title_window=1)
    assert recent_titles(connection, _PROFILE) == ["Третий заголовок"]
    upsert_text_settings(connection, _PROFILE, title_window=0)
    assert recent_titles(connection, _PROFILE) == []
