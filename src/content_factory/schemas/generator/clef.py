"""Default Clef safety questions of the generator."""

from __future__ import annotations

QUESTIONS: dict[str, str] = {
    "back": "человек стоит спиной или повёрнут задом",
    "short_skirt": "юбка выше колена",
    "cleavage": "глубокий вырез",
    "all_skin": "вся одежда телесного, розового или белого цвета",
    "nude": "нагота или обнажённые части тела",
}

__all__ = ["QUESTIONS"]
