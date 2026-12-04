"""Operator CLI of the read-only text quality report."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "text_report.py"
_PROFILE = "psychology/profile_9"
_CREATED_AT = "2026-12-04T15:31:00+00:00"


def _load_cli() -> ModuleType:
    """Load ``scripts/text_report.py`` without making scripts a package."""
    spec = importlib.util.spec_from_file_location("text_report_cli", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Point the CLI at a fresh data directory."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    return _load_cli()


def _seed(data_dir: Path) -> None:
    """Create one published card with a title and its provenance."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.execute(
            """
            INSERT INTO generator_items (
                run_id, profile, file, producer, type, status, updated_at
            ) VALUES ('run-1', ?, 'item.mp4', 'vast', 'video', 'done', ?)
            """,
            (_PROFILE, _CREATED_AT),
        )
        connection.execute(
            """
            INSERT INTO generator_texts (
                run_id, profile, file, stock_stem, text_json, writer_model,
                judge_model, prompt_sha256, rubric_sha256, verdict_score,
                verdict_scores, verdict_reasons, verdict_failed, attempts, created_at
            ) VALUES (
                'run-1', ?, 'item.mp4', 'stock_stem', ?, 'ergo',
                'deepseek-v4.1-flash', ?, ?,
                83, '{"hook": 9}', NULL, '["hook"]', 2, ?
            )
            """,
            (
                _PROFILE,
                json.dumps({"blocks": [{"lines": ["Первый блок", "Вторая строка"]}]}),
                "a" * 64,
                "b" * 64,
                _CREATED_AT,
            ),
        )
        connection.execute(
            "INSERT INTO titles (sha256, title, norm, created_at) VALUES (?, ?, ?, ?)",
            ("stock_stem", "Название", "название", _CREATED_AT),
        )
        connection.commit()
    finally:
        connection.close()


def test_text_output_prints_score_title_and_blocks(
    cli: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path)

    assert cli.main(["--profile", _PROFILE, "--limit", "20"]) == 0

    output = capsys.readouterr().out
    assert _CREATED_AT in output
    assert "83" in output
    assert "Название" in output
    assert "writer=ergo" in output
    assert "judge=deepseek-v4.1-flash" in output
    assert "[1] Первый блок" in output
    assert "[1] Вторая строка" in output


def test_json_output_matches_the_contract(
    cli: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path)

    assert cli.main(["--profile", _PROFILE, "--limit", "20", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "profile": _PROFILE,
        "items": [
            {
                "stock_stem": "stock_stem",
                "title": "Название",
                "score": 83,
                "scores": {"hook": 9},
                "failed": ["hook"],
                "writer_model": "ergo",
                "judge_model": "deepseek-v4.1-flash",
                "prompt_sha256": "a" * 64,
                "rubric_sha256": "b" * 64,
                "created_at": _CREATED_AT,
                "blocks": [["Первый блок", "Вторая строка"]],
            }
        ],
    }


def test_empty_database_prints_no_texts(
    cli: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    connection.close()

    assert cli.main(["--profile", _PROFILE]) == 0
    assert capsys.readouterr().out.strip() == f"нет текстов для {_PROFILE}"

    assert cli.main(["--profile", _PROFILE, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"profile": _PROFILE, "items": []}


def test_missing_database_prints_no_texts(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--profile", _PROFILE]) == 0
    assert capsys.readouterr().out.strip() == f"нет текстов для {_PROFILE}"


@pytest.mark.parametrize("limit", ["0", "-3", "abc"])
def test_invalid_limit_exits_2(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
    limit: str,
) -> None:
    assert cli.main(["--profile", _PROFILE, "--limit", limit]) == 2
    assert capsys.readouterr().err


@pytest.mark.parametrize(
    "profile",
    ["../x", "a/b/c", "", "/etc/passwd", "dating\\profile_2"],
)
def test_unsafe_profile_exits_2(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
    profile: str,
) -> None:
    assert cli.main(["--profile", profile]) == 2
    assert capsys.readouterr().err


def test_unreadable_database_exits_1_without_partial_json(
    cli: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / DB_DIR / DB_FILENAME
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a database")

    assert cli.main(["--profile", _PROFILE, "--json"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


def test_help_exits_0(cli: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    assert "--profile" in capsys.readouterr().out
