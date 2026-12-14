"""Read, migrate and write the explicit title policy of active profiles.

The migration changes only ``delivery.title`` of the four named profiles and
keeps every other field of ``profile.yaml`` intact. It is idempotent: a second
apply finds the target state and rewrites nothing.
"""

from __future__ import annotations

import io
import os
import shutil
from collections.abc import MutableMapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.contracts import (
    TITLE_CONTRACTS,
    ContractAction,
    ContractPlan,
)
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.services.titles import GENERAL_TITLE_RULES
from content_factory.utils.profiles import read_profile_delivery

_PROFILE_FILENAME = "profile.yaml"
_MISSING = object()
_TITLE_SETTINGS = ("value", "model", "rules")


def build_contract_plan(profiles_dir: Path, *, model: str) -> ContractPlan:
    """Build the title policy plan of the four active profiles.

    Every profile is read and validated against its target title mode, but
    nothing is written. A missing profile, a missing fixed value or a profile
    that stays invalid after the migration becomes a blocked action instead of
    stopping the whole plan.

    Args:
        profiles_dir: Directory that holds the profile folders, usually
            ``app_data/profiles``.
        model: Title model written into a generated profile, from
            ``TITLES_MODEL``.

    Returns:
        Plan with one action per named profile.

    Raises:
        ProfileError: The profiles directory does not exist.
    """
    if not profiles_dir.is_dir():
        raise ProfileError(f"каталог профилей не найден: {profiles_dir}")
    plan = ContractPlan(profiles_dir=profiles_dir)
    for contract in TITLE_CONTRACTS:
        plan.actions.append(_plan_action(profiles_dir, contract.profile_id, contract.mode, model))
    return plan


def apply_contract_plan(plan: ContractPlan) -> tuple[str, ...]:
    """Write every planned profile after the whole plan validated.

    The new content of each profile is staged into a temporary file next to
    the target first, so a serialization or write error removes the staged
    files and leaves every profile untouched. Only then the staged files
    replace their targets one by one.

    Args:
        plan: Plan built by :func:`build_contract_plan`.

    Returns:
        Profile ids that were rewritten, in plan order.

    Raises:
        ProfileError: The plan has blocked profiles or a staged write fails.
    """
    if plan.errors:
        raise ProfileError("apply запрещён, сначала устраните ошибки: " + "; ".join(plan.errors))
    updates = [action for action in plan.actions if action.status == "update"]
    if not updates:
        return ()
    staged: list[tuple[ContractAction, Path]] = []
    try:
        for action in updates:
            if action.data is None:
                raise ProfileError(f"нет данных для обновления профиля {action.profile_id}")
            text = _serialize(action.data, action.path)
            staged.append((action, _stage(action.path, text)))
        for action, temporary in staged:
            temporary.replace(action.path)
    except OSError as ex:
        raise ProfileError(f"не удалось записать профили: {ex}") from ex
    finally:
        for _, temporary in staged:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return tuple(action.profile_id for action in updates)


def _plan_action(
    profiles_dir: Path,
    profile_id: str,
    mode: TitleMode,
    model: str,
) -> ContractAction:
    """Read one profile and compare its current title policy with the target."""
    path = profiles_dir / profile_id / _PROFILE_FILENAME
    if not path.is_file():
        return ContractAction(
            profile_id,
            path,
            mode,
            "blocked",
            reason=f"профиль {profile_id} не найден: {path}",
        )
    try:
        data = _load_profile_data(path, profile_id)
        current = _current_title(data)
        _write_title(data, profile_id, mode, model)
        read_profile_delivery(data, profile_id)
    except ProfileError as ex:
        return ContractAction(profile_id, path, mode, "blocked", reason=str(ex))
    if _current_title(data) == current:
        return ContractAction(profile_id, path, mode, "unchanged", data=data)
    return ContractAction(profile_id, path, mode, "update", data=data)


def _current_title(data: dict[str, Any]) -> dict[Any, Any] | None:
    """Return a plain copy of the current ``delivery.title`` mapping."""
    delivery = data.get("delivery")
    if not isinstance(delivery, MutableMapping):
        return None
    title = delivery.get("title")
    if not isinstance(title, MutableMapping):
        return None
    return dict(title)


def _write_title(
    data: dict[str, Any],
    profile_id: str,
    mode: TitleMode,
    model: str,
) -> None:
    """Rewrite ``delivery.title`` of one profile for its target mode."""
    title = _title_block(data, profile_id)
    if mode is TitleMode.FIXED:
        _write_fixed(title, profile_id)
    elif mode is TitleMode.GENERATED:
        _write_generated(title, profile_id, model)
    else:
        _write_none(title)


def _title_block(data: dict[str, Any], profile_id: str) -> MutableMapping[str, Any]:
    """Return the mutable ``delivery.title`` mapping, creating missing blocks."""
    delivery = data.get("delivery")
    if delivery is None:
        delivery = CommentedMap()
        data["delivery"] = delivery
    if not isinstance(delivery, MutableMapping):
        raise ProfileError(f"в профиле {profile_id} delivery должен быть словарём")
    title = delivery.get("title")
    if title is None:
        title = CommentedMap()
        delivery["title"] = title
    if not isinstance(title, MutableMapping):
        raise ProfileError(f"в профиле {profile_id} delivery.title должен быть словарём")
    return title


def _write_fixed(title: MutableMapping[str, Any], profile_id: str) -> None:
    """Keep the existing fixed value and drop the fields of other modes."""
    value = title.get("value")
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(
            f"в профиле {profile_id} нет непустого delivery.title.value: название не выдумывается"
        )
    title["mode"] = TitleMode.FIXED.value
    title.pop("model", None)
    title.pop("rules", None)


def _write_generated(
    title: MutableMapping[str, Any],
    profile_id: str,
    model: str,
) -> None:
    """Declare generated titles without overwriting an explicit other mode."""
    current = title.get("mode", _MISSING)
    if current is not _MISSING and current is not None:
        if _read_mode(current, profile_id) is not TitleMode.GENERATED:
            return
    else:
        title["mode"] = TitleMode.GENERATED.value
    _fill_missing(title, "model", model)
    _fill_missing(title, "rules", GENERAL_TITLE_RULES)


def _write_none(title: MutableMapping[str, Any]) -> None:
    """Declare no titles and remove every setting of another mode."""
    title["mode"] = TitleMode.NONE.value
    for key in _TITLE_SETTINGS:
        title.pop(key, None)


def _read_mode(raw: object, profile_id: str) -> TitleMode:
    """Return a known title mode of an explicit ``mode`` value."""
    if not isinstance(raw, str):
        raise ProfileError(f"в профиле {profile_id} неизвестный режим названия: {raw!r}")
    try:
        return TitleMode(raw)
    except ValueError as ex:
        raise ProfileError(f"в профиле {profile_id} неизвестный режим названия: {raw!r}") from ex


def _fill_missing(title: MutableMapping[str, Any], key: str, value: str) -> None:
    """Write a generated setting only when the profile does not carry it."""
    current = title.get(key)
    if current is None or (isinstance(current, str) and not current.strip()):
        title[key] = value


def _yaml() -> YAML:
    """Build the round-trip YAML codec shared by read and write."""
    codec = YAML(typ="rt")
    codec.preserve_quotes = True
    codec.width = 4096
    return codec


def _load_profile_data(path: Path, profile_id: str) -> dict[str, Any]:
    """Read one profile YAML while keeping comments, key order and quotes."""
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = _yaml().load(stream)
    except OSError as ex:
        raise ProfileError(f"не удалось прочитать профиль {profile_id} ({path}): {ex}") from ex
    except UnicodeError as ex:
        raise ProfileError(f"профиль {profile_id} не в UTF-8 ({path}): {ex}") from ex
    except YAMLError as ex:
        raise ProfileError(f"не удалось разобрать профиль {profile_id} ({path}): {ex}") from ex
    if not isinstance(data, dict):
        raise ProfileError(f"profile.yaml профиля {profile_id} должен быть словарём: {path}")
    return data


def _serialize(data: dict[str, Any], path: Path) -> str:
    """Serialize one profile back to round-trip YAML text."""
    stream = io.StringIO()
    try:
        _yaml().dump(data, stream)
    except YAMLError as ex:
        raise ProfileError(f"не удалось сериализовать {path}: {ex}") from ex
    return stream.getvalue()


def _stage(path: Path, text: str) -> Path:
    """Write the new profile content next to the target, keeping its mode."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        if path.exists():
            shutil.copymode(path, temporary)
    except OSError:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    return temporary


__all__ = ["apply_contract_plan", "build_contract_plan"]
