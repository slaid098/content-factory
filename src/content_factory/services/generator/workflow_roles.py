"""ComfyUI node-role bindings loaded from JSON data.

Node IDs of a graph are data, not code: every workflow template carries a
mapping of semantic roles (``video_latent``, ``prompt``, ``sampler`` and so
on) to node IDs. Legacy templates without embedded roles use the shared
``data/workflow_roles.json`` resource.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from content_factory.exceptions.generator import ProfileError

_REQUIRED_ROLES: tuple[str, ...] = (
    "video_latent",
    "prompt",
    "conditioning",
    "sampler",
    "output",
)
_OPTIONAL_ROLES: tuple[str, ...] = ("audio_latent", "negative")
ROLES_PATH = Path(__file__).with_name("data") / "workflow_roles.json"


def validate_roles(raw: object) -> dict[str, str]:
    """Validate a raw role map and return only known roles.

    Args:
        raw: Role map loaded from JSON or passed by a caller.

    Returns:
        Mapping of known role names to non-empty string node IDs.

    Raises:
        ProfileError: The map is not an object, lacks an optional/required
            role or a node ID is not a non-empty string.
    """
    if not isinstance(raw, Mapping):
        raise ProfileError("карта ролей workflow должна быть объектом")
    roles: dict[str, str] = {}
    for role in (*_REQUIRED_ROLES, *_OPTIONAL_ROLES):
        if role not in raw:
            continue
        node = raw[role]
        if not isinstance(node, str) or not node:
            raise ProfileError(f"роль {role!r} должна быть строковым ID узла")
        roles[role] = node
    for role in _REQUIRED_ROLES:
        if role not in roles:
            raise ProfileError(f"в карте ролей workflow нет обязательной роли {role!r}")
    return roles


def load_roles(kind: str = "video") -> dict[str, str]:
    """Load shared node roles of *kind* from the packaged JSON resource.

    Raises:
        ProfileError: The resource is unreadable, malformed or lacks *kind*.
    """
    try:
        data = json.loads(ROLES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProfileError(f"не удалось прочитать роли workflow: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ProfileError("файл ролей workflow должен быть объектом")
    raw = data.get(kind)
    if raw is None:
        raise ProfileError(f"в данных ролей workflow нет набора {kind!r}")
    return validate_roles(raw)


def resolve_roles(kind: str, roles: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Return explicit roles or the shared roles of *kind*."""
    if roles is None:
        return load_roles(kind)
    return validate_roles(roles)
