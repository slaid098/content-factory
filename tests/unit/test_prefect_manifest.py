"""Contracts of the Prefect deployment manifest.

Legacy generation and uniqueization deployments are retired. What remains is
the supplier/stock line, the recipe ticks, profile description and recovery.
A missing kept deployment silently stops a step, so the manifest is checked
as data, without importing Prefect.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST = _ROOT / "prefect.yaml"
_SUPPLIER = {
    "collect": ("src/content_factory/flows/collect/flow.py", "collect"),
    "filter": ("src/content_factory/flows/filter/flow.py", "filter_batch"),
    "download": ("src/content_factory/flows/download/flow.py", "download_batch"),
    "queries": ("src/content_factory/flows/queries/flow.py", "queries"),
}
_KEPT = {
    **_SUPPLIER,
    "titles": ("src/content_factory/flows/titles/flow.py", "titles"),
    "supplier_refill": ("src/content_factory/flows/supplier_refill/flow.py", "supplier_refill"),
    "recipe_refill": ("src/content_factory/flows/recipe_refill/flow.py", "recipe_refill"),
    "profiles_describe": (
        "src/content_factory/flows/profiles_describe/flow.py",
        "profiles_describe",
    ),
    "generator_recovery": (
        "src/content_factory/flows/generator_recovery/flow.py",
        "generator_recovery",
    ),
    "content-factory-incidents-prune": (
        "src/content_factory/flows/incidents/flow.py",
        "content_factory_incidents_prune",
    ),
    "llm_tick": ("src/content_factory/flows/llm_tick/flow.py", "llm_tick"),
    "local_tick": ("src/content_factory/flows/local_tick/flow.py", "local_tick"),
    "generate_tick": ("src/content_factory/flows/generate_tick/flow.py", "generate_tick"),
}
_LEGACY_DEPLOYMENTS = (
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
)
_LEGACY_FLOWS = (
    "generate_batch",
    "text_batch",
    "assembly_batch",
    "overlay_batch",
    "profile_refill",
    "uniq_batch",
    "uniq_qc",
    "uniq_shadow",
    "source_intake",
)


def _deployments() -> list[dict[str, Any]]:
    return yaml.safe_load(_MANIFEST.read_text(encoding="utf-8"))["deployments"]


def _deployment(name: str) -> dict[str, Any]:
    return next(item for item in _deployments() if item["name"] == name)


def test_four_supplier_deployments_run_every_fifteen_minutes() -> None:
    for name in _SUPPLIER:
        deployment = _deployment(name)

        assert deployment["work_pool"]["name"] == "content-factory"
        assert deployment["concurrency_limit"] == 1
        assert deployment["schedules"] == [
            {
                "slug": "every-15-minutes",
                "cron": "*/15 * * * *",
                "timezone": "UTC",
                "active": True,
            }
        ]


def test_supplier_entrypoints_exist() -> None:
    for name, (path, flow_name) in _SUPPLIER.items():
        deployment = _deployment(name)
        entrypoint = f"{path}:{flow_name}"

        assert deployment["entrypoint"] == entrypoint
        assert (_ROOT / path).is_file()

        source = (_ROOT / path).read_text(encoding="utf-8")
        assert f"def {flow_name}(" in source


def test_kept_entrypoints_exist() -> None:
    for name, (path, flow_name) in _KEPT.items():
        deployment = _deployment(name)

        assert deployment["entrypoint"] == f"{path}:{flow_name}"
        assert deployment["work_pool"]["name"] == "content-factory"
        assert (_ROOT / path).is_file()


def test_legacy_stock_topup_is_not_registered() -> None:
    names = [item["name"] for item in _deployments()]

    assert "stock_topup" not in names
    assert not any("stock_topup" in str(item.get("entrypoint", "")) for item in _deployments())


def test_legacy_deployments_are_retired() -> None:
    deployments = _deployments()
    names = {item["name"] for item in deployments}
    entrypoints = "\n".join(str(item.get("entrypoint", "")) for item in deployments)

    for name in _LEGACY_DEPLOYMENTS:
        assert name not in names
        assert f"/{name}/" not in entrypoints


def test_legacy_flow_directories_are_removed() -> None:
    flows = _ROOT / "src/content_factory/flows"

    for name in _LEGACY_FLOWS:
        assert not (flows / name).exists()
    assert not (flows / "shared" / "uniq.py").exists()


def test_kept_shared_helpers_remain() -> None:
    shared = _ROOT / "src/content_factory/flows/shared"

    for name in ("journal.py", "pauses.py", "tick.py"):
        assert (shared / name).is_file()


@pytest.mark.parametrize(
    ("name", "flow_name"),
    [("llm_tick", "llm_tick"), ("local_tick", "local_tick"), ("generate_tick", "generate_tick")],
)
def test_recipe_tick_deployments_are_scheduled(name: str, flow_name: str) -> None:
    deployment = _deployment(name)
    path = f"src/content_factory/flows/{name}/flow.py"

    assert deployment["entrypoint"] == f"{path}:{flow_name}"
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-10-minutes",
            "cron": "*/10 * * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]
    assert (_ROOT / path).is_file()
    source = (_ROOT / path).read_text(encoding="utf-8")
    assert f"def {flow_name}(" in source
