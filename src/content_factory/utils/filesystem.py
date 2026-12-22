"""Filesystem helpers shared by the capsules."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from loguru import logger


def child_directories(root: Path) -> list[Path]:
    """Return child directories in name order, logging a read error."""
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as ex:
        logger.bind().warning("Не удалось прочитать каталог {}: {}", root, ex)
        return []
    return [entry for entry in entries if entry.is_dir()]


def read_yaml_mapping(path: Path, filename: str) -> Mapping[str, Any]:
    """Read a YAML file and require a mapping at its root.

    Raises:
        ValueError: The file cannot be read, parsed, or is not a mapping.
    """
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as ex:
        raise ValueError(f"не удалось прочитать {path}: файл не в UTF-8") from ex
    except OSError as ex:
        raise ValueError(f"не удалось прочитать {path}: {ex}") from ex
    except yaml.YAMLError as ex:
        raise ValueError(f"не удалось разобрать {path}: {ex}") from ex
    if not isinstance(payload, dict):
        raise ValueError(f"{filename} должен быть словарём: {path}")
    return payload


__all__ = ["child_directories", "read_yaml_mapping"]
