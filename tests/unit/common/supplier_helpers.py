"""Shared builders for supplier registry, tick and refill tests."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import SUPPLIERS_DIR


def make_variant(
    supplier_id: str,
    *,
    variant_id: str = "main",
    content_type: str = "video",
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build one valid supplier recipe variant ending with its stash step."""
    if steps is None:
        steps = [
            {"id": "llm_step", "cube": "llm", "inputs": {}, "config": {}},
            {"id": "local_step", "cube": "prompts", "inputs": {}, "config": {}},
            {
                "id": "stash",
                "cube": "stash",
                "inputs": {},
                "config": {"supplier_id": supplier_id, "type": content_type},
            },
        ]
    return {"type": content_type, "steps": deepcopy(steps)}


def default_variants(supplier_id: str) -> dict[str, Any]:
    """Return one default video variant of a supplier."""
    return {"main": make_variant(supplier_id)}


def supplier_payload(
    supplier_id: str = "feed",
    *,
    target: int | None = 10,
    refill_at: int | None = 2,
    variants: dict[str, Any] | None = None,
    description: str | None = None,
    extra: dict[str, Any] | None = None,
    recipe_extra: dict[str, Any] | None = None,
    include_recipe: bool = True,
) -> dict[str, Any]:
    """Build a base supplier YAML payload, omitting keys requested as ``None``."""
    payload: dict[str, Any] = {}
    if target is not None:
        payload["target"] = target
    if refill_at is not None:
        payload["refill_at"] = refill_at
    if description is not None:
        payload["description"] = description
    if include_recipe:
        recipe: dict[str, Any] = {
            "variants": variants if variants is not None else default_variants(supplier_id),
        }
        if recipe_extra:
            recipe.update(recipe_extra)
        payload["recipe"] = recipe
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
    target: int = 10,
    refill_at: int = 2,
    variants: dict[str, Any] | None = None,
    description: str | None = None,
    extra: dict[str, Any] | None = None,
    recipe_extra: dict[str, Any] | None = None,
) -> Path:
    """Create a complete supplier under ``data_dir/suppliers/<id>``."""
    payload = supplier_payload(
        supplier_id,
        target=target,
        refill_at=refill_at,
        variants=variants,
        description=description,
        extra=extra,
        recipe_extra=recipe_extra,
    )
    write_supplier_yaml(data_dir, supplier_id, payload)
    return data_dir / SUPPLIERS_DIR / supplier_id


__all__ = [
    "add_supplier",
    "default_variants",
    "make_variant",
    "supplier_payload",
    "write_supplier_yaml",
]
