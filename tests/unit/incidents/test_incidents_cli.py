"""Operator CLI of the browser-incident capsule."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from tests.unit.incidents.incident_helpers import PNG, make_settings, record_at

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "incidents.py"


def _load_cli() -> ModuleType:
    """Load ``scripts/incidents.py`` without making scripts a package."""
    spec = importlib.util.spec_from_file_location("incidents_cli", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Point the CLI at a fresh data directory."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONTENT_FACTORY_INCIDENTS_DATA_DIR", raising=False)
    return _load_cli()


@pytest.fixture
def settings(tmp_path: Path) -> object:
    """Return the settings the CLI resolves from the same data directory."""
    return make_settings(tmp_path)


def test_list_on_empty_store_prints_no_incidents(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["list"]) == 0
    assert "no incidents" in capsys.readouterr().out


def test_list_prints_the_table(
    cli: ModuleType,
    settings: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    incident_id = record_at(monkeypatch, settings, datetime.now(UTC), screenshot=PNG)

    assert cli.main(["list"]) == 0

    output = capsys.readouterr().out
    assert output.splitlines()[0].split() == [
        "id",
        "created_at",
        "error_class",
        "profile_id",
        "screenshot",
    ]
    assert str(incident_id) in output
    assert "browser_error" in output
    assert "screenshot.png" in output


def test_list_days_filters_older_records(
    cli: ModuleType,
    settings: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = record_at(monkeypatch, settings, datetime.now(UTC) - timedelta(days=10))
    fresh = record_at(monkeypatch, settings, datetime.now(UTC))

    assert cli.main(["list", "--days", "7"]) == 0
    week = capsys.readouterr().out
    assert str(fresh) in week
    assert str(old) not in week

    assert cli.main(["list", "--days", "30"]) == 0
    month = capsys.readouterr().out
    assert str(old) in month


def test_show_prints_path_screenshot_and_metadata(
    cli: ModuleType,
    settings: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    incident_id = record_at(monkeypatch, settings, datetime.now(UTC), screenshot=PNG)
    assert incident_id is not None

    assert cli.main(["show", incident_id]) == 0

    output = capsys.readouterr().out
    assert f"path: {settings.data_dir / 'incidents'}" in output
    assert "screenshot: " in output
    assert "screenshot.png" in output
    assert '"error_class": "browser_error"' in output
    assert f'"id": "{incident_id}"' in output


def test_show_unknown_id_exits_1(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["show", "20260102T030405000000Z-00000000"]) == 1
    assert "not found" in capsys.readouterr().err


@pytest.mark.parametrize("days", ["0", "-1", "abc"])
def test_invalid_days_exits_2(
    cli: ModuleType,
    capsys: pytest.CaptureFixture[str],
    days: str,
) -> None:
    assert cli.main(["list", "--days", days]) == 2
    assert capsys.readouterr().err


def test_help_exits_0(cli: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    assert "list" in capsys.readouterr().out
