"""Shared builders for browser-incident tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from content_factory.config.settings import Settings
from content_factory.services.incidents import service

PNG = b"\x89PNG\r\n\x1a\n" + b"png-payload"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"webp-payload"


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    """Build incident settings rooted in a temporary directory."""
    base = Settings(
        data_dir=tmp_path,
        incidents_data_dir=None,
        incidents_retention_days=14,
    )
    return base.model_copy(update=overrides)


def record_at(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    moment: datetime,
    *,
    error: BaseException | str = "boom",
    error_class: str = "browser_error",
    **kwargs: Any,
) -> str | None:
    """Record one incident at a fixed UTC moment."""
    monkeypatch.setattr(service, "_utcnow", lambda: moment)
    return service.record_incident(
        error=error,
        error_class=error_class,
        settings=settings,
        **kwargs,
    )


def meta_path(settings: Settings, incident_id: str) -> Path:
    """Return the ``meta.json`` path of an incident id."""
    root = settings.incidents_data_dir or settings.data_dir / "incidents"
    date_dir = f"{incident_id[0:4]}-{incident_id[4:6]}-{incident_id[6:8]}"
    return root / date_dir / incident_id / "meta.json"


def incident_dir(settings: Settings, incident_id: str) -> Path:
    """Return the directory path of an incident id."""
    return meta_path(settings, incident_id).parent


def write_meta(path: Path, payload: str) -> None:
    """Write raw metadata into an incident directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


def utc(*args: int) -> datetime:
    """Build an aware UTC moment."""
    return datetime(*args, tzinfo=UTC)
