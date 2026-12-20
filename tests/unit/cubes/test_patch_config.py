"""Config validation and document edge cases of the patch cube."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import resolve

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))


def _run(items: list[CubeItem], config: Any) -> Any:
    """Run the built-in patch cube with an arbitrary config."""
    return resolve("patch").run(items, config, context=_CONTEXT)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"rules": []},
        {"rules": "nope"},
        {"rules": [1]},
        {"rules": [{"op": "fixed", "value": 1}]},
        {"rules": [{"path": "", "op": "fixed", "value": 1}]},
        {"rules": [{"path": ".a", "op": "fixed", "value": 1}]},
        {"rules": [{"path": "a.", "op": "fixed", "value": 1}]},
        {"rules": [{"path": "a..b", "op": "fixed", "value": 1}]},
        {"rules": [{"path": [], "op": "fixed", "value": 1}]},
        {"rules": [{"path": [""], "op": "fixed", "value": 1}]},
        {"rules": [{"path": [-1], "op": "fixed", "value": 1}]},
        {"rules": [{"path": [True], "op": "fixed", "value": 1}]},
        {"rules": [{"path": [1.5], "op": "fixed", "value": 1}]},
        {"rules": [{"path": None, "op": "fixed", "value": 1}]},
        {"rules": [{"path": "a", "op": "nope"}]},
        {"rules": [{"path": "a"}]},
        {"rules": [{"path": "a", "op": "fixed"}]},
        {"rules": [{"path": "a", "op": "fixed", "value": {1, 2}}]},
        {"rules": [{"path": "a", "op": "fixed", "value": float("nan")}]},
        {"rules": [{"path": "a", "op": "fixed", "value": (1, 2)}]},
        {"rules": [{"path": "a", "op": "range", "max": 3}]},
        {"rules": [{"path": "a", "op": "range", "min": 1}]},
        {"rules": [{"path": "a", "op": "range", "min": True, "max": 3}]},
        {"rules": [{"path": "a", "op": "range", "min": 1, "max": 3, "step": 0}]},
        {"rules": [{"path": "a", "op": "range", "min": 1, "max": 3, "step": -1}]},
        {"rules": [{"path": "a", "op": "range", "min": 1, "max": 3, "step": "2"}]},
        {"rules": [{"path": "a", "op": "range", "min": 5, "max": 3}]},
        {"rules": [{"path": "a", "op": "choice"}]},
        {"rules": [{"path": "a", "op": "choice", "options": []}]},
        {"rules": [{"path": "a", "op": "choice", "options": "nope"}]},
        {"rules": [{"path": "a", "op": "choice", "options": [set()]}]},
        {"rules": [{"path": "a", "op": "template"}]},
        {"rules": [{"path": "a", "op": "template", "template": 1}]},
        {"rules": [{"path": "a", "op": "seed", "min": 0}]},
        {"rules": [{"path": "a", "op": "seed", "max": 2**48}]},
        {"rules": [{"path": "a", "op": "seed", "min": 5, "max": 4}]},
        {"rules": [{"path": "a", "op": "seed", "min": True}]},
    ],
)
def test_invalid_config_raises_before_processing(config: dict[str, Any]) -> None:
    """Every malformed rule is a permanent error even for an empty batch."""
    item = CubeItem(key="k", inputs={"document": "not-a-document"})
    with pytest.raises(CubePermanentError):
        _run([item], config)
    with pytest.raises(CubePermanentError):
        _run([], config)


def test_non_mapping_config_is_permanent_error() -> None:
    """The cube config itself must be a mapping."""
    with pytest.raises(CubePermanentError):
        _run([CubeItem(key="k", inputs={"document": {}})], [])


@pytest.mark.parametrize(
    "inputs",
    [
        {},
        {"document": None},
        {"document": "text"},
        {"document": 5},
        {"document": {1: "bad-key"}},
        {"document": {"x": float("nan")}},
        {"document": {"x": {1, 2}}},
    ],
)
def test_bad_document_fails_item(inputs: dict[str, Any]) -> None:
    """Missing or non-JSON documents yield a failed outcome with reason."""
    rules = [{"path": "x", "op": "fixed", "value": 1}]
    outcome = _run([CubeItem(key="k", inputs=inputs)], {"rules": rules}).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason and outcome.reason.strip()
    assert outcome.outputs == {}


def test_empty_batch_with_valid_config_is_empty() -> None:
    """An empty batch returns an empty result after config validation."""
    rules = [{"path": "x", "op": "fixed", "value": 1}]
    assert _run([], {"rules": rules}).outcomes == ()


def test_duplicate_item_keys_are_rejected() -> None:
    """Duplicate input keys violate the batch contract."""
    rules = [{"path": "x", "op": "fixed", "value": 1}]
    items = [
        CubeItem(key="same", inputs={"document": {}}),
        CubeItem(key="same", inputs={"document": {}}),
    ]
    with pytest.raises(CubePermanentError):
        _run(items, {"rules": rules})


def test_one_bad_item_does_not_affect_other_items() -> None:
    """Per-item failures coexist with successful patched documents."""
    rules = [{"path": "x", "op": "fixed", "value": 1}]
    items = [
        CubeItem(key="good", inputs={"document": {}}),
        CubeItem(key="bad", inputs={"document": []}),
    ]
    outcomes = {outcome.key: outcome for outcome in _run(items, {"rules": rules}).outcomes}
    assert outcomes["good"].status is CubeOutcomeStatus.OK
    assert outcomes["good"].outputs == {"document": {"x": 1}}
    assert outcomes["bad"].status is CubeOutcomeStatus.FAILED
    assert outcomes["bad"].reason
