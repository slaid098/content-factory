"""Rule operations and isolation of the pure local patch cube."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
)
from content_factory.services.cubes import resolve

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))


def _run(items: list[CubeItem], rules: list[dict[str, Any]]) -> CubeResult:
    """Run the built-in patch cube with *rules*."""
    return resolve("patch").run(items, {"rules": rules}, context=_CONTEXT)


def _item(key: str, document: Any) -> CubeItem:
    """Build a patch item around *document*."""
    return CubeItem(key=key, inputs={"document": document})


def _outcomes(result: CubeResult) -> dict[str, CubeOutcome]:
    """Index outcomes by key."""
    return {outcome.key: outcome for outcome in result.outcomes}


def test_fixed_supports_dotted_and_list_paths_and_new_keys() -> None:
    """Fixed assigns JSON values through mappings and lists."""
    document = {"a": {"b": 1}, "items": [{"x": 1}, {"x": 2}]}
    rules = [
        {"path": "a.b", "op": "fixed", "value": {"c": True}},
        {"path": ["items", 1, "x"], "op": "fixed", "value": None},
        {"path": "items.0.x", "op": "fixed", "value": "zero"},
        {"path": "new", "op": "fixed", "value": [1, "two", 3.5]},
    ]
    outcome = _outcomes(_run([_item("k", document)], rules))["k"]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["document"] == {
        "a": {"b": {"c": True}},
        "items": [{"x": "zero"}, {"x": None}],
        "new": [1, "two", 3.5],
    }
    assert document == {"a": {"b": 1}, "items": [{"x": 1}, {"x": 2}]}


def test_list_document_can_be_patched_by_index() -> None:
    """A list root accepts integer segments in both path forms."""
    rules = [
        {"path": [0], "op": "fixed", "value": "a"},
        {"path": "1", "op": "fixed", "value": {"x": 1}},
    ]
    outcome = _outcomes(_run([_item("k", [0, 0])], rules))["k"]
    assert outcome.outputs["document"] == ["a", {"x": 1}]


def test_rules_apply_in_order_without_mutating_input() -> None:
    """Later rules see the changes of earlier rules, original stays intact."""
    document: dict[str, Any] = {"x": 0}
    snapshot = deepcopy(document)
    rules = [
        {"path": "box", "op": "fixed", "value": {"nested": 1}},
        {"path": "box.nested", "op": "fixed", "value": 2},
        {"path": "box.list", "op": "fixed", "value": [0, 0]},
        {"path": ["box", "list", 1], "op": "fixed", "value": 5},
    ]
    outcome = _outcomes(_run([_item("k", document)], rules))["k"]
    assert outcome.outputs["document"] == {"x": 0, "box": {"nested": 2, "list": [0, 5]}}
    assert document == snapshot


def test_range_is_deterministic_and_respects_step() -> None:
    """Range picks a stepping value from the same state for the same key."""
    rules = [{"path": "n", "op": "range", "min": 1, "max": 100, "step": 2}]
    items = [_item(f"item{index}", {}) for index in range(8)]
    first = _outcomes(_run(items, rules))
    second = _outcomes(_run(list(reversed(items)), rules))
    assert first == second
    values = {outcome.outputs["document"]["n"] for outcome in first.values()}
    assert all(isinstance(value, int) and 1 <= value <= 100 for value in values)
    assert len(values) > 1
    assert all(outcome.status is CubeOutcomeStatus.OK for outcome in first.values())


def test_range_uses_rule_index_in_the_seed() -> None:
    """Two identical range rules at different positions choose independently."""
    rule = {"path": "v", "op": "range", "min": 0, "max": 999_999}
    rules = [
        {**rule, "path": "first"},
        {**rule, "path": "second"},
    ]
    doc = _outcomes(_run([_item("key", {})], rules))["key"].outputs["document"]
    assert doc["first"] != doc["second"]


def test_range_single_value_and_negative_bounds() -> None:
    """A degenerate range or negative bounds still yields a valid integer."""
    rules = [
        {"path": "single", "op": "range", "min": -5, "max": -5, "step": 3},
        {"path": "neg", "op": "range", "min": -3, "max": 0},
    ]
    doc = _outcomes(_run([_item("k", {})], rules))["k"].outputs["document"]
    assert doc["single"] == -5
    assert -3 <= doc["neg"] <= 0


def test_choice_is_deterministic_and_deep_copies_option() -> None:
    """Choice picks one JSON option by key and never shares option containers."""
    rule = {
        "path": "v",
        "op": "choice",
        "options": [None, True, 1, "s", [1, 2], {"x": 1}],
    }
    items = [_item(f"k{index}", {}) for index in range(8)]
    first = _outcomes(_run(items, [rule]))
    second = _outcomes(_run(list(reversed(items)), [rule]))
    assert first == second
    chosen = [outcome.outputs["document"]["v"] for outcome in first.values()]
    assert len({json.dumps(value, sort_keys=True) for value in chosen}) > 1
    for outcome in first.values():
        value = outcome.outputs["document"]["v"]
        assert value in [None, True, 1, "s", [1, 2], {"x": 1}]
        if isinstance(value, list):
            value.append(99)
        if isinstance(value, dict):
            value["x"] = 99
    assert rule["options"] == [None, True, 1, "s", [1, 2], {"x": 1}]


def test_template_rule_uses_item_inputs_and_alternatives() -> None:
    """Template reads placeholders from item inputs and is deterministic."""
    rule = {"path": "out", "op": "template", "template": "{name}:{a|b|c|d}"}
    item = CubeItem(key="k", inputs={"document": {}, "name": "Аня"})
    first = _outcomes(_run([item], [rule]))["k"]
    second = _outcomes(_run([item], [rule]))["k"]
    assert first == second
    assert str(first.outputs["document"]["out"]).startswith("Аня:")


def test_template_missing_value_fails_without_partial_document() -> None:
    """A missing template value fails the item and keeps outputs empty."""
    rules = [
        {"path": "changed", "op": "fixed", "value": True},
        {"path": "out", "op": "template", "template": "{missing}"},
    ]
    outcome = _outcomes(_run([_item("k", {})], rules))["k"]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert outcome.outputs == {}


def test_seed_default_and_custom_range() -> None:
    """Seed stays in the 48-bit default range and honors custom bounds."""
    rules = [
        {"path": "default", "op": "seed"},
        {"path": "fixed", "op": "seed", "min": 10, "max": 10},
        {"path": "narrow", "op": "seed", "min": 5, "max": 7},
    ]
    items = [_item(f"s{index}", {}) for index in range(6)]
    first = _outcomes(_run(items, rules))
    second = _outcomes(_run(list(reversed(items)), rules))
    assert first == second
    seeds = set()
    for outcome in first.values():
        doc = outcome.outputs["document"]
        assert 1 <= doc["default"] <= 2**48 - 1
        assert doc["fixed"] == 10
        assert 5 <= doc["narrow"] <= 7
        seeds.add(doc["default"])
    assert len(seeds) > 1


def test_json_scalars_and_containers_are_preserved() -> None:
    """Null, bool, int, float, string and list values round-trip unchanged."""
    values: list[Any] = [None, False, 0, -3, 2.5, "текст", [1, None, True]]
    rules = [
        {"path": f"v{index}", "op": "fixed", "value": value} for index, value in enumerate(values)
    ]
    outcome = _outcomes(_run([_item("k", {})], rules))["k"]
    doc = outcome.outputs["document"]
    assert [doc[f"v{index}"] for index in range(len(values))] == values


@pytest.mark.parametrize(
    "path",
    [
        "missing.key",
        "box.missing.key",
        ["list", 5],
        "list.5",
        "list.nope",
        "box.x.y",
        ["box", 0],
    ],
)
def test_bad_paths_fail_item_atomically(path: object) -> None:
    """Broken traversal fails the item and discards earlier rule changes."""
    document = {"box": {"x": 5}, "list": [1, 2]}
    snapshot = deepcopy(document)
    rules = [
        {"path": "box.touched", "op": "fixed", "value": True},
        {"path": path, "op": "fixed", "value": 1},
    ]
    outcome = _outcomes(_run([_item("k", document)], rules))["k"]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason and outcome.reason.strip()
    assert outcome.outputs == {}
    assert document == snapshot
