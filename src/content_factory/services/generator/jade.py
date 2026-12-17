"""Jade gate: an independent judge scores a video card before it is rendered.

The writer model makes the text; a second model with its own prompt checks it
against seven criteria and returns a JSON verdict.  A card is accepted only
when the total score reaches the threshold of the profile and no criterion
drops below its floor.  A rejected card is not published: the caller shows
the verdict to the writer and asks for a rewrite.

The rubric deliberately receives the profile's own ``text_prompt.txt`` so one
gate serves every profile format instead of hard-coding the seven blocks of
the psychology cards.  A profile may replace the built-in rubric and override
the threshold, some floors or the judge model through its ``jade`` key.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from loguru import logger

from content_factory.exceptions.generator import TextError
from content_factory.schemas.generator.jade import (
    CRITERIA,
    DEFAULT_RUBRIC,
    JadeSettings,
    JadeVerdict,
)
from content_factory.schemas.generator.text import TextWriter
from content_factory.services.generator.profiles import text_prompt
from content_factory.utils.prompt_library import rubric_text as _library_rubric_text

_MAX_CRITERION = 10
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_RUBRIC = DEFAULT_RUBRIC


def rubric_text(profile: Any) -> str:
    """Return the rubric the judge sends for this profile.

    A QA card of ``prompts.yaml`` overrides the file-based sources. Otherwise
    a profile with its own rubric file uses that text; every other profile
    gets the built-in rubric. The provenance step hashes exactly this text,
    so the helper is public next to the judge that sends it.
    """
    return _library_rubric_text(profile, default=_RUBRIC)


@dataclass(frozen=True, slots=True)
class _CardGate:
    """Judge gate bound to a profile and, when chosen, a text card body."""

    profile: Any
    judge: TextWriter
    rules: str | None = None

    def with_rules(self, rules: str) -> _CardGate:
        """Return a gate that judges against the chosen text card rules."""
        return replace(self, rules=rules)

    def __call__(self, overlay: Any) -> JadeVerdict:
        """Score one candidate card of the bound profile and text card."""
        return judge_card(self.profile, overlay, self.judge, rules=self.rules)


def judge_card(
    profile: Any,
    overlay: Any,
    judge: TextWriter,
    *,
    rules: str | None = None,
    settings: JadeSettings | None = None,
    rubric: str | None = None,
) -> JadeVerdict:
    """Ask the judge model to score one card against the profile rules.

    Args:
        profile: Loaded profile whose text card defines the format and whose
            ``jade`` settings define the rubric, floors and score.
        overlay: Parsed card of one video.
        judge: Text model port used as the independent judge.
        rules: Body of the selected text card; ``None`` keeps the primary
            text card of the profile.
        settings: Explicit check settings; ``None`` uses ``profile.jade``.
        rubric: Explicit rubric text; ``None`` resolves the profile rubric.

    Returns:
        Parsed verdict of the judge.

    Raises:
        TextError: The judge is unavailable or returned an unusable verdict.
    """
    rules_text = text_prompt(profile) if rules is None else rules
    effective = settings if settings is not None else profile.jade
    system_prompt = rubric if rubric is not None else _rubric_for(profile, settings)
    raw = judge.write(system_prompt, _card_message(rules_text, overlay))
    verdict = parse_verdict(raw, effective)
    logger.bind(score=verdict.score, failed=verdict.failed).info("Jade: вердикт получен")
    return verdict


def card_gate(profile: Any, judge: TextWriter) -> Callable[[Any], JadeVerdict]:
    """Bind the judge and the profile rules into a gate for ``generate_overlay``.

    Args:
        profile: Loaded profile of the batch.
        judge: Text model port used as the independent judge.

    Returns:
        Callable that scores one parsed card; :func:`bind_gate_rules` binds
        the rules of a chosen text card when the gate supports it.
    """
    return _CardGate(profile=profile, judge=judge)


def bind_gate_rules(
    gate: Callable[[Any], JadeVerdict],
    rules: str,
) -> Callable[[Any], JadeVerdict]:
    """Bind the chosen text-card rules to a Jade gate when it supports them.

    Test doubles and custom gates pass through unchanged, so callers keep the
    generic callable contract of ``texts.generate_outcome``.
    """
    if isinstance(gate, _CardGate):
        return gate.with_rules(rules)
    return gate


def parse_verdict(raw: str, settings: JadeSettings | None = None) -> JadeVerdict:
    """Parse the JSON answer of the judge and apply floors and the threshold.

    Args:
        raw: Raw answer of the judge model.
        settings: Gate settings of the profile; absent keeps the shared
            :data:`FLOORS` and :data:`PASS_SCORE`.

    Returns:
        Verdict with the total score, per-criterion scores and failures.

    Raises:
        TextError: The answer is not JSON, misses a criterion or has a score
            outside the integer range 0–10.
    """
    rules = settings or JadeSettings()
    criteria = rules.criteria or CRITERIA
    payload = parse_judge_json(raw)
    scores = parse_judge_scores(payload, criteria)
    total = round(sum(scores.values()) * 100 / (len(criteria) * _MAX_CRITERION))
    failed = tuple(name for name in criteria if scores[name] < rules.floors.get(name, 0))
    if total < rules.pass_score:
        failed += ("total",)
    return JadeVerdict(
        score=total,
        scores=scores,
        reasons=parse_judge_reasons(payload, criteria),
        failed=failed,
        criteria=criteria,
    )


def _rubric_for(profile: Any, settings: JadeSettings | None) -> str:
    """Resolve the rubric for explicit check settings or the profile gate."""
    if settings is not None and settings.rubric:
        return settings.rubric
    return rubric_text(profile)


def judge_text(
    rules: str,
    text: str,
    judge: TextWriter,
    settings: JadeSettings,
    *,
    rubric: str | None = None,
) -> JadeVerdict:
    """Judge one text or card artifact with explicit check settings.

    Args:
        rules: Profile rules or the text being judged.
        text: Text payload passed to the judge.
        judge: Text model port used as the judge.
        settings: Criteria, floors, threshold and optional rubric of the check.
        rubric: Explicit rubric text; ``None`` uses the settings rubric or
            the built-in Jade rubric.

    Returns:
        Parsed verdict of the judge.

    Raises:
        TextError: The judge is unavailable or returned an unusable verdict.
    """
    system_prompt = rubric or settings.rubric or _RUBRIC
    raw = judge.write(system_prompt, f"ПРАВИЛА ПРОФИЛЯ:\n{rules}\n\nТЕКСТ:\n{text}")
    verdict = parse_verdict(raw, settings)
    logger.bind(score=verdict.score, failed=verdict.failed).info("Jade: вердикт получен")
    return verdict


def default_check_rubric(criteria: tuple[str, ...]) -> str:
    """Build a minimal JSON rubric for custom criteria without a profile rubric."""
    names = ", ".join(criteria)
    score_keys = ", ".join(f'"{name}": 0' for name in criteria)
    reason_keys = ", ".join(f'"{name}": "..."' for name in criteria)
    return (
        "Ты — независимый судья качества. Оцени артефакт по критериям: "
        f"{names}, каждый от 0 до 10.\n"
        "Верни строго один JSON без пояснений вокруг:\n"
        '{"scores": {'
        f"{score_keys}"
        '}, "reasons": {'
        f"{reason_keys}"
        "}}"
    )


def parse_judge_json(raw: str) -> Mapping[str, Any]:
    """Extract the JSON object from an answer that may carry a code fence."""
    match = _JSON_RE.search(raw)
    if match is None:
        raise TextError("судья вернул ответ без JSON")
    try:
        payload: Any = json.loads(match.group(0))
    except json.JSONDecodeError as ex:
        raise TextError(f"судья вернул битый JSON: {ex.msg}") from ex
    if not isinstance(payload, Mapping):
        raise TextError("судья вернул JSON не в виде объекта")
    return payload


def parse_judge_scores(
    payload: Mapping[str, Any],
    criteria: tuple[str, ...] = CRITERIA,
) -> dict[str, int]:
    """Return the integer scores, rejecting missing or invalid values."""
    raw = payload.get("scores")
    if not isinstance(raw, Mapping):
        raise TextError("судья не вернул объект scores")
    scores: dict[str, int] = {}
    for name in criteria:
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TextError(f"судья не вернул целую оценку {name}")
        if not 0 <= value <= _MAX_CRITERION:
            raise TextError(f"судья вернул оценку {name} вне диапазона 0–10")
        scores[name] = value
    return scores


def parse_judge_reasons(
    payload: Mapping[str, Any],
    criteria: tuple[str, ...] = CRITERIA,
) -> dict[str, str]:
    """Return the reasons that are present; missing ones stay empty."""
    raw = payload.get("reasons")
    if not isinstance(raw, Mapping):
        return {}
    return {
        name: value.strip()
        for name in criteria
        if isinstance((value := raw.get(name)), str) and value.strip()
    }


def parse_judge_issues(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the optional list of issues reported by the judge."""
    raw = payload.get("issues")
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise TextError("судья вернул issues не списком")
    issues: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise TextError("судья вернул нестроковую проблему в issues")
        if item.strip():
            issues.append(item.strip())
    return tuple(issues)


def _payload(raw: str) -> Mapping[str, Any]:
    """Backward-compatible private alias of :func:`parse_judge_json`."""
    return parse_judge_json(raw)


def _scores(payload: Mapping[str, Any], criteria: tuple[str, ...] = CRITERIA) -> dict[str, int]:
    """Backward-compatible private alias of :func:`parse_judge_scores`."""
    return parse_judge_scores(payload, criteria)


def _reasons(payload: Mapping[str, Any], criteria: tuple[str, ...] = CRITERIA) -> dict[str, str]:
    """Backward-compatible private alias of :func:`parse_judge_reasons`."""
    return parse_judge_reasons(payload, criteria)


def _card_message(rules: str, overlay: Any) -> str:
    """Render the profile rules and the card blocks for the judge."""
    blocks = "\n".join(
        f"<block>\n{chr(10).join(block.lines)}\n</block>" for block in overlay.blocks
    )
    return f"ПРАВИЛА ПРОФИЛЯ:\n{rules}\n\nКАРТОЧКА:\n{blocks}"
