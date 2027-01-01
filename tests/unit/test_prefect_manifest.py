"""Contracts of the Prefect deployment manifest.

The supplier and recipe steps are independent deployments: each has its own
tick and its own concurrency slot. A missing deployment silently stops a step,
so the manifest is checked as data, without importing Prefect.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST = _ROOT / "prefect.yaml"

_LEGACY_DEPLOYMENTS = frozenset(
    {
        "generate_batch",
        "text_batch",
        "assembly_batch",
        "overlay_batch",
        "profile_refill",
        "uniq_batch",
        "uniq_qc",
        "uniq_text_batch",
        "uniq_assembly_batch",
        "uniq_shadow",
        "source_intake",
    }
)
_LEGACY_FLOW_DIRS = (
    "uniq_batch",
    "uniq_qc",
    "uniq_shadow",
    "source_intake",
    "generate_batch",
    "text_batch",
    "assembly_batch",
    "overlay_batch",
    "profile_refill",
)
_LEGACY_SHARED_MODULE = _ROOT / "src/content_factory/flows/shared/uniq.py"

_EVERY_15 = [
    {
        "slug": "every-15-minutes",
        "cron": "*/15 * * * *",
        "timezone": "UTC",
        "active": True,
    }
]
_EVERY_10 = [
    {
        "slug": "every-10-minutes",
        "cron": "*/10 * * * *",
        "timezone": "UTC",
        "active": True,
    }
]
_DAILY = [{"slug": "daily", "cron": "0 4 * * *", "timezone": "UTC", "active": True}]
_EVERY_2 = [{"slug": "every-2-minutes", "cron": "*/2 * * * *", "timezone": "UTC", "active": True}]

# name → (entrypoint, flow function, expected schedules)
_DEPLOYMENTS: dict[str, tuple[str, str, list[dict[str, Any]]]] = {
    "collect": ("src/content_factory/flows/collect/flow.py", "collect", _EVERY_15),
    "filter": ("src/content_factory/flows/filter/flow.py", "filter_batch", _EVERY_15),
    "download": ("src/content_factory/flows/download/flow.py", "download_batch", _EVERY_15),
    "queries": ("src/content_factory/flows/queries/flow.py", "queries", _EVERY_15),
    "titles": ("src/content_factory/flows/titles/flow.py", "titles", _EVERY_10),
    "supplier_refill": (
        "src/content_factory/flows/supplier_refill/flow.py",
        "supplier_refill",
        _EVERY_15,
    ),
    "recipe_refill": (
        "src/content_factory/flows/recipe_refill/flow.py",
        "recipe_refill",
        _EVERY_15,
    ),
    "profiles_describe": (
        "src/content_factory/flows/profiles_describe/flow.py",
        "profiles_describe",
        _DAILY,
    ),
    "generator_recovery": (
        "src/content_factory/flows/generator_recovery/flow.py",
        "generator_recovery",
        _EVERY_2,
    ),
    "content-factory-incidents-prune": (
        "src/content_factory/flows/incidents/flow.py",
        "content_factory_incidents_prune",
        _DAILY,
    ),
    "llm_tick": ("src/content_factory/flows/llm_tick/flow.py", "llm_tick", _EVERY_10),
    "local_tick": ("src/content_factory/flows/local_tick/flow.py", "local_tick", _EVERY_10),
    "generate_tick": (
        "src/content_factory/flows/generate_tick/flow.py",
        "generate_tick",
        _EVERY_10,
    ),
    "supplier_session": (
        "src/content_factory/flows/supplier_session/flow.py",
        "supplier_session",
        _EVERY_15,
    ),
}


def _deployments() -> list[dict[str, Any]]:
    return yaml.safe_load(_MANIFEST.read_text(encoding="utf-8"))["deployments"]


def _deployment(name: str) -> dict[str, Any]:
    return next(item for item in _deployments() if item["name"] == name)


def test_manifest_declares_the_fourteen_working_deployments() -> None:
    names = [item["name"] for item in _deployments()]

    assert names == list(_DEPLOYMENTS)


def test_legacy_deployments_are_not_registered() -> None:
    names = {item["name"] for item in _deployments()}

    assert names.isdisjoint(_LEGACY_DEPLOYMENTS)
    assert not any(
        legacy in str(item.get("entrypoint", ""))
        for item in _deployments()
        for legacy in _LEGACY_DEPLOYMENTS
    )


def test_legacy_flow_directories_are_gone() -> None:
    flows = _ROOT / "src/content_factory/flows"

    for name in _LEGACY_FLOW_DIRS:
        assert not (flows / name).exists()
    assert not _LEGACY_SHARED_MODULE.exists()
    for helper in ("journal.py", "pauses.py", "tick.py"):
        assert (flows / "shared" / helper).is_file()


@pytest.mark.parametrize("name", list(_DEPLOYMENTS))
def test_deployment_entrypoint_exists(name: str) -> None:
    path, flow_name, schedules = _DEPLOYMENTS[name]
    deployment = _deployment(name)

    assert deployment["entrypoint"] == f"{path}:{flow_name}"
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == schedules

    source = (_ROOT / f"{path}").read_text(encoding="utf-8")
    assert f"def {flow_name}(" in source


def test_supplier_steps_run_every_15_minutes() -> None:
    for name in ("collect", "filter", "download", "queries"):
        deployment = _deployment(name)

        assert deployment["schedules"] == _EVERY_15


def test_legacy_stock_topup_is_not_registered() -> None:
    names = [item["name"] for item in _deployments()]

    assert "stock_topup" not in names
    assert not any("stock_topup" in str(item.get("entrypoint", "")) for item in _deployments())


def test_step_run_is_not_a_deployment() -> None:
    names = {item["name"] for item in _deployments()}

    assert "step_run" not in names
    assert (_ROOT / "src/content_factory/flows/step_run/flow.py").is_file()
