"""Writing incidents: metadata, screenshots, permissions and best effort."""

from __future__ import annotations

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from loguru import logger
from tests.unit.incidents.incident_helpers import (
    JPEG,
    PNG,
    WEBP,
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
    service,
)

_NOW = utc(2026, 1, 2, 3, 4, 5)


def test_record_writes_meta_screenshot_and_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)

    incident_id = record_at(
        monkeypatch,
        settings,
        _NOW,
        profile_id="profile-1",
        screenshot=PNG,
        url="https://www.tiktok.com/",
        title="TikTok",
        metadata={"query": "котики"},
    )

    assert incident_id is not None
    assert incident_id.startswith("20260102T030405")
    target = incident_dir(settings, incident_id)
    meta = json.loads(meta_path(settings, incident_id).read_text(encoding="utf-8"))
    assert meta["id"] == incident_id
    assert meta["project"] == "content-factory"
    assert meta["error_class"] == "browser_error"
    assert meta["error_message"] == "boom"
    assert meta["profile_id"] == "profile-1"
    assert meta["url"] == "https://www.tiktok.com/"
    assert meta["title"] == "TikTok"
    assert meta["metadata"] == {"query": "котики"}
    assert meta["screenshot"] == "screenshot.png"
    assert (target / "screenshot.png").read_bytes() == PNG
    assert not (target / ".meta.json.tmp").exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(meta_path(settings, incident_id).stat().st_mode) == 0o600
    assert stat.S_IMODE((target / "screenshot.png").stat().st_mode) == 0o600


def test_record_keeps_the_probe_and_journal_keys_at_the_top_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    probe = {
        "url": "https://www.tiktok.com/search?q=test",
        "title": "TikTok search",
        "candidates": [{"href": "https://www.tiktok.com/@alice/video/111"}],
        "card_markers": 1,
        "truncated": False,
    }

    incident_id = record_at(
        monkeypatch,
        settings,
        _NOW,
        error_class="extraction_drift",
        url=probe["url"],
        title=probe["title"],
        metadata={"query": "тест"},
        probe=probe,
        query_id="7:ru:тест",
        cycle_id=7,
    )

    assert incident_id is not None
    meta = json.loads(meta_path(settings, incident_id).read_text(encoding="utf-8"))
    assert meta["probe"] == probe
    assert meta["query_id"] == "7:ru:тест"
    assert meta["cycle_id"] == 7
    assert meta["metadata"] == {"query": "тест"}


@pytest.mark.parametrize(
    ("payload", "name"),
    [(PNG, "screenshot.png"), (JPEG, "screenshot.jpg"), (WEBP, "screenshot.webp")],
)
def test_screenshot_format_is_detected_by_magic_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    name: str,
) -> None:
    settings = make_settings(tmp_path)

    incident_id = record_at(monkeypatch, settings, _NOW, screenshot=payload)

    assert incident_id is not None
    meta = json.loads(meta_path(settings, incident_id).read_text(encoding="utf-8"))
    assert meta["screenshot"] == name
    assert (incident_dir(settings, incident_id) / name).read_bytes() == payload


@pytest.mark.parametrize(
    "payload",
    [b"", b"not-an-image", b"\x89PNG\r\n\x1a\n" + b"x" * (4 * 1024 * 1024)],
)
def test_unsupported_or_oversized_screenshot_is_not_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
) -> None:
    settings = make_settings(tmp_path)

    incident_id = record_at(monkeypatch, settings, _NOW, screenshot=payload)

    assert incident_id is not None
    meta = json.loads(meta_path(settings, incident_id).read_text(encoding="utf-8"))
    assert meta["screenshot"] is None
    assert not list(incident_dir(settings, incident_id).glob("screenshot.*"))


def test_traceback_is_stored_only_for_an_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)

    exception_id = record_at(monkeypatch, settings, _NOW, error=ValueError("boom"))
    string_id = record_at(
        monkeypatch,
        settings,
        _NOW + timedelta(seconds=1),
        error="капча",
        error_class="captcha",
    )

    assert exception_id is not None
    assert string_id is not None
    exception_meta = json.loads(meta_path(settings, exception_id).read_text(encoding="utf-8"))
    string_meta = json.loads(meta_path(settings, string_id).read_text(encoding="utf-8"))
    assert "ValueError: boom" in exception_meta["traceback"]
    assert string_meta["traceback"] is None
    assert string_meta["error_message"] == "капча"


def test_long_fields_and_metadata_are_truncated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    huge = "я" * 70_000

    incident_id = record_at(
        monkeypatch,
        settings,
        _NOW,
        error=huge,
        error_class=huge,
        profile_id=huge,
        url=huge,
        title=huge,
        metadata={"blob": huge},
    )

    assert incident_id is not None
    meta = json.loads(meta_path(settings, incident_id).read_text(encoding="utf-8"))
    for key in ("error_class", "error_message", "profile_id", "url", "title"):
        value = meta[key]
        assert len(value.encode("utf-8")) <= 64 * 1024
        assert value.endswith("…[truncated]")
    stored_metadata = json.dumps(meta["metadata"], ensure_ascii=False)
    assert "…[truncated]" in stored_metadata
    assert len(stored_metadata.encode("utf-8")) <= 64 * 1024


def test_storage_failure_returns_none_and_keeps_the_original_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    settings = make_settings(tmp_path, incidents_data_dir=blocker)

    incident_id = record_at(monkeypatch, settings, _NOW, error=ValueError("original"))

    assert incident_id is None


def test_unsafe_root_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_settings = make_settings(tmp_path, incidents_data_dir=Path("/"))
    cwd_settings = make_settings(tmp_path, incidents_data_dir=Path.cwd())

    assert record_at(monkeypatch, root_settings, _NOW) is None
    assert record_at(monkeypatch, cwd_settings, _NOW) is None


@pytest.mark.parametrize("configured", [False, True])
def test_symlink_root_is_never_scanned_or_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: bool,
) -> None:
    outside = tmp_path / "outside"
    outside_settings = make_settings(tmp_path, incidents_data_dir=outside)
    stale = record_at(monkeypatch, outside_settings, _NOW - timedelta(days=30))
    assert stale is not None
    link = tmp_path / "incidents"
    link.symlink_to(outside)
    settings = (
        make_settings(tmp_path, incidents_data_dir=link) if configured else make_settings(tmp_path)
    )
    before = {path.relative_to(outside) for path in outside.rglob("*")}

    messages: list[str] = []
    sink = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="WARNING",
    )
    try:
        assert prune_incidents(now=_NOW, max_incidents=0, settings=settings) == 0
        assert record_at(monkeypatch, settings, _NOW, error="new") is None
        assert list_incidents(settings=settings) == []
        assert get_incident(stale, settings=settings) is None
    finally:
        logger.remove(sink)

    assert {path.relative_to(outside) for path in outside.rglob("*")} == before
    assert meta_path(outside_settings, stale).is_file()
    assert any("небезопас" in message for message in messages)


def test_concurrent_writes_get_unique_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    monkeypatch.setattr(service, "_utcnow", lambda: _NOW)

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(
            pool.map(
                lambda index: service.record_incident(
                    error=f"failure-{index}",
                    error_class="browser_error",
                    settings=settings,
                ),
                range(24),
            )
        )

    assert all(incident_id is not None for incident_id in ids)
    assert len(set(ids)) == 24
    assert len(list_incidents(settings=settings)) == 24


def test_record_evicts_the_oldest_when_the_limit_is_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(tmp_path)
    monkeypatch.setattr(service, "MAX_INCIDENTS", 3)
    ids = [record_at(monkeypatch, settings, _NOW + timedelta(seconds=index)) for index in range(3)]

    newest = record_at(monkeypatch, settings, _NOW + timedelta(seconds=10))

    assert newest is not None
    stored = list_incidents(settings=settings)
    assert [item.meta.id for item in stored] == [newest, ids[2], ids[1]]
    assert MAX_INCIDENTS == 2000
