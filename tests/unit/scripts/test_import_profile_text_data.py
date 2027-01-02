"""One-shot import of profile text data into the database."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.db.profile_text import (
    get_prompt,
    get_text_settings,
    list_checks,
    list_prompt_versions,
    list_prompts,
    list_topics,
    pick_topic,
)
from content_factory.schemas.generator.jade import (
    CRITERIA,
    DEFAULT_RUBRIC,
    FLOORS,
    PASS_SCORE,
)

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "import_profile_text_data.py"
_PSYCH = "psychology/profile_9"
_DATING_1 = "dating/profile_1"
_DATING_2 = "dating/profile_2"
_TOPIC_MARKER = "ТЕМА ЭТОГО ВАРИАНТА (держись её; название темы в карточку не выводи):"
_TOPICS = tuple(f"тема карточки {index:02d}" for index in range(1, 31))
_JADE_RUBRIC = "Своя рубрика Jade для психологического профиля.\n"
_PSYCH_PROMPT = (
    f"Правила психологической карточки.\n\n{_TOPIC_MARKER}\n{{" + " | ".join(_TOPICS) + "}\n"
)
_PSYCH_EXPECTED_BODY = f"Правила психологической карточки.\n\n{_TOPIC_MARKER}\n{{{{topic}}}}\n"
_PSYCH_TOPICS_RAW = ("  тема карточки 01 ", "тема карточки 02", "", "тема карточки 01")
_TITLES = [f"Заголовок номер {index:02d}" for index in range(1, 29)]
_TITLES[15] = "за что ты извиняешься"
_TITLES[19] = "За что ты извиняешься?!"
_ANTI_REPEAT = "\n".join(_TITLES) + "\n"


def _load_cli() -> ModuleType:
    """Load ``scripts/import_profile_text_data.py`` as a module."""
    spec = importlib.util.spec_from_file_location("import_profile_text_data_cli", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Point the CLI at a clean SQLite database."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    return _load_cli()


def _write_profile(
    data_dir: Path,
    profile_id: str,
    *,
    text: str,
    extra_yaml: dict[str, Any] | None = None,
    jade_rubric: str | None = None,
    anti_repeat: str | None = None,
) -> Path:
    """Create a valid profile directory with its text files."""
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "vast", "cube": "background"},
                        {"id": "clef", "cube": "clef"},
                        {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
                    ],
                }
            }
        },
        "language": "ru",
        "niche": category,
        "width": 544,
        "height": 960,
        "audio": True,
    }
    if extra_yaml:
        data.update(extra_yaml)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    (directory / "text_prompt.txt").write_text(text, encoding="utf-8")
    if jade_rubric is not None:
        (directory / "jade_rubric.txt").write_text(jade_rubric, encoding="utf-8")
    if anti_repeat is not None:
        (directory / "anti_repeat.txt").write_text(anti_repeat, encoding="utf-8")
    return directory


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Create the three active profiles with their text files."""
    _write_profile(
        tmp_path,
        _PSYCH,
        text=_PSYCH_PROMPT,
        extra_yaml={
            "text_model": "ergo",
            "jade": {
                "rubric": "jade_rubric.txt",
                "pass_score": 80,
                "floors": {"punch": 7},
            },
        },
        jade_rubric=_JADE_RUBRIC,
        anti_repeat=_ANTI_REPEAT,
    )
    for profile_id, text in (
        (_DATING_1, "Текст карточки для первого дейтинг-профиля.\n"),
        (_DATING_2, "Текст карточки для второго дейтинг-профиля.\n"),
    ):
        _write_profile(
            tmp_path,
            profile_id,
            text=text,
            anti_repeat="обрезанное начало текста\nещё одна строка\n",
        )
    return tmp_path


def _rows(data_dir: Path) -> dict[str, object]:
    """Read the imported text data of all profiles from the database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return {
            "profiles": connection.execute(
                "SELECT profile_id, canonical_id FROM profiles ORDER BY profile_id"
            ).fetchall(),
            "prompt_counts": connection.execute(
                "SELECT COUNT(*) AS total FROM profile_prompts"
            ).fetchone()[0],
            "version_counts": connection.execute(
                "SELECT COUNT(*) AS total FROM profile_prompt_versions"
            ).fetchone()[0],
            "check_rows": connection.execute(
                "SELECT profile_id, check_id, criteria, floors, prompt, model, "
                "reasoning_effort, pass_score FROM profile_checks "
                "ORDER BY profile_id, position, check_id"
            ).fetchall(),
            "title_rows": connection.execute(
                "SELECT profile_id, title, title_key, source FROM profile_titles "
                "ORDER BY profile_id, id"
            ).fetchall(),
            "topic_count": connection.execute(
                "SELECT COUNT(*) AS total FROM profile_topics"
            ).fetchone()[0],
            "settings": connection.execute(
                "SELECT profile_id, writer_model, writer_reasoning_effort, "
                "topic_window, title_window FROM profile_text_settings "
                "ORDER BY profile_id"
            ).fetchall(),
        }
    finally:
        connection.close()


def test_import_populates_prompts_checks_topics_titles_and_settings(
    cli: ModuleType,
    data_dir: Path,
) -> None:
    assert cli.main(["--data-dir", str(data_dir)]) == 0

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        registry = {
            str(row["profile_id"]): str(row["canonical_id"])
            for row in connection.execute(
                "SELECT profile_id, canonical_id FROM profiles"
            ).fetchall()
        }
        assert registry == {
            _DATING_1: "profile_1",
            _DATING_2: "profile_2",
            _PSYCH: "profile_9",
        }

        psych_prompt = get_prompt(connection, "profile_9", "text", "main")
        assert psych_prompt is not None
        assert psych_prompt.body == _PSYCH_EXPECTED_BODY
        assert "{{topic}}" in psych_prompt.body
        assert _TOPICS[0] not in psych_prompt.body
        assert psych_prompt.position == 0
        assert psych_prompt.enabled is True
        assert [item.version for item in list_prompt_versions(connection, psych_prompt.id)] == [1]

        assert [item.card_id for item in list_prompts(connection, "profile_9", role="text")] == [
            "main"
        ]
        topics = list_topics(connection, "profile_9")
        assert [item.text for item in topics] == list(_TOPICS)
        assert all(item.active for item in topics)
        assert all(item.last_used_at is None and item.use_count == 0 for item in topics)

        checks = list_checks(connection, "profile_9", stage="text")
        assert [item.check_id for item in checks] == ["jade", "logic"]
        assert [item.position for item in checks] == [0, 1]
        jade, logic = checks
        assert jade.kind == "llm"
        assert jade.enabled is True
        assert jade.stage == "text"
        assert jade.prompt == _JADE_RUBRIC
        assert jade.criteria == CRITERIA
        assert jade.floors == {**FLOORS, "punch": 7}
        assert jade.pass_score == 80
        assert jade.model == "deepseek-v4.1-flash"
        assert jade.reasoning_effort == "high"
        assert logic.kind == "llm"
        assert logic.enabled is True
        assert logic.stage == "text"
        assert logic.name == "Логика и смысл"
        assert logic.prompt == cli._LOGIC_RUBRIC
        assert logic.criteria == ("theme", "logic", "meaning", "concrete")
        assert logic.floors == {"theme": 7, "logic": 7, "meaning": 6, "concrete": 6}
        assert logic.pass_score == 80
        assert logic.model == "deepseek-v4.1-flash"
        assert logic.reasoning_effort == "high"

        raw_logic = connection.execute(
            "SELECT criteria, floors, prompt FROM profile_checks "
            "WHERE profile_id = 'profile_9' AND check_id = 'logic'"
        ).fetchone()
        assert raw_logic is not None
        assert json.loads(raw_logic["criteria"]) == ["theme", "logic", "meaning", "concrete"]
        assert json.loads(raw_logic["floors"]) == {
            "theme": 7,
            "logic": 7,
            "meaning": 6,
            "concrete": 6,
        }
        assert str(raw_logic["prompt"]).startswith("Ты — редактор-логик.")
        assert str(raw_logic["prompt"]).endswith('"concrete": "строка"}}.')

        settings = get_text_settings(connection, "profile_9")
        assert settings.writer_model == "ergo"
        assert settings.writer_reasoning_effort == "none"
        assert settings.topic_window == 50
        assert settings.title_window == 50

        titles = connection.execute(
            "SELECT title, title_key, source FROM profile_titles "
            "WHERE profile_id = 'profile_9' ORDER BY id"
        ).fetchall()
        assert len(titles) == 27
        assert all(str(row["source"]) == "import" for row in titles)
        assert len({str(row["title_key"]) for row in titles}) == 27
        assert "за что ты извиняешься" in {str(row["title_key"]) for row in titles}

        for expected_body, canonical in (
            (
                "Текст карточки для первого дейтинг-профиля.\n",
                "profile_1",
            ),
            (
                "Текст карточки для второго дейтинг-профиля.\n",
                "profile_2",
            ),
        ):
            prompt = get_prompt(connection, canonical, "text", "main")
            assert prompt is not None
            assert prompt.body == expected_body
            assert "{{topic}}" not in prompt.body
            assert list_prompt_versions(connection, prompt.id)[0].body == expected_body
            assert list_topics(connection, canonical) == []
            dating_checks = list_checks(connection, canonical, stage="text")
            assert [item.check_id for item in dating_checks] == ["jade"]
            jade = dating_checks[0]
            assert jade.kind == "llm"
            assert jade.stage == "text"
            assert jade.enabled is True
            assert jade.prompt == DEFAULT_RUBRIC
            assert jade.criteria == CRITERIA
            assert jade.floors == dict(FLOORS)
            assert jade.pass_score == PASS_SCORE
            assert jade.model == "deepseek-v4.1-flash"
            assert jade.reasoning_effort == "high"
            dating_settings = get_text_settings(connection, canonical)
            assert dating_settings.writer_model is None
            assert dating_settings.writer_reasoning_effort is None
            assert dating_settings.topic_window == 50
            assert dating_settings.title_window == 50
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM profile_titles WHERE profile_id = ?",
                    (canonical,),
                ).fetchone()[0]
                == 0
            )
    finally:
        connection.close()


def test_repeated_import_is_idempotent_and_keeps_topic_usage(
    cli: ModuleType,
    data_dir: Path,
) -> None:
    assert cli.main(["--data-dir", str(data_dir)]) == 0
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        picked = pick_topic(connection, "profile_9", now="2026-12-01T12:00:00+00:00")
        assert picked is not None
        assert picked.text == _TOPICS[0]
    finally:
        connection.close()

    assert cli.main(["--data-dir", str(data_dir)]) == 0

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM profile_prompts").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM profile_prompt_versions").fetchone()[0] == 3
        prompt_ids = connection.execute("SELECT id FROM profile_prompts ORDER BY id").fetchall()
        for row in prompt_ids:
            assert [item.version for item in list_prompt_versions(connection, int(row[0]))] == [1]
        assert connection.execute("SELECT COUNT(*) FROM profile_topics").fetchone()[0] == 30
        assert connection.execute("SELECT COUNT(*) FROM profile_checks").fetchone()[0] == 4
        assert connection.execute("SELECT COUNT(*) FROM profile_titles").fetchone()[0] == 27
        assert connection.execute("SELECT COUNT(*) FROM profile_text_settings").fetchone()[0] == 3
        topic = list_topics(connection, "profile_9")[0]
        assert topic.text == _TOPICS[0]
        assert topic.use_count == 1
        assert topic.last_used_at == "2026-12-01T12:00:00+00:00"
    finally:
        connection.close()


def test_dry_run_writes_nothing(
    cli: ModuleType,
    data_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--data-dir", str(data_dir), "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "psychology/profile_9" in output
    assert "topics=30" in output
    assert not (data_dir / DB_DIR / DB_FILENAME).exists()


def test_profile_option_is_repeatable_and_selects_profiles(
    cli: ModuleType,
    data_dir: Path,
) -> None:
    assert (
        cli.main(
            [
                "--data-dir",
                str(data_dir),
                "--profile",
                _DATING_1,
                "--profile",
                _DATING_2,
            ]
        )
        == 0
    )

    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_prompt(connection, "profile_9", "text", "main") is None
        assert get_prompt(connection, "profile_1", "text", "main") is not None
        assert get_prompt(connection, "profile_2", "text", "main") is not None
        assert list_topics(connection, "profile_9") == []
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("prompt_text", "expected_error"),
    [
        (
            "Правила карточки без блока темы.\n",
            "не найден блок",
        ),
        (
            f"Правила карточки.\n{_TOPIC_MARKER}\n{{тема без разделителя}}\n",
            "не найдена спин-группа",
        ),
    ],
)
def test_invalid_topic_prompt_fails_without_partial_writes(
    cli: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    prompt_text: str,
    expected_error: str,
) -> None:
    _write_profile(
        tmp_path,
        _PSYCH,
        text=prompt_text,
        jade_rubric=_JADE_RUBRIC,
        anti_repeat=_ANTI_REPEAT,
    )
    _write_profile(tmp_path, _DATING_1, text="Текст дейтинг-профиля.\n")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        connection.execute("DELETE FROM profiles")
        connection.commit()
    finally:
        connection.close()

    assert cli.main(["--data-dir", str(tmp_path)]) == 1

    error = capsys.readouterr().err
    assert _PSYCH in error
    assert expected_error in error
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        for table in (
            "profile_prompts",
            "profile_prompt_versions",
            "profile_checks",
            "profile_topics",
            "profile_text_settings",
            "profile_titles",
        ):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 0
    finally:
        connection.close()


def test_topics_are_trimmed_and_deduplicated(cli: ModuleType, tmp_path: Path) -> None:
    """Topic variants keep file order and drop blank or duplicate values."""
    raw = "{" + " | ".join(_PSYCH_TOPICS_RAW) + "}"
    _write_profile(
        tmp_path,
        _PSYCH,
        text=f"Правила.\n{_TOPIC_MARKER}\n{raw}\n",
        extra_yaml={"text_model": "ergo"},
        jade_rubric=_JADE_RUBRIC,
        anti_repeat=_ANTI_REPEAT,
    )

    assert cli.main(["--data-dir", str(tmp_path), "--profile", _PSYCH]) == 0

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        prompt = get_prompt(connection, "profile_9", "text", "main")
        assert prompt is not None
        assert prompt.body == f"Правила.\n{_TOPIC_MARKER}\n{{{{topic}}}}\n"
        assert [item.text for item in list_topics(connection, "profile_9")] == [
            "тема карточки 01",
            "тема карточки 02",
        ]
    finally:
        connection.close()
