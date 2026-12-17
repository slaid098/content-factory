"""Unified read model of profile prompt roles and cards.

The profile files stay the source of truth: legacy profiles are migrated on
read, without rewriting their prompt files. ``prompts.yaml`` may add explicit
cards for a role (multiple text cards, image prompts or QA rubrics); when it
does not define a role, the helper falls back to the existing file layout:

* ``text`` — ``prompts.yaml`` or ``text_prompt.txt``;
* ``video`` — ``looks.yaml`` rendered with the scene template from
  ``prompt_template.txt`` / ``video_prompt.txt``;
* ``image`` — ``prompts.yaml`` or ``image_prompt.txt`` (empty for card/photo);
* ``qa`` — ``prompts.yaml`` or the profile's Jade rubric / built-in rubric.

The module belongs to the cross-cutting ``utils`` layer so the API and the
generator read the same cards instead of parsing prompt files in two places.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import yaml

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import DEFAULT_RUBRIC, JadeSettings
from content_factory.schemas.profiles.prompt_library import LibraryCard, LibraryModifier
from content_factory.utils.prompts import (
    TEXT_PROMPT_FILENAME,
    card_prompt,
    read_text_prompt_file,
    write_text_file,
)

PROMPT_ROLES: tuple[str, ...] = ("text", "video", "image", "qa")
LIBRARY_FILENAME = "prompts.yaml"
IMAGE_PROMPT_FILENAME = "image_prompt.txt"
NEGATIVE_PROMPT_FILENAME = "negative_prompt.txt"

_CARD_BODY_KEYS = ("body", "prompt", "text", "content")
_CARD_TITLE_KEYS = ("title", "name", "label")
_CARD_DESCRIPTION_KEYS = ("description", "summary")
_CARD_ID_KEYS = ("id",)
_RESERVED_LOOK_KEYS = frozenset({"id", "title", "name", "description", "summary"})


class _LookLike(Protocol):
    """Appearance card fields the video-card view reads."""

    @property
    def id(self) -> str:
        """Stable look identifier."""
        ...

    @property
    def values(self) -> Mapping[str, object]:
        """Raw look fields."""
        ...

    @property
    def prompt(self) -> str | None:
        """Prompt override, or ``None`` for the scene template."""
        ...


def read_library_role(directory: Path, role: str) -> tuple[LibraryCard, ...]:
    """Read explicit cards of one role from ``prompts.yaml`` when present.

    Supported shapes are a top-level role list, ``roles.<role>`` and
    ``prompts.<role>``; a role value may be the card list itself or a mapping
    with a ``cards`` list. Card body keys ``body``, ``prompt``, ``text`` and
    ``content`` are accepted for compatibility with external edits.

    Args:
        directory: Profile directory.
        role: One of :data:`PROMPT_ROLES`.

    Returns:
        Parsed cards in file order; an absent file or role yields an empty
        tuple.

    Raises:
        ProfileError: The file is unreadable, malformed or one of its cards
            has no id/body or repeats an id.
    """
    path = directory / LIBRARY_FILENAME
    if not path.is_file():
        return ()
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    try:
        payload: Any = yaml.safe_load(raw)
    except yaml.YAMLError as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    if payload is None:
        return ()
    if not isinstance(payload, Mapping):
        raise ProfileError(f"{LIBRARY_FILENAME} должен быть словарём: {path}")
    entries = _role_entries(payload, role)
    if entries is None:
        return ()
    return _parse_cards(entries, role, path)


def read_text_cards(directory: Path) -> tuple[LibraryCard, ...]:
    """Read the text role, migrating ``text_prompt.txt`` on read.

    Args:
        directory: Profile directory.

    Returns:
        Explicit cards of ``prompts.yaml`` or one card built from
        ``text_prompt.txt``.

    Raises:
        ProfileError: No text cards exist and ``text_prompt.txt`` is missing,
            unreadable or empty.
    """
    cards = read_library_role(directory, "text")
    if cards:
        return cards
    filename, text = read_text_prompt_file(directory)
    return (
        LibraryCard(
            id=Path(filename).stem,
            title="Основной текстовый промпт",
            description=_excerpt(text),
            body=text,
        ),
    )


def read_image_cards(directory: Path) -> tuple[LibraryCard, ...]:
    """Read the image role, migrating an optional ``image_prompt.txt``."""
    cards = read_library_role(directory, "image")
    if cards:
        return cards
    path = directory / IMAGE_PROMPT_FILENAME
    if not path.is_file():
        return ()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    if not text.strip():
        return ()
    return (
        LibraryCard(
            id=path.stem,
            title="Промпт изображения",
            description=_excerpt(text),
            body=text,
        ),
    )


def read_negative_prompt(directory: Path) -> str | None:
    """Read the optional negative prompt modifier without changing it."""
    path = directory / NEGATIVE_PROMPT_FILENAME
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    return text or None


def read_modifiers(directory: Path) -> tuple[LibraryModifier, ...]:
    """Return prompt modifiers of a profile, preserving the negative prompt."""
    negative = read_negative_prompt(directory)
    if negative is None:
        return ()
    return (
        LibraryModifier(
            id="negative_prompt",
            title="Негативный промпт",
            description="Исключающие слова для генерации изображения или видео",
            body=negative,
        ),
    )


def rubric_text(profile: Any, *, default: str = DEFAULT_RUBRIC) -> str:
    """Return the Jade rubric the profile uses, preferring a QA library card.

    An explicit QA card of ``prompts.yaml`` overrides the file-based sources.
    Otherwise a profile with its own rubric uses that text and every other
    profile falls back to *default* (the built-in rubric).
    """
    directory = getattr(profile, "dir", None)
    if isinstance(directory, Path):
        cards = read_library_role(directory, "qa")
        if cards:
            return cards[0].body.strip()
    settings: JadeSettings | None = getattr(profile, "jade", None)
    if settings is None:
        return default
    return settings.rubric or default


def video_cards_from_looks(
    looks: Sequence[_LookLike],
    template: str | None,
) -> tuple[LibraryCard, ...]:
    """Build video-role cards from loaded looks and the scene template.

    A look override is returned verbatim. Without a template (a programmatic
    script profile) the card body is the description of the look values, so
    the role still shows the actual cards instead of failing.
    """
    cards: list[LibraryCard] = []
    for look in looks:
        values = dict(look.values)
        title = _look_title(values, look.id)
        description = _look_description(values, look.id)
        if look.prompt is not None:
            body = look.prompt
        elif template is not None:
            body = card_prompt(template, look.values, None, random.Random(0))
        else:
            body = description
        cards.append(
            LibraryCard(
                id=look.id,
                title=title,
                description=description,
                body=body,
                values=values,
                overridden=look.prompt is not None,
            )
        )
    return tuple(cards)


def qa_card(body: str, *, custom: bool) -> LibraryCard:
    """Build the single QA role card of the Jade rubric in use."""
    return LibraryCard(
        id="jade",
        title="Jade",
        description=(
            "Пользовательская рубрика оценки текста Jade"
            if custom
            else "Встроенная рубрика оценки текста Jade"
        ),
        body=body,
    )


def _qa_custom_checks(checks: Iterable[Any]) -> tuple[Any, ...]:
    """Return declarative checks that add a QA prompt card besides Jade."""
    selected: list[Any] = []
    for check in checks:
        if isinstance(check, Mapping):
            kind = check.get("kind", "")
            check_id = check.get("id", "")
            enabled = check.get("enabled", True)
        else:
            kind = getattr(check, "kind", "")
            check_id = getattr(check, "id", "")
            enabled = getattr(check, "enabled", True)
        if enabled is False:
            continue
        if str(kind) in {"clef", "llm"} and str(check_id) != "jade":
            selected.append(check)
    return tuple(selected)


def qa_role_parts(
    directory: Path, checks: Iterable[Any]
) -> tuple[tuple[LibraryCard, ...], tuple[Any, ...]]:
    """Return explicit QA cards and the custom checks adding QA cards.

    Explicit QA cards from ``prompts.yaml`` replace the one base Jade card;
    without them the caller adds one Jade card. Every custom Clef or LLM
    check without the id ``jade`` adds one more card.
    """
    return read_library_role(directory, "qa"), _qa_custom_checks(checks)


def qa_card_count(directory: Path, checks: Iterable[Any]) -> int:
    """Count QA role cards the same way the QA role builds them."""
    library, custom_checks = qa_role_parts(directory, checks)
    base = len(library) if library else 1
    return base + len(custom_checks)


def write_text_card(directory: Path, text: str) -> str:
    """Replace the primary text card in storage and return its file name.

    A profile with explicit ``prompts.yaml`` text cards updates the first card
    there; a legacy profile keeps writing ``text_prompt.txt``.
    """
    if read_library_role(directory, "text"):
        _write_first_library_card(directory, "text", text)
        return LIBRARY_FILENAME
    path = directory / TEXT_PROMPT_FILENAME
    write_text_file(path, text)
    return path.name


def _write_first_library_card(directory: Path, role: str, text: str) -> None:
    """Update the first card body of one role inside ``prompts.yaml``."""
    path = directory / LIBRARY_FILENAME
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    card = _first_card_mapping(payload, role)
    if card is None:
        raise ProfileError(f"в {LIBRARY_FILENAME} нет карточки роли {role}: {path}")
    body_key = next((key for key in _CARD_BODY_KEYS if key in card), "body")
    card[body_key] = text
    dump = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    write_text_file(path, dump)


def _first_card_mapping(payload: Any, role: str) -> dict[str, Any] | None:
    """Return the first card mapping of a role inside a loaded YAML document."""
    if not isinstance(payload, Mapping):
        return None
    container = _role_container(payload, role)
    if container is None:
        return None
    if isinstance(container, dict) and any(key in container for key in _CARD_BODY_KEYS):
        return container
    if isinstance(container, Mapping):
        for key in ("cards", "items"):
            items = container.get(key)
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
        if container:
            first = next(iter(container.values()))
            return first if isinstance(first, dict) else None
    if isinstance(container, list) and container:
        first = container[0]
        return first if isinstance(first, dict) else None
    return None


def _role_entries(payload: Mapping[str, Any], role: str) -> Any:
    """Extract the raw role value from supported document shapes."""
    container = _role_container(payload, role)
    if container is None:
        return None
    if isinstance(container, Mapping):
        if "cards" in container:
            return container["cards"]
        if "items" in container:
            return container["items"]
        if any(key in container for key in (*_CARD_BODY_KEYS, *_CARD_TITLE_KEYS)):
            return container
        if all(isinstance(value, Mapping) for value in container.values()) and container:
            return [
                {"id": key, **dict(value)}
                for key, value in container.items()
                if isinstance(value, Mapping)
            ]
    return container


def _role_container(payload: Mapping[str, Any], role: str) -> Any:
    """Find the role key in ``roles``, top-level or ``prompts`` mappings."""
    nested = payload.get("roles")
    if isinstance(nested, Mapping) and role in nested:
        return nested[role]
    if role in payload:
        return payload[role]
    prompts = payload.get("prompts")
    if isinstance(prompts, Mapping) and role in prompts:
        return prompts[role]
    cards = payload.get("cards")
    if isinstance(cards, Mapping) and role in cards:
        return cards[role]
    return None


def _parse_cards(entries: Any, role: str, path: Path) -> tuple[LibraryCard, ...]:
    """Validate and convert raw card entries of one role."""
    if isinstance(entries, str):
        entries = [{"id": role, "body": entries}]
    elif isinstance(entries, Mapping):
        entries = [entries]
    if not isinstance(entries, list):
        raise ProfileError(f"роль {role} в {path.name} должна быть списком карточек")
    cards: list[LibraryCard] = []
    seen: set[str] = set()
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, Mapping):
            raise ProfileError(f"карточка роли {role} в {path.name} должна быть словарём")
        body = _first_text(item, _CARD_BODY_KEYS)
        if body is None or not body.strip():
            raise ProfileError(f"у карточки роли {role} в {path.name} пустое тело")
        raw_id = _first_text(item, _CARD_ID_KEYS)
        card_id = raw_id.strip() if raw_id is not None and raw_id.strip() else f"{role}_{index:02d}"
        if card_id in seen:
            raise ProfileError(f"повтор id карточки {card_id} в {path.name}")
        seen.add(card_id)
        title = _first_text(item, _CARD_TITLE_KEYS) or f"Карточка {card_id}"
        description = _first_text(item, _CARD_DESCRIPTION_KEYS) or _excerpt(body)
        cards.append(
            LibraryCard(
                id=card_id,
                title=title.strip(),
                description=_truncate(description.strip(), 200),
                body=body,
            )
        )
    return tuple(cards)


def _first_text(item: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    """Return the first non-blank string among *keys*."""
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _look_title(values: Mapping[str, object], look_id: str) -> str:
    """Return the display title of a look card."""
    for key in _CARD_TITLE_KEYS:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"Карточка {look_id}"


def _look_description(values: Mapping[str, object], look_id: str) -> str:
    """Return a short description of a look card from its actual values."""
    for key in _CARD_DESCRIPTION_KEYS:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return _truncate(value.strip(), 200)
    parts = [
        f"{key}: {value}"
        for key, value in values.items()
        if key not in _RESERVED_LOOK_KEYS and value is not None and str(value).strip()
    ]
    if not parts:
        return f"Видео-карточка {look_id}"
    return _truncate("; ".join(parts), 200)


def _excerpt(text: str, limit: int = 120) -> str:
    """Return a one-line prompt excerpt for a card description."""
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if not line:
        return "Пустой промпт"
    return _truncate(line, limit)


def _truncate(text: str, limit: int) -> str:
    """Cut *text* to *limit* characters with an ellipsis."""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


__all__ = [
    "IMAGE_PROMPT_FILENAME",
    "LIBRARY_FILENAME",
    "NEGATIVE_PROMPT_FILENAME",
    "PROMPT_ROLES",
    "qa_card",
    "qa_card_count",
    "qa_role_parts",
    "read_image_cards",
    "read_library_role",
    "read_modifiers",
    "read_negative_prompt",
    "read_text_cards",
    "rubric_text",
    "video_cards_from_looks",
    "write_text_card",
]
