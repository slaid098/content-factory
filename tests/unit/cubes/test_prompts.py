"""Behaviour of the pure local prompts cube."""

from __future__ import annotations

from pathlib import Path

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
)
from content_factory.services.cubes import resolve

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))
_ALTERNATIVES = "{a|b|c|d|e|f|g|h|i|j|k|l|m|n|o|p|q|r|s|t}"


def _run(items: list[CubeItem], config: dict[str, object] | None = None) -> CubeResult:
    """Run the built-in prompts cube with optional config."""
    return resolve("prompts").run(items, config or {}, context=_CONTEXT)


def _by_key(result: CubeResult) -> dict[str, CubeOutcome]:
    """Index outcomes by item key."""
    return {outcome.key: outcome for outcome in result.outcomes}


def test_substitutes_values_and_keeps_unicode() -> None:
    """Placeholders are replaced and Cyrillic text survives unchanged."""
    item = CubeItem(
        key="one",
        inputs={"template": "Привет, {name}! {mood}", "values": {"name": "мир", "mood": "☀"}},
    )
    outcome = _by_key(_run([item]))["one"]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {"prompt": "Привет, мир! ☀"}


def test_template_without_values_renders_literals() -> None:
    """A template without placeholders needs no values mapping."""
    outcome = _by_key(_run([CubeItem(key="k", inputs={"template": "просто текст"})]))["k"]
    assert outcome.outputs == {"prompt": "просто текст"}


def test_alternatives_are_deterministic_by_key_and_position() -> None:
    """Same key and template give the same choices independent of batch order."""
    items = [
        CubeItem(key="k1", inputs={"template": _ALTERNATIVES}),
        CubeItem(key="k2", inputs={"template": _ALTERNATIVES}),
        CubeItem(key="k3", inputs={"template": _ALTERNATIVES}),
    ]
    forward = _run(items)
    backward = _run(list(reversed(items)))
    assert _by_key(forward) == _by_key(backward)
    outputs = {outcome.key: outcome.outputs["prompt"] for outcome in forward.outcomes}
    assert len(set(outputs.values())) > 1


def test_occurrence_position_changes_choice() -> None:
    """Two alternatives at different positions are hashed separately."""
    template = "|".join([_ALTERNATIVES] * 8)
    outcome = _by_key(_run([CubeItem(key="k", inputs={"template": template})]))["k"]
    parts = str(outcome.outputs["prompt"]).split("|")
    assert len(parts) == 8
    assert len(set(parts)) > 1


@pytest.mark.parametrize(
    ("template", "values"),
    [
        ("{missing}", {}),
        ("{name", {"name": "x"}),
        ("name}", {"name": "x"}),
        ("{{name}}", {"name": "x"}),
        ("{}", {"name": "x"}),
        ("{a|}", {}),
        ("{|b}", {}),
        ("", {}),
        ("   ", {}),
        ("{name}", "not-a-mapping"),
    ],
)
def test_bad_templates_fail_per_item(template: object, values: object) -> None:
    """Broken templates and bad values produce a failed outcome with reason."""
    inputs: dict[str, object] = {"template": template}
    if values != {}:
        inputs["values"] = values
    result = _run([CubeItem(key="bad", inputs=inputs)])
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason and outcome.reason.strip()
    assert outcome.outputs == {}


@pytest.mark.parametrize("template", [123, None, ["x"], {"a": 1}])
def test_non_string_template_fails(template: object) -> None:
    """Non-string templates fail the item instead of the whole batch."""
    outcome = _run([CubeItem(key="bad", inputs={"template": template})]).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason


def test_mixed_batch_keeps_ok_items_alongside_failures() -> None:
    """One broken item does not spoil the outcomes of the rest."""
    result = _run(
        [
            CubeItem(key="ok", inputs={"template": "ok"}),
            CubeItem(key="bad", inputs={"template": "{missing}"}),
        ]
    )
    outcomes = _by_key(result)
    assert outcomes["ok"].status is CubeOutcomeStatus.OK
    assert outcomes["bad"].status is CubeOutcomeStatus.FAILED


def test_empty_batch_returns_empty_result() -> None:
    """An empty batch produces no outcomes."""
    assert _run([]).outcomes == ()


def test_duplicate_keys_are_rejected() -> None:
    """Duplicate input keys violate the batch contract."""
    items = [
        CubeItem(key="dup", inputs={"template": "a"}),
        CubeItem(key="dup", inputs={"template": "b"}),
    ]
    with pytest.raises(CubePermanentError):
        _run(items)


def test_non_mapping_config_is_permanent_error() -> None:
    """The cube config must be a mapping."""
    with pytest.raises(CubePermanentError):
        resolve("prompts").run(
            [CubeItem(key="k", inputs={"template": "x"})],
            [],  # type: ignore[arg-type]
            context=_CONTEXT,
        )
