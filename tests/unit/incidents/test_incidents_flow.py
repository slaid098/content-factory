"""Prefect flow of the incident retention pass."""

from __future__ import annotations

import asyncio

import pytest

from content_factory.flows.incidents import flow as module


def test_deployment_name_matches_the_flow() -> None:
    assert module.DEPLOYMENT_NAME == "content-factory-incidents-prune"
    assert module.content_factory_incidents_prune.name == module.DEPLOYMENT_NAME


def test_prune_flow_returns_the_deleted_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_prune() -> int:
        calls.append({})
        return 4

    monkeypatch.setattr(module, "prune_incidents", fake_prune)

    deleted = asyncio.run(module.content_factory_incidents_prune.fn())

    assert deleted == 4
    assert calls == [{}]
