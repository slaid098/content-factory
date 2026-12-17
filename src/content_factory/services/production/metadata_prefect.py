"""Prefect deployment schedules read from ``prefect.yaml``.

The views expose only safe schedule fields and never invent an active flag,
cron or tick for a missing deployment.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

_PREFECT_ENV = "CONTENT_FACTORY_PREFECT_CONFIG"
_PREFECT_PATH = Path(__file__).resolve().parents[4] / "prefect.yaml"


def _prefect_schedule_view(schedules: list[dict[str, Any]]) -> dict[str, Any]:
    """Return normalized schedule fields of one Prefect deployment."""
    if not schedules:
        return {
            "schedule": "manual",
            "cron": None,
            "timezone": None,
            "slug": None,
            "active": False,
            "schedule_active": False,
            "manual": True,
            "schedules": [],
        }
    primary = schedules[0]
    cron = primary.get("cron")
    act = primary.get("active")
    return {
        "schedule": str(cron) if cron else None,
        "cron": str(cron) if cron else None,
        "timezone": primary.get("timezone"),
        "slug": primary.get("slug"),
        "active": bool(act) if isinstance(act, bool) else None,
        "schedule_active": bool(act) if isinstance(act, bool) else None,
        "manual": False,
        "schedules": [
            {
                "slug": entry.get("slug"),
                "cron": entry.get("cron"),
                "timezone": entry.get("timezone"),
                "active": entry.get("active"),
            }
            for entry in schedules
        ],
    }


def load_prefect_deployments(path: Path | None = None) -> dict[str, dict[str, Any]] | None:
    """Read deployment schedules from ``prefect.yaml``.

    Returns ``None`` when the file is unavailable or unreadable, so callers
    cannot mistake an unknown deployment for an active or inactive schedule.
    """
    config_path = _prefect_path(path)
    if not config_path.is_file():
        return None
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    deployments = raw.get("deployments")
    if not isinstance(deployments, list):
        return None
    result: dict[str, dict[str, Any]] = {}
    for item in deployments:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        entries = item.get("schedules")
        schedules = (
            [entry for entry in entries if isinstance(entry, dict)]
            if isinstance(entries, list)
            else []
        )
        view: dict[str, Any] = {
            "name": name,
            "description": str(item.get("description") or ""),
            "entrypoint": item.get("entrypoint"),
            "parameters": item.get("parameters"),
            "concurrency_limit": item.get("concurrency_limit"),
            "deployment_name": name,
        }
        view.update(_prefect_schedule_view(schedules))
        result[name] = view
    return result


def _prefect_path(path: Path | None) -> Path:
    """Resolve an explicit or configured prefect.yaml path."""
    if path is not None:
        return path
    override = os.environ.get(_PREFECT_ENV)
    return Path(override) if override else _PREFECT_PATH


def deployment_view(name: str, path: Path | None = None) -> dict[str, Any]:
    """Return the safe schedule view of one Prefect deployment.

    A missing file or unknown deployment yields ``schedule_status=unknown``
    with no invented active flag, schedule or tick.
    """
    deployments = load_prefect_deployments(path)
    if deployments is None:
        return _unknown_deployment(name)
    view = deployments.get(name)
    if view is None:
        return _unknown_deployment(name)
    known = view["schedule"] == "manual" or view.get("active") is not None
    result = dict(view)
    result["prefect_deployment"] = name
    result["tick"] = view.get("cron") if not view.get("manual") else "manual"
    result["schedule_status"] = "known" if known else "unknown"
    return result


def _unknown_deployment(name: str) -> dict[str, Any]:
    """Return an explicit unknown view without fabricating schedule state."""
    return {
        "name": name,
        "prefect_deployment": name,
        "description": "",
        "entrypoint": None,
        "parameters": None,
        "concurrency_limit": None,
        "schedule": None,
        "cron": None,
        "timezone": None,
        "slug": None,
        "active": None,
        "schedule_active": None,
        "manual": None,
        "tick": None,
        "schedule_status": "unknown",
        "schedules": [],
    }


__all__ = [
    "deployment_view",
    "load_prefect_deployments",
]
