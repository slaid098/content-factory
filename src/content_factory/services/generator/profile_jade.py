"""Reading and validation of the ``jade`` block of a profile."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import CRITERIA, FLOORS, PASS_SCORE, JadeSettings

_JADE_KEYS = frozenset({"rubric", "pass_score", "floors", "model"})


def read_jade(value: object, directory: Path) -> JadeSettings | None:
    """Read the ``jade`` key of ``profile.yaml``.

    Args:
        value: Raw value of the key; absent is ``None``.
        directory: Profile directory that holds an optional rubric file.

    Returns:
        Gate settings, or ``None`` when the gate is disabled.

    Raises:
        ProfileError: The value is neither a bool nor a mapping, or one of its
            overrides is invalid.
    """
    if value is None or value is False:
        return None
    if value is True:
        return JadeSettings()
    if not isinstance(value, Mapping):
        raise ProfileError(f"jade должен быть true, false или словарём: {value!r}")
    unknown = sorted(str(key) for key in value if key not in _JADE_KEYS)
    if unknown:
        raise ProfileError(f"неизвестные ключи jade: {', '.join(unknown)}")
    return JadeSettings(
        rubric=_jade_rubric(value.get("rubric"), directory),
        pass_score=_jade_pass_score(value.get("pass_score")),
        floors=_jade_floors(value.get("floors")),
        model=_jade_model(value.get("model")),
    )


def _jade_rubric(value: object, directory: Path) -> str | None:
    """Read a profile rubric file; an absent value keeps the built-in rubric.

    Raises:
        ProfileError: The name is not a relative file inside the profile
            directory, the file is missing, unreadable or blank.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProfileError(f"jade.rubric должен быть именем файла: {value!r}")
    name = value.strip()
    if not name:
        raise ProfileError("jade.rubric не может быть пустым")
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ProfileError(f"jade.rubric должен быть относительно каталога профиля: {name}")
    path = directory / relative
    if not path.is_file():
        raise ProfileError(f"нет файла рубрики Jade: {path}")
    root = directory.resolve()
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as ex:
        raise ProfileError(f"не удалось разрешить рубрику Jade {path}: {ex}") from ex
    if not resolved.is_relative_to(root):
        raise ProfileError(f"jade.rubric выходит за каталог профиля: {name}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(f"не удалось прочитать рубрику Jade {path}: {ex}") from ex
    if not text.strip():
        raise ProfileError(f"пустая рубрика Jade: {path}")
    return text.strip()


def _jade_pass_score(value: object) -> int:
    """Return the profile threshold or the shared default.

    Raises:
        ProfileError: The value is not an integer in ``0..100``.
    """
    if value is None:
        return PASS_SCORE
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ProfileError(f"jade.pass_score должен быть целым 0–100: {value!r}")
    return value


def _jade_floors(value: object) -> Mapping[str, int]:
    """Merge profile floors over the shared defaults.

    Raises:
        ProfileError: The value is not a mapping, names an unknown criterion
            or holds a non-integer outside ``0..10``.
    """
    if value is None:
        return FLOORS
    if not isinstance(value, Mapping):
        raise ProfileError(f"jade.floors должен быть словарём: {value!r}")
    floors = dict(FLOORS)
    for raw_name, raw_value in value.items():
        name = str(raw_name)
        if name not in CRITERIA:
            raise ProfileError(f"неизвестный критерий jade.floors: {name}")
        if (
            isinstance(raw_value, bool)
            or not isinstance(raw_value, int)
            or not 0 <= raw_value <= 10
        ):
            raise ProfileError(f"jade.floors.{name} должен быть целым 0–10: {raw_value!r}")
        floors[name] = raw_value
    return floors


def _jade_model(value: object) -> str | None:
    """Return the profile judge model; an absent value keeps the global one.

    Raises:
        ProfileError: The value is not a non-blank string.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProfileError(f"jade.model должен быть строкой: {value!r}")
    model = value.strip()
    if not model:
        raise ProfileError("jade.model не может быть пустым")
    return model
