from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.unit.common.settings_helpers import config_path, settings_payload, write_config

from content_factory.config.runtime import load_runtime_config
from content_factory.exceptions import ConfigError, SettingsValidationError, SettingsWriteError
from content_factory.services.settings import apply_settings, preview_settings, read_settings
from content_factory.services.settings import document as document_module

_BACKUP_RE = re.compile(r"^config\.yaml\.bak-\d{8}-\d{6}(?:-\d+)?$")


def _seed(data_dir: Path) -> Path:
    path = config_path(data_dir)
    load_runtime_config(path)
    return path


def _partial_without_delivery() -> str:
    return """\
# Настройки производства.
run:
  batch: 20
  interval: "6h"
  max_duration: "45m"
  pause_between_languages: "5m"

search:
  max_queries: 30
  pause: "45s"

filter:
  max: 60
  pause: "20s"

download:
  workers: 2
  pause: "10s"

languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
"""


def test_read_settings_seeds_template_and_returns_defaults(tmp_path: Path) -> None:
    result = read_settings(tmp_path)

    path = config_path(tmp_path)
    assert result == settings_payload()
    assert path.is_file()
    assert "#" in path.read_text(encoding="utf-8")


def test_read_settings_keeps_source_duration_strings(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        """
run:
  interval: "90m"
  max_duration: "45m"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )

    result = read_settings(tmp_path)

    assert result.run.interval == "90m"
    assert result.run.max_duration == "45m"


def test_read_settings_rejects_broken_yaml(tmp_path: Path) -> None:
    write_config(tmp_path, "run: [\n")

    with pytest.raises(ConfigError, match="YAML"):
        read_settings(tmp_path)


def test_preview_reports_change_without_writing(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = preview_settings(tmp_path, settings_payload(run={"batch": 25}))

    assert result.changed is True
    assert result.settings.run.batch == 25
    assert "--- config.yaml\n+++ config.yaml\n" in result.diff
    assert "-  batch: 20" in result.diff
    assert "+  batch: 25" in result.diff
    assert path.read_text(encoding="utf-8") == original


def test_preview_without_changes_is_empty(tmp_path: Path) -> None:
    _seed(tmp_path)

    result = preview_settings(tmp_path, read_settings(tmp_path))

    assert result.changed is False
    assert result.diff == ""


def test_preview_rejects_invalid_max_duration_relation(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """
run:
  max_duration: "3h"
  pause_between_languages: "2h"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )
    original = path.read_text(encoding="utf-8")

    with pytest.raises(SettingsValidationError, match="pause_between_languages"):
        preview_settings(tmp_path, settings_payload())

    assert path.read_text(encoding="utf-8") == original


def test_apply_writes_backup_and_keeps_comments(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = apply_settings(
        tmp_path,
        settings_payload(run={"batch": 25}, delivery={"max_count": 120}),
    )

    assert result.changed is True
    assert result.backup is not None
    assert _BACKUP_RE.fullmatch(result.backup)
    backup = path.with_name(result.backup)
    assert backup.read_text(encoding="utf-8") == original
    updated = path.read_text(encoding="utf-8")
    assert "  batch: 25" in updated
    assert "  max_count: 120" in updated
    assert "# Максимальный объём производства за один тик, видео." in updated
    assert load_runtime_config(path).run.batch == 25
    assert load_runtime_config(path).delivery.max_count == 120


def test_apply_without_changes_creates_no_backup(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = apply_settings(tmp_path, read_settings(tmp_path))

    assert result.changed is False
    assert result.backup is None
    assert result.diff == ""
    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_apply_keeps_quote_style_when_changing_duration(tmp_path: Path) -> None:
    path = _seed(tmp_path)

    apply_settings(tmp_path, settings_payload(run={"interval": "4h"}))

    assert '  interval: "4h"' in path.read_text(encoding="utf-8")


def test_read_settings_keeps_the_session_duration_string(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        """
run:
  max_duration: "45m"
session:
  queries: 3
  duration: "20m"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )

    result = read_settings(tmp_path)

    assert result.session.queries == 3
    assert result.session.duration == "20m"


def test_apply_adds_a_missing_session_section(tmp_path: Path) -> None:
    path = write_config(tmp_path, _partial_without_delivery())

    apply_settings(tmp_path, settings_payload(session={"queries": 3, "duration": "10m"}))

    text = path.read_text(encoding="utf-8")
    assert "session:" in text
    assert "queries: 3" in text
    assert "duration: 10m" in text
    reloaded = load_runtime_config(path)
    assert reloaded.session.queries == 3
    assert reloaded.session.duration == 600.0


def test_apply_rejects_a_session_longer_than_the_run(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    with pytest.raises(SettingsValidationError, match="session.duration"):
        apply_settings(tmp_path, settings_payload(session={"duration": "46m"}))

    assert path.read_text(encoding="utf-8") == original


def test_apply_adds_missing_delivery_section(tmp_path: Path) -> None:
    path = write_config(tmp_path, _partial_without_delivery())

    result = apply_settings(tmp_path, settings_payload())

    assert result.changed is True
    assert result.backup is not None
    text = path.read_text(encoding="utf-8")
    assert "delivery:" in text
    assert "max_count: 100" in text
    assert load_runtime_config(path).delivery.max_count == 100


def test_apply_round_trips_search_scrolls(tmp_path: Path) -> None:
    path = _seed(tmp_path)

    apply_settings(tmp_path, settings_payload(search={"scrolls": 4}))

    assert load_runtime_config(path).search.scrolls == 4
    assert read_settings(tmp_path).search.scrolls == 4


def test_apply_keeps_unedited_sections_and_comments(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = load_runtime_config(path)

    apply_settings(tmp_path, settings_payload(download={"workers": 1}))

    updated = load_runtime_config(path)
    assert updated.download.workers == 1
    assert updated.search == original.search
    assert updated.captcha == original.captcha
    assert "# Сколько видео скачивать параллельно." in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "languages",
    [
        [
            {"code": "ru", "enabled": True, "stock_target": 150},
            {"code": "de", "enabled": True, "stock_target": 100},
        ],
        [{"code": "ru", "enabled": True, "stock_target": 150}],
        [
            {"code": "ru", "enabled": True, "stock_target": 150},
            {"code": "ru", "enabled": False, "stock_target": 100},
        ],
    ],
)
def test_apply_leaves_language_changes_to_the_catalog(
    tmp_path: Path,
    languages: list[dict[str, object]],
) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    with pytest.raises(ValidationError):
        settings_payload(languages=languages)

    assert path.read_text(encoding="utf-8") == original


def test_apply_rejects_unknown_key_in_file(tmp_path: Path) -> None:
    path = write_config(tmp_path, "unknown: 1\n")

    with pytest.raises(SettingsValidationError, match="unknown"):
        apply_settings(tmp_path, settings_payload())

    assert path.read_text(encoding="utf-8") == "unknown: 1\n"


def test_apply_accepts_the_legacy_alerts_section(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    path.write_text(
        'alerts:\n  cooldown: "6h"\n' + path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = apply_settings(tmp_path, settings_payload(download={"workers": 1}))

    assert result.changed is True
    assert load_runtime_config(path).download.workers == 1


def test_apply_rejects_broken_yaml(tmp_path: Path) -> None:
    path = write_config(tmp_path, "run: [\n")

    with pytest.raises(SettingsValidationError, match="YAML"):
        apply_settings(tmp_path, settings_payload())

    assert path.read_text(encoding="utf-8") == "run: [\n"


def test_apply_replace_failure_keeps_old_file_and_removes_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    def fail(self: Path, target: Path) -> Path:
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail)

    with pytest.raises(SettingsWriteError, match="не удалось записать"):
        apply_settings(tmp_path, settings_payload(run={"batch": 25}))

    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("*.tmp")) == []
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_apply_temp_failure_removes_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    def fail(*args: object, **kwargs: object) -> Path:
        raise SettingsWriteError("temp failed")

    monkeypatch.setattr(document_module, "_write_temporary", fail)

    with pytest.raises(SettingsWriteError, match="temp failed"):
        apply_settings(tmp_path, settings_payload(run={"batch": 25}))

    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_apply_backup_failure_keeps_old_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _seed(tmp_path)
    original = path.read_text(encoding="utf-8")

    def fail(*args: object, **kwargs: object) -> Path:
        raise SettingsWriteError("backup failed")

    monkeypatch.setattr(document_module, "_create_backup", fail)

    with pytest.raises(SettingsWriteError, match="backup failed"):
        apply_settings(tmp_path, settings_payload(run={"batch": 25}))

    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("*.tmp")) == []


def test_apply_backup_name_collision_uses_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    path = _seed(tmp_path)

    class FrozenDatetime:
        @classmethod
        def now(cls) -> object:
            class Moment:
                @staticmethod
                def strftime(format: str) -> str:
                    return "20260501-120000"

            return Moment()

    monkeypatch.setattr(document_module, "datetime", FrozenDatetime)
    collision = path.with_name("config.yaml.bak-20260501-120000")
    collision.write_text("old", encoding="utf-8")

    result = apply_settings(tmp_path, settings_payload(run={"batch": 25}))

    assert result.backup == "config.yaml.bak-20260501-120000-1"
    assert collision.read_text(encoding="utf-8") == "old"
    records = [record for record in log_records if record["function"] == "_create_backup"]
    assert [record["level"].name for record in records] == ["DEBUG"]
    assert records[0]["message"] == "Имя бэкапа занято, пробуем следующее"
    assert records[0]["extra"] == {"path": str(collision)}


def test_apply_empty_file_writes_every_editable_key(tmp_path: Path) -> None:
    path = write_config(tmp_path, "")

    result = apply_settings(tmp_path, settings_payload())

    assert result.changed is True
    text = path.read_text(encoding="utf-8")
    for key in ("batch", "max_queries", "scrolls", "max_count", "workers"):
        assert key in text


def test_concurrent_applies_back_up_each_version(tmp_path: Path) -> None:
    path = _seed(tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda batch: apply_settings(tmp_path, settings_payload(run={"batch": batch})),
                (30, 40),
            )
        )

    assert all(result.changed for result in results)
    assert load_runtime_config(path).run.batch in {30, 40}
    assert len(list(path.parent.glob("config.yaml.bak-*"))) == 2
