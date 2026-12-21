"""Contracts of the Prefect deployment manifest.

The four supplier steps are independent deployments: each has its own tick
and its own concurrency slot. A missing deployment silently stops a step, so
the manifest is checked as data, without importing Prefect.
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


def test_legacy_stock_topup_is_not_registered() -> None:
    names = [item["name"] for item in _deployments()]

    assert "stock_topup" not in names
    assert not any("stock_topup" in str(item.get("entrypoint", "")) for item in _deployments())


def test_source_intake_is_manual_and_runs_alone() -> None:
    deployment = _deployment("source_intake")

    assert deployment["entrypoint"] == (
        "src/content_factory/flows/source_intake/flow.py:source_intake"
    )
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert "schedules" not in deployment


def test_uniq_batch_is_scheduled_and_shadow_stays_manual() -> None:
    uniq = _deployment("uniq_batch")
    assert uniq["work_pool"]["name"] == "content-factory"
    assert uniq["concurrency_limit"] == 1
    assert uniq["schedules"] == [
        {
            "slug": "every-15-minutes",
            "cron": "*/15 * * * *",
            "timezone": "UTC",
            "active": False,
        }
    ]
    assert "schedules" not in _deployment("uniq_shadow")


def test_uniq_qc_is_scheduled_and_runs_alone() -> None:
    deployment = _deployment("uniq_qc")

    assert deployment["entrypoint"] == ("src/content_factory/flows/uniq_qc/flow.py:uniq_qc")
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-10-minutes",
            "cron": "*/10 * * * *",
            "timezone": "UTC",
            "active": False,
        }
    ]
    assert "schedules" not in _deployment("uniq_shadow")


def test_text_and_assembly_deployments_pass_an_explicit_lane() -> None:
    deployments = {
        "text_batch": (
            "src/content_factory/flows/text_batch/flow.py:text_batch",
            "generation",
            "vast,script,card",
            "text",
            True,
        ),
        "uniq_text_batch": (
            "src/content_factory/flows/text_batch/flow.py:text_batch",
            "uniq",
            "uniq",
            "text",
            False,
        ),
        "assembly_batch": (
            "src/content_factory/flows/assembly_batch/flow.py:assembly_batch",
            "generation",
            "vast,script,card",
            "assembly",
            True,
        ),
        "uniq_assembly_batch": (
            "src/content_factory/flows/assembly_batch/flow.py:assembly_batch",
            "uniq",
            "uniq",
            "assembly",
            False,
        ),
    }

    for name, (entrypoint, run_kind, producers, step, active) in deployments.items():
        deployment = _deployment(name)

        assert deployment["entrypoint"] == entrypoint
        assert deployment["work_pool"]["name"] == "content-factory"
        assert deployment["concurrency_limit"] == 1
        assert deployment["parameters"] == {
            "run_kind": run_kind,
            "producers": producers,
            "step": step,
        }
        assert deployment["schedules"] == [
            {
                "slug": "every-10-minutes",
                "cron": "*/10 * * * *",
                "timezone": "UTC",
                "active": active,
            }
        ]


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
