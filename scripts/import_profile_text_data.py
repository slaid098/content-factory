#!/usr/bin/env python3
"""One-shot import of profile prompts, checks, topics and titles into the database.

Run inside the api container:

    python scripts/import_profile_text_data.py --data-dir /app/app_data

The command reads the profile files without changing them, indexes a missing
profile in the registry and writes the text data idempotently: a repeated run
adds no duplicates and no prompt versions when the content is unchanged. With
``--dry-run`` nothing is written.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.profile_text import (
    record_title,
    upsert_check,
    upsert_prompt,
    upsert_text_settings,
    upsert_topics,
)
from content_factory.db.profiles import get_registry_profile
from content_factory.exceptions.errors import ConfigError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import (
    CRITERIA,
    DEFAULT_RUBRIC,
    FLOORS,
    PASS_SCORE,
)
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.profiles.registry import index_profile, is_storage_profile_id

_DEFAULT_DATA_DIR = "/app/app_data"
_DEFAULT_PROFILES = (
    "psychology/profile_9",
    "dating/profile_1",
    "dating/profile_2",
)
_TOPIC_PROFILES = frozenset({"psychology/profile_9"})
_TOPIC_MARKER = "ТЕМА ЭТОГО ВАРИАНТА"
_TOPIC_PLACEHOLDER = "{{topic}}"
_JUDGE_MODEL = "deepseek-v4.1-flash"
_PROMPT_TITLE = "Основной текстовый промпт"
_DESCRIPTION_LIMIT = 120
_SPIN_GROUP = re.compile(r"\{[^{}]*\|[^{}]*\}")
_LOGIC_RUBRIC = "\n".join(
    (
        "Ты — редактор-логик. Оцениваешь текст карточки по смыслу, логике и "
        "соответствию теме; стиль и форму не оцениваешь — это делает отдельный редактор.",
        "Оценивай по 4 критериям от 0 до 10:",
        "- theme — соответствие теме: текст раскрывает именно выбранную тему, "
        "не подменяет её соседней и не уходит в сторону.",
        "- logic — логика и связность: пункты связаны между собой, не противоречат "
        "друг другу, выводы следуют из сказанного.",
        "- meaning — смысл и польза: у текста есть ясная мысль, читатель понимает, "
        "что замечать или делать; нет пустых обобщений и клише.",
        "- concrete — конкретика: узнаваемые ситуации, детали, примеры, а не абстрактные лозунги.",
        "Шкала:",
        "- 9–10 — критерий раскрыт полностью, придраться не к чему.",
        "- 7–8 — хорошо, мелкие недочёты не мешают смыслу.",
        "- 5–6 — заметные пробелы: мысль размыта или логика провисает.",
        "- 3–4 — критерий почти не выполнен.",
        "- 0–2 — грубое нарушение или бессмыслица.",
        "Верни строго один JSON без пояснений вокруг: "
        '{"scores": {"theme": число, "logic": число, "meaning": число, '
        '"concrete": число}, "reasons": {"theme": "строка", "logic": "строка", '
        '"meaning": "строка", "concrete": "строка"}}.',
    )
)


class _ImportError(Exception):
    """A profile cannot be imported because its files are incomplete."""


@dataclass(frozen=True, slots=True)
class _Plan:
    """Parsed files of one profile, ready to be written to the database."""

    profile_id: str
    prompt_body: str
    prompt_title: str
    prompt_description: str
    topics: tuple[str, ...]
    checks: tuple[tuple[int, ProfileCheck], ...]
    writer_model: str | None
    writer_reasoning_effort: str | None
    titles: tuple[str, ...]


def _parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Import profile prompts, checks, topics and titles into the database.",
    )
    parser.add_argument(
        "--data-dir",
        default=_DEFAULT_DATA_DIR,
        help=f"runtime data directory (default: {_DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--profile",
        action="append",
        help="profile id to import; repeatable, defaults to the three active profiles",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and print the plan without writing anything",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the import CLI and return a process exit code."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as ex:
        return 0 if ex.code is None else int(ex.code)
    data_dir = Path(args.data_dir).expanduser()
    profile_ids = tuple(args.profile) if args.profile else _DEFAULT_PROFILES
    try:
        plans = tuple(_build_plan(data_dir, profile_id) for profile_id in profile_ids)
    except (
        _ImportError,
        ProfileError,
        OSError,
        UnicodeDecodeError,
        ValueError,
        yaml.YAMLError,
    ) as ex:
        print(f"импорт не выполнен: {ex}", file=sys.stderr)
        return 1
    if args.dry_run:
        for plan in plans:
            print(_plan_line(plan))
        return 0
    try:
        _apply_plans(data_dir, plans)
    except (
        ProfileError,
        DatabaseError,
        ConfigError,
        ValueError,
        OSError,
    ) as ex:
        print(f"импорт не выполнен: {ex}", file=sys.stderr)
        return 1
    for plan in plans:
        print(_plan_line(plan))
    return 0


def _apply_plans(data_dir: Path, plans: tuple[_Plan, ...]) -> None:
    """Resolve registry ids and write every parsed profile plan."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        canonical_ids: list[str] = []
        for plan in plans:
            row = get_registry_profile(connection, plan.profile_id)
            if row is None:
                info = index_profile(data_dir, plan.profile_id)
                canonical_ids.append(info.canonical_id or info.id)
            else:
                canonical_ids.append(row.canonical_id or row.profile_id)
        for plan, canonical in zip(plans, canonical_ids, strict=True):
            _apply_plan(connection, canonical, plan)
    finally:
        connection.close()


def _apply_plan(connection: Any, profile_id: str, plan: _Plan) -> None:
    """Write one profile plan to the database."""
    upsert_prompt(
        connection,
        profile_id,
        "text",
        "main",
        plan.prompt_body,
        title=plan.prompt_title,
        description=plan.prompt_description,
        position=0,
        enabled=True,
    )
    if plan.topics:
        upsert_topics(connection, profile_id, plan.topics)
    for position, check in plan.checks:
        upsert_check(connection, profile_id, check, position=position)
    upsert_text_settings(
        connection,
        profile_id,
        writer_model=plan.writer_model,
        writer_reasoning_effort=plan.writer_reasoning_effort,
        topic_window=50,
        title_window=50,
    )
    for title in plan.titles:
        record_title(connection, profile_id, title, "import")


def _build_plan(data_dir: Path, profile_id: str) -> _Plan:
    """Read and validate the files of one profile without touching the database."""
    if not is_storage_profile_id(profile_id):
        raise _ImportError(f"{profile_id}: небезопасный id профиля")
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    data = _read_yaml(directory / "profile.yaml", profile_id)
    prompt_text = _read_required(directory, "text_prompt.txt", profile_id)
    checks: tuple[tuple[int, ProfileCheck], ...]
    if profile_id in _TOPIC_PROFILES:
        body, topics = _split_topic_prompt(prompt_text, profile_id)
        rubric = _read_required(directory, "jade_rubric.txt", profile_id)
        checks = (
            (0, _jade_check(rubric, data, profile_id)),
            (1, _logic_check()),
        )
        writer_model = _optional_str(data.get("text_model"))
        writer_effort: str | None = "none"
        titles = _import_titles(directory, profile_id)
    else:
        body = prompt_text
        topics = ()
        checks = ((0, _jade_check(DEFAULT_RUBRIC, {}, profile_id)),)
        writer_model = None
        writer_effort = None
        titles = ()
    return _Plan(
        profile_id=profile_id,
        prompt_body=body,
        prompt_title=_PROMPT_TITLE,
        prompt_description=_excerpt(body),
        topics=topics,
        checks=checks,
        writer_model=writer_model,
        writer_reasoning_effort=writer_effort,
        titles=titles,
    )


def _split_topic_prompt(text: str, profile_id: str) -> tuple[str, tuple[str, ...]]:
    """Replace the topic spin group with ``{{topic}}`` and return the variants."""
    lines = text.splitlines(keepends=True)
    marker_index = next(
        (index for index, line in enumerate(lines) if _TOPIC_MARKER in line),
        None,
    )
    if marker_index is None:
        raise _ImportError(f"{profile_id}: не найден блок «{_TOPIC_MARKER}…» в text_prompt.txt")
    spin_index: int | None = None
    spin_match: re.Match[str] | None = None
    for index in range(marker_index + 1, len(lines)):
        match = _SPIN_GROUP.search(lines[index])
        if match is not None:
            spin_index = index
            spin_match = match
            break
    if spin_index is None or spin_match is None:
        raise _ImportError(f"{profile_id}: не найдена спин-группа тем в text_prompt.txt")
    inner = spin_match.group(0)[1:-1]
    variants: list[str] = []
    seen: set[str] = set()
    for raw in inner.split("|"):
        value = raw.strip()
        if not value or value in seen:
            continue
        seen.add(value)
        variants.append(value)
    if not variants:
        raise _ImportError(f"{profile_id}: спин-группа тем пуста в text_prompt.txt")
    line = lines[spin_index]
    start, end = spin_match.span()
    lines[spin_index] = f"{line[:start]}{_TOPIC_PLACEHOLDER}{line[end:]}"
    return "".join(lines), tuple(variants)


def _jade_check(
    rubric: str,
    data: Mapping[str, Any],
    profile_id: str,
) -> ProfileCheck:
    """Build the Jade judge check with floors and threshold from the profile."""
    floors = {str(key): int(value) for key, value in FLOORS.items()}
    pass_score = PASS_SCORE
    raw = data.get("jade")
    if isinstance(raw, Mapping):
        overrides = raw.get("floors")
        if isinstance(overrides, Mapping):
            for key, value in overrides.items():
                floors[str(key)] = int(value)
        score = raw.get("pass_score", PASS_SCORE)
        if isinstance(score, bool) or not isinstance(score, int):
            raise _ImportError(f"{profile_id}: jade.pass_score должен быть целым")
        pass_score = score
    return ProfileCheck(
        id="jade",
        kind="llm",
        enabled=True,
        stage="text",
        name="Jade",
        description="Проверка карточки текста судьёй Jade",
        model=_JUDGE_MODEL,
        reasoning_effort="high",
        prompt=rubric,
        criteria=CRITERIA,
        floors=floors,
        pass_score=pass_score,
    )


def _logic_check() -> ProfileCheck:
    """Build the meaning and logic check of the psychology profile."""
    return ProfileCheck(
        id="logic",
        kind="llm",
        enabled=True,
        stage="text",
        name="Логика и смысл",
        description="Проверка смысла, логики и соответствия теме",
        model=_JUDGE_MODEL,
        reasoning_effort="high",
        prompt=_LOGIC_RUBRIC,
        criteria=("theme", "logic", "meaning", "concrete"),
        floors={"theme": 7, "logic": 7, "meaning": 6, "concrete": 6},
        pass_score=80,
    )


def _import_titles(directory: Path, profile_id: str) -> tuple[str, ...]:
    """Read the anti-repeat title lines of the psychology profile."""
    raw = _read_required(directory, "anti_repeat.txt", profile_id)
    return tuple(line.strip() for line in raw.splitlines() if line.strip())


def _read_yaml(path: Path, profile_id: str) -> Mapping[str, Any]:
    """Read ``profile.yaml`` as a mapping."""
    if not path.is_file():
        raise _ImportError(f"{profile_id}: нет профиля {path}")
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as ex:
        raise _ImportError(f"{profile_id}: не удалось прочитать {path}: {ex}") from ex
    if not isinstance(payload, Mapping):
        raise _ImportError(f"{profile_id}: profile.yaml должен быть словарём")
    return payload


def _read_required(directory: Path, filename: str, profile_id: str) -> str:
    """Read a required UTF-8 file of one profile."""
    path = directory / filename
    if not path.is_file():
        raise _ImportError(f"{profile_id}: нет файла {filename}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise _ImportError(f"{profile_id}: не удалось прочитать {filename}: {ex}") from ex
    if not text.strip():
        raise _ImportError(f"{profile_id}: файл {filename} пуст")
    return text


def _optional_str(value: object) -> str | None:
    """Return a non-empty string value or ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _excerpt(text: str) -> str:
    """Return the first non-empty line of a prompt as a short description."""
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if len(line) <= _DESCRIPTION_LIMIT:
        return line
    return line[: _DESCRIPTION_LIMIT - 1].rstrip() + "…"


def _plan_line(plan: _Plan) -> str:
    """Render one operator-facing plan line."""
    return (
        f"{plan.profile_id}: prompt=1, topics={len(plan.topics)}, "
        f"checks={len(plan.checks)}, titles={len(plan.titles)}"
    )


if __name__ == "__main__":
    raise SystemExit(main())
