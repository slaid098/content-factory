"""Helpers of the server-only supplier flow tests."""

from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType


def imported_modules(module: ModuleType) -> set[str]:
    """Return every module name imported directly by one source file."""
    source = Path(module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def source_text(module: ModuleType) -> str:
    """Return the source of one module."""
    return Path(module.__file__).read_text(encoding="utf-8").lower()
