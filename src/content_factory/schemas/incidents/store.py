"""One stored browser incident: ``meta.json`` and its location on disk."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

PROJECT = "content-factory"


class IncidentMeta(BaseModel):
    """Contents of one incident ``meta.json``.

    ``project`` has a default so records written before the field existed are
    still readable. Unknown fields are ignored for the same reason.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    project: str = PROJECT
    created_at: datetime
    error_class: str
    error_message: str = ""
    traceback: str | None = None
    profile_id: str | None = None
    url: str | None = None
    title: str | None = None
    query_id: str | None = None
    cycle_id: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    probe: dict[str, Any] | None = None
    screenshot: str | None = None


class StoredIncident(BaseModel):
    """A parsed incident directory with the optional screenshot path."""

    model_config = ConfigDict(frozen=True)

    path: Path
    meta: IncidentMeta
    screenshot_path: Path | None = None


__all__ = ["PROJECT", "IncidentMeta", "StoredIncident"]
