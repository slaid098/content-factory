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
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.exceptions.generator import TextError
from content_factory.schemas.generator.jade import (
    CRITERIA,
    JadeSettings,
    JadeVerdict,
)
from content_factory.schemas.generator.text import TextWriter
from content_factory.services.generator.profiles import text_prompt
from content_factory.utils.prompt_library import read_library_role

_MAX_CRITERION = 10
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_RUBRIC = """Ты — Jade, редактор коротких вертикальных видео для психологического
канала. Тебе дают правила профиля и готовую карточку текста. Оцени карточку
по семи критериям, каждый от 0 до 10:

- hook — заголовок цепляет, звучит как живая фраза, а не как тема статьи;
- scene — каждый пункт показывает конкретную бытовую сцену, а не обобщение;
- punch — вторая строка вскрывает механику или чувство, не пересказывает факт;
- voice — живой разговорный тон, обращение «ты», без канцелярита и терминов;
- audience — женщина 25–45 узнаёт себя: «это же я» или «это же он»;
- variety — пункты про разные грани темы, без повторов формулировок;
- format — соблюдены правила профиля: ровно 7 блоков, заголовок капсом,
  в пункте ровно две строки, нет запрещённых слов и эмодзи.

Шкала:
- 9–10 — готово к публикации, править нечего; 10 — только исключительный текст;
- 7–8 — хороший рабочий текст уровня канала, мелкая шлифовка не обязательна;
- 5–6 — заметная слабость: абстракция, повтор, канцелярит, сломанный формат;
- 3–4 — плохо: пункт не про сцену или смысл потерян;
- 0–2 — критерий отсутствует или текст не по правилам.

Не завышай 10 и не занижай 8: конкретная живая карточка с мелкими
шероховатостями — это 8, а не 6. Небольшое отклонение длины строки (до 20%)
не снижает format ниже 8, если структура и число блоков верные. Снижай
format до 5–6 только при сломанной структуре: неверное число блоков, строки
не по две, заголовок не капсом, эмодзи или запрещённые слова.

Верни строго один JSON без пояснений вокруг:
{"scores": {"hook": 0, "scene": 0, "punch": 0, "voice": 0, "audience": 0,
"variety": 0, "format": 0}, "reasons": {"hook": "...", "scene": "...",
"punch": "...", "voice": "...", "audience": "...", "variety": "...",
"format": "..."}}
"""


def rubric_text(profile: Any) -> str:
    """Return the rubric the judge sends for this profile.

    A QA card of ``prompts.yaml`` overrides the file-based sources. Otherwise
    a profile with its own rubric file uses that text; every other profile
    gets the built-in rubric. The provenance step hashes exactly this text,
    so the helper is public next to the judge that sends it.
    """
    directory = getattr(profile, "dir", None)
    if isinstance(directory, Path):
        cards = read_library_role(directory, "qa")
        if cards:
            return cards[0].body.strip()
    settings: JadeSettings | None = profile.jade
    if settings is None:
        return _RUBRIC
    return settings.rubric or _RUBRIC


@dataclass(frozen=True, slots=True)
class CardGate:
    """Judge gate bound to a profile and, when chosen, a text card body."""

    profile: Any
    judge: TextWriter
    rules: str | None = None

    def with_rules(self, rules: str) -> CardGate:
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
) -> JadeVerdict:
    """Ask the judge model to score one card against the profile rules.

    Args:
        profile: Loaded profile whose text card defines the format and whose
            ``jade`` settings define the rubric, floors and score.
        overlay: Parsed card of one video.
        judge: Text model port used as the independent judge.
        rules: Body of the selected text card; ``None`` keeps the primary
            text card of the profile.

    Returns:
        Parsed verdict of the judge.

    Raises:
        TextError: The judge is unavailable or returned an unusable verdict.
    """
    rules_text = text_prompt(profile) if rules is None else rules
    raw = judge.write(rubric_text(profile), _card_message(rules_text, overlay))
    verdict = parse_verdict(raw, profile.jade)
    logger.bind(score=verdict.score, failed=verdict.failed).info("Jade: вердикт получен")
    return verdict


def card_gate(profile: Any, judge: TextWriter) -> CardGate:
    """Bind the judge and the profile rules into a gate for ``generate_overlay``.

    Args:
        profile: Loaded profile of the batch.
        judge: Text model port used as the independent judge.

    Returns:
        Callable that scores one parsed card and can be bound to a chosen
        text card with :meth:`CardGate.with_rules`.
    """
    return CardGate(profile=profile, judge=judge)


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
    payload = _payload(raw)
    scores = _scores(payload)
    total = round(sum(scores.values()) * 100 / (len(CRITERIA) * _MAX_CRITERION))
    failed = tuple(name for name in CRITERIA if scores[name] < rules.floors[name])
    if total < rules.pass_score:
        failed += ("total",)
    return JadeVerdict(
        score=total,
        scores=scores,
        reasons=_reasons(payload),
        failed=failed,
    )


def _payload(raw: str) -> Mapping[str, Any]:
    """Extract the JSON object from an answer that may carry a code fence."""
    match = _JSON_RE.search(raw)
    if match is None:
        raise TextError("судья Jade вернул ответ без JSON")
    try:
        payload: Any = json.loads(match.group(0))
    except json.JSONDecodeError as ex:
        raise TextError(f"судья Jade вернул битый JSON: {ex.msg}") from ex
    if not isinstance(payload, Mapping):
        raise TextError("судья Jade вернул JSON не в виде объекта")
    return payload


def _scores(payload: Mapping[str, Any]) -> dict[str, int]:
    """Return the seven integer scores, rejecting missing or invalid values."""
    raw = payload.get("scores")
    if not isinstance(raw, Mapping):
        raise TextError("судья Jade не вернул объект scores")
    scores: dict[str, int] = {}
    for name in CRITERIA:
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TextError(f"судья Jade не вернул целую оценку {name}")
        if not 0 <= value <= _MAX_CRITERION:
            raise TextError(f"судья Jade вернул оценку {name} вне диапазона 0–10")
        scores[name] = value
    return scores


def _reasons(payload: Mapping[str, Any]) -> dict[str, str]:
    """Return the reasons that are present; missing ones stay empty."""
    raw = payload.get("reasons")
    if not isinstance(raw, Mapping):
        return {}
    return {
        name: value.strip()
        for name in CRITERIA
        if isinstance((value := raw.get(name)), str) and value.strip()
    }


def _card_message(rules: str, overlay: Any) -> str:
    """Render the profile rules and the card blocks for the judge."""
    blocks = "\n".join(
        f"<block>\n{chr(10).join(block.lines)}\n</block>" for block in overlay.blocks
    )
    return f"ПРАВИЛА ПРОФИЛЯ:\n{rules}\n\nКАРТОЧКА:\n{blocks}"
