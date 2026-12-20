"""Pure local cube that renders prompt templates."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes.validation import validate_unique_items


class _TemplateError(ValueError):
    """The template or its values cannot be rendered."""


def digest_index(seed: str, size: int) -> int:
    """Return a deterministic index in ``range(size)`` derived from *seed*."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest, "big") % size


def render_template(template: str, values: Mapping[str, Any], *, seed: str) -> str:
    """Render ``{name}`` placeholders and ``{a|b}`` alternatives of *template*.

    Alternative choices are deterministic for *seed* and the occurrence number
    of the alternative in the template.

    Raises:
        _TemplateError: The template is malformed, an alternative is empty or
            a referenced value is missing.
    """
    out: list[str] = []
    occurrence = 0
    pos = 0
    while pos < len(template):
        char = template[pos]
        if char == "}":
            raise _TemplateError("лишняя закрывающая фигурная скобка")
        if char != "{":
            out.append(char)
            pos += 1
            continue
        end = template.find("}", pos + 1)
        if end == -1:
            raise _TemplateError("незакрытая фигурная скобка")
        inner = template[pos + 1 : end]
        if "{" in inner:
            raise _TemplateError("вложенная фигурная скобка")
        if not inner:
            raise _TemplateError("пустая подстановка")
        if "|" in inner:
            options = inner.split("|")
            if any(not option for option in options):
                raise _TemplateError("пустая альтернатива")
            index = digest_index(f"{seed}:{occurrence}:{inner}", len(options))
            out.append(options[index])
            occurrence += 1
        else:
            if inner not in values:
                raise _TemplateError(f"нет значения {inner!r}")
            out.append(str(values[inner]))
        pos = end + 1
    return "".join(out)


def _render_item(item: CubeItem) -> str:
    """Validate item inputs and render the prompt of *item*."""
    template = item.inputs.get("template")
    if not isinstance(template, str) or not template.strip():
        raise _TemplateError("template должен быть непустой строкой")
    raw_values = item.inputs.get("values", {})
    if not isinstance(raw_values, Mapping):
        raise _TemplateError("values должен быть словарём")
    return render_template(template, raw_values, seed=item.key)


_PASSPORT = CubePassport(
    name="prompts",
    work_type=WorkType.LOCAL,
    description="Рендер промптов с детерминированными альтернативами.",
)


class PromptsCube:
    """Pure local cube that renders prompt templates per item."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the prompts cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Render the template of every item and report per-item failures."""
        validate_unique_items(items)
        if not isinstance(config, Mapping):
            raise CubePermanentError("config кубика prompts должен быть словарём")
        outcomes: list[CubeOutcome] = []
        for item in items:
            try:
                prompt = _render_item(item)
            except _TemplateError as ex:
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.FAILED,
                        reason=str(ex),
                    )
                )
            else:
                outcomes.append(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"prompt": prompt},
                    )
                )
        return CubeResult(outcomes=tuple(outcomes))
