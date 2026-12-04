"""Scanning, listing and retention of incident directories."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from tests.unit.incidents.incident_helpers import (
    incident_dir,
    make_settings,
    meta_path,
    record_at,
    utc,
)

from content_factory.services.incidents import (
    MAX_INCIDENTS,
    get_incident,
    list_incidents,
    prune_incidents,
    scan,
)

_NOW = utc(2026, 1, 2, 3, 4, 5)


def test_list_is_newest_first_and_since_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    oldest = record_at(monkeypatch, settings, _NOW, error="first")
    middle = record_at(monkeypatch, settings, _NOW + timedelta(seconds=1), error="second")
    newest = record_at(monkeypatch, settings, _NOW + timedelta(seconds=2), error="third")

    assert [item.meta.id for item in list_incidents(settings=settings)] == [
        newest,
        middle,
        oldest,
    ]
    assert [
        item.meta.id
        for item in list_incidents(since=_NOW + timedelta(seconds=1), settings=settings)
    ] == [
        newest,
        middle,
    ]
    assert [item.meta.id for item in list_incidents(limit=1, settings=settings)] == [newest]


def test_get_incident_reads_one_record_and_rejects_unknown_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    incident_id = record_at(monkeypatch, settings, _NOW, screenshot=b"\x89PNG\r\n\x1a\n")

    stored = get_incident(str(incident_id), settings=settings)

    assert stored is not None
    assert stored.meta.id == incident_id
    assert stored.screenshot_path is not None
    assert stored.screenshot_path.name == "screenshot.png"
    assert get_incident("missing", settings=settings) is None
    assert get_incident("20260102T030405000000Z-00000000", settings=settings) is None


def test_empty_store_lists_nothing_and_prunes_zero(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    assert list_incidents(settings=settings) == []
    assert prune_incidents(now=_NOW, settings=settings) == 0


def test_prune_removes_records_older_than_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path, incidents_retention_days=7)
    old = record_at(monkeypatch, settings, _NOW - timedelta(days=8))
    fresh = record_at(monkeypatch, settings, _NOW)

    deleted = prune_incidents(now=_NOW, settings=settings)

    assert deleted == 1
    assert [item.meta.id for item in list_incidents(settings=settings)] == [fresh]
    assert old is not None
    assert not incident_dir(settings, old).exists()


def test_prune_uses_the_2000_record_limit_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    (tmp_path / "incidents").mkdir()
    captured: dict[str, int] = {}

    def fake_prune_root(root: Path, *, now: object, retention_days: int, max_incidents: int) -> int:
        captured["limit"] = max_incidents
        return 0

    monkeypatch.setattr(scan, "prune_root", fake_prune_root)

    assert prune_incidents(now=_NOW, settings=settings) == 0
    assert captured["limit"] == MAX_INCIDENTS == 2000


def test_prune_keeps_only_the_newest_above_the_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    ids = [record_at(monkeypatch, settings, _NOW + timedelta(seconds=index)) for index in range(5)]

    deleted = prune_incidents(now=_NOW + timedelta(seconds=10), max_incidents=2, settings=settings)

    assert deleted == 3
    assert [item.meta.id for item in list_incidents(settings=settings)] == [ids[4], ids[3]]


def test_unreadable_meta_gets_one_day_of_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    incident_id = record_at(monkeypatch, settings, _NOW)
    assert incident_id is not None
    meta_path(settings, incident_id).write_text("{broken", encoding="utf-8")

    assert prune_incidents(now=_NOW, settings=settings) == 0
    assert incident_dir(settings, incident_id).is_dir()

    assert prune_incidents(now=_NOW + timedelta(days=1), settings=settings) == 1
    assert not incident_dir(settings, incident_id).exists()


def test_foreign_file_or_symlink_prevents_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    with_file = record_at(monkeypatch, settings, _NOW)
    with_link = record_at(monkeypatch, settings, _NOW + timedelta(seconds=1))
    assert with_file is not None
    assert with_link is not None
    (incident_dir(settings, with_file) / "notes.txt").write_text("keep", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    (incident_dir(settings, with_link) / "screenshot.png").symlink_to(outside)

    deleted = prune_incidents(now=_NOW + timedelta(days=30), max_incidents=0, settings=settings)

    assert deleted == 0
    assert incident_dir(settings, with_file).is_dir()
    assert incident_dir(settings, with_link).is_dir()
    assert outside.read_text(encoding="utf-8") == "keep"


def test_date_directory_symlink_is_not_followed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    root = tmp_path / "incidents"
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    (root / "2026-01-01").symlink_to(outside)

    assert prune_incidents(now=_NOW + timedelta(days=30), max_incidents=0, settings=settings) == 0
    assert (outside / "keep.txt").is_file()


def test_get_does_not_follow_a_symlinked_date_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    incident_id = record_at(monkeypatch, settings, _NOW)
    assert incident_id is not None
    root = tmp_path / "incidents"
    outside = tmp_path / "outside"
    (root / "2026-01-02").rename(outside)
    (root / "2026-01-02").symlink_to(outside)

    assert get_incident(incident_id, settings=settings) is None
    assert list_incidents(settings=settings) == []


def test_empty_date_directory_is_removed_and_foreign_names_are_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    root = tmp_path / "incidents"
    (root / "2026-01-01").mkdir(parents=True)
    (root / "not-a-date").mkdir()
    (root / "not-a-date" / "keep.txt").write_text("keep", encoding="utf-8")

    assert prune_incidents(now=_NOW, settings=settings) == 0
    assert not (root / "2026-01-01").exists()
    assert (root / "not-a-date" / "keep.txt").is_file()


def test_old_meta_without_project_and_with_extra_fields_is_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    incident_id = record_at(monkeypatch, settings, _NOW)
    assert incident_id is not None
    path = meta_path(settings, incident_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("project")
    raw["future_field"] = True
    path.write_text(json.dumps(raw), encoding="utf-8")

    stored = get_incident(incident_id, settings=settings)

    assert stored is not None
    assert stored.meta.project == "content-factory"
    assert [item.meta.id for item in list_incidents(settings=settings)] == [incident_id]


def test_unsafe_root_is_not_scanned_or_pruned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path, incidents_data_dir=Path.cwd())

    assert list_incidents(settings=settings) == []
    assert prune_incidents(now=_NOW, settings=settings) == 0
