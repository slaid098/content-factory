"""Shared builders for supplier registry and API tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import SUPPLIERS_DIR


def supplier_payload(
    *,
    description: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a base supplier YAML payload."""
    payload: dict[str, Any] = {}
    if description is not None:
        payload["description"] = description
    if extra:
        payload.update(extra)
    return payload


def write_supplier_yaml(
    data_dir: Path,
    supplier_id: str,
    payload: Any,
    *,
    filename: str = "supplier.yaml",
) -> Path:
    """Write raw YAML (or text) into ``suppliers/<id>/<filename>``."""
    directory = data_dir / SUPPLIERS_DIR / supplier_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    return path


def add_supplier(
    data_dir: Path,
    supplier_id: str = "feed",
    *,
    description: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Create a complete supplier under ``data_dir/suppliers/<id>``."""
    write_supplier_yaml(
        data_dir,
        supplier_id,
        supplier_payload(description=description, extra=extra),
    )
    return data_dir / SUPPLIERS_DIR / supplier_id


__all__ = [
    "add_supplier",
    "supplier_payload",
    "write_supplier_yaml",
]
