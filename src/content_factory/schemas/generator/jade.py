"""Jade verdict contract: criteria, floors, threshold and the result DTO."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

CRITERIA: tuple[str, ...] = ("hook", "scene", "punch", "voice", "audience", "variety", "format")
"""Criteria of the rubric in report order."""

FLOORS: Mapping[str, int] = {
    "hook": 6,
    "scene": 6,
    "punch": 6,
    "voice": 5,
    "audience": 5,
    "variety": 5,
    "format": 7,
}
"""Lowest acceptable score of each criterion (0–10)."""

PASS_SCORE = 80
"""Lowest total score in percent of the 70-point maximum."""

DEFAULT_RUBRIC = """Ты — Jade, редактор коротких вертикальных видео для психологического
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


@dataclass(frozen=True, slots=True)
class JadeSettings:
    """Jade gate settings of one profile.

    A profile may override the built-in rubric, the total threshold, some of
    the per-criterion floors and the judge model. ``rubric`` holds the already
    read text, not the file name.
    """

    rubric: str | None = None
    pass_score: int = PASS_SCORE
    floors: Mapping[str, int] = field(default_factory=lambda: dict(FLOORS))
    model: str | None = None
    criteria: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class JadeVerdict:
    """Result of one judging pass over one card."""

    score: int
    scores: Mapping[str, int]
    reasons: Mapping[str, str]
    failed: tuple[str, ...]
    criteria: tuple[str, ...] = CRITERIA

    @property
    def passed(self) -> bool:
        """Return whether the card may be published."""
        return not self.failed

    def summary(self) -> str:
        """Return a one-line verdict for logs and error messages."""
        if self.passed:
            return f"Jade {self.score}/100: принято"
        return f"Jade {self.score}/100: отклонено ({', '.join(self.failed)})"

    def feedback(self) -> str:
        """Return the rewrite instruction shown to the writer model."""
        lines = [f"Предыдущий текст отклонён гейтом Jade: {self.score}/100."]
        for name in self.criteria:
            lines.append(f"- {name} {self.scores[name]}/10: {self.reasons.get(name, '')}")
        lines.append(
            "Перепиши карточку целиком по правилам профиля, исправив в первую "
            "очередь проваленные критерии. Верни ответ в том же формате."
        )
        return "\n".join(lines)


__all__ = ["CRITERIA", "DEFAULT_RUBRIC", "FLOORS", "PASS_SCORE", "JadeSettings", "JadeVerdict"]
