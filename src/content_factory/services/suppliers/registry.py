"""Registry of suppliers backed by ``data_dir/suppliers/<id>/supplier.yaml``.

A supplier is a directory with a strict YAML contract: refill goal, threshold
and a non-empty recipe whose every variant ends with the ``stash`` cube.
Broken suppliers are skipped by :func:`list_suppliers` so one bad directory
never hides the rest, while :func:`get_supplier` reports the error.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from content_factory.constants import SUPPLIERS_DIR
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.cubes.recipe import RecipeVariant
from content_factory.schemas.suppliers.registry import (
    SUPPLIER_ID_RE,
    SupplierInfo,
    is_safe_supplier_id,
    parse_supplier_owner,
    require_supplier_id,
    supplier_id_from_owner,
    supplier_owner_id,
)
from content_factory.services.cubes import CubeRegistry, read_variants

SUPPLIER_FILENAME = "supplier.yaml"
_ALLOWED_KEYS = frozenset({"target", "refill_at", "recipe", "description"})
_RECIPE_KEYS = frozenset({"variants"})


def get_supplier(
    data_dir: Path,
    supplier_id: str,
    *,
    cubes: CubeRegistry | None = None,
) -> SupplierInfo:
    """Read and validate one supplier by id.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.
        cubes: Optional cube registry for recipe validation.

    Returns:
        Validated supplier fields and recipe variants.

    Raises:
        SupplierError: The id is unsafe, the supplier is missing, its directory
            or YAML escapes the suppliers root, or the YAML violates the
            strict supplier contract.
    """
    sid = require_supplier_id(supplier_id)
    root_path = data_dir / SUPPLIERS_DIR
    if root_path.is_symlink():
        raise SupplierError(f"каталог поставщиков не может быть symlink: {root_path}")
    root = root_path.resolve()
    directory = root_path / sid
    if directory.is_symlink():
        raise SupplierError(f"каталог поставщика не может быть symlink: {directory}")
    if not directory.is_dir():
        raise SupplierError(f"поставщик не найден: {sid}")
    resolved_dir = directory.resolve()
    if resolved_dir.parent != root or resolved_dir.name != sid:
        raise SupplierError(f"каталог поставщика выходит за {root_path}: {directory}")
    yaml_path = directory / SUPPLIER_FILENAME
    if yaml_path.is_symlink() or not yaml_path.is_file():
        raise SupplierError(f"у поставщика {sid} нет файла {SUPPLIER_FILENAME}")
    if yaml_path.resolve().parent != resolved_dir:
        raise SupplierError(f"файл {SUPPLIER_FILENAME} выходит за каталог поставщика {sid}")
    data = _read_yaml(yaml_path)
    target, refill_at, description, variants = _parse_supplier(data, sid, directory, cubes=cubes)
    return SupplierInfo(
        id=sid,
        directory=directory,
        variants=variants,
        target=target,
        refill_at=refill_at,
        description=description,
    )


def list_suppliers(
    data_dir: Path,
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[SupplierInfo, ...]:
    """List valid suppliers in id order, skipping broken directories.

    A missing suppliers root yields an empty tuple. A broken or unsafe
    supplier is logged and skipped; the remaining suppliers stay available.
    """
    root = data_dir / SUPPLIERS_DIR
    if root.is_symlink():
        logger.bind(path=str(root)).warning("Каталог поставщиков является symlink и пропущен")
        return ()
    if not root.exists():
        return ()
    if not root.is_dir():
        logger.bind(path=str(root)).warning("Путь реестра поставщиков не является каталогом")
        return ()
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError as ex:
        logger.bind(path=str(root), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать каталог поставщиков"
        )
        return ()
    suppliers: list[SupplierInfo] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            logger.bind(path=str(entry)).warning("Поставщик {} пропущен: не каталог", entry.name)
            continue
        try:
            suppliers.append(get_supplier(data_dir, entry.name, cubes=cubes))
        except SupplierError as ex:
            logger.bind(supplier=entry.name, error=ex, error_type=type(ex).__name__).warning(
                "Поставщик {} пропущен: {}", entry.name, ex
            )
    return tuple(suppliers)


def _read_yaml(path: Path) -> Mapping[str, Any]:
    """Read ``supplier.yaml`` as a mapping."""
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as ex:
        raise SupplierError(f"не удалось прочитать {path}: файл не в UTF-8") from ex
    except OSError as ex:
        raise SupplierError(f"не удалось прочитать {path}: {ex}") from ex
    except yaml.YAMLError as ex:
        raise SupplierError(f"не удалось разобрать {path}: {ex}") from ex
    if not isinstance(payload, dict):
        raise SupplierError(f"{SUPPLIER_FILENAME} должен быть словарём: {path}")
    return payload


def _parse_supplier(
    data: Mapping[str, Any],
    supplier_id: str,
    directory: Path,
    *,
    cubes: CubeRegistry | None,
) -> tuple[int, int, str | None, Mapping[str, RecipeVariant]]:
    """Validate the strict supplier YAML contract and its recipe."""
    if "production" in data:
        raise SupplierError(f"поставщик {supplier_id}: production запрещён")
    extra = sorted(str(key) for key in data if key not in _ALLOWED_KEYS)
    if extra:
        raise SupplierError(f"поставщик {supplier_id}: лишние ключи {', '.join(extra)}")
    if "target" not in data:
        raise SupplierError(f"поставщик {supplier_id}: нет ключа target")
    if "refill_at" not in data:
        raise SupplierError(f"поставщик {supplier_id}: нет ключа refill_at")
    target = _positive_int(data["target"], "target", supplier_id)
    refill_at = _non_negative_int(data["refill_at"], "refill_at", supplier_id)
    if refill_at >= target:
        raise SupplierError(
            f"поставщик {supplier_id}: refill_at ({refill_at}) должен быть меньше target ({target})"
        )
    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise SupplierError(f"поставщик {supplier_id}: description должен быть строкой")
    if "recipe" not in data:
        raise SupplierError(f"поставщик {supplier_id}: нет ключа recipe")
    recipe = data["recipe"]
    if not isinstance(recipe, Mapping):
        raise SupplierError(f"поставщик {supplier_id}: recipe должен быть словарём")
    extra_recipe = sorted(str(key) for key in recipe if key not in _RECIPE_KEYS)
    if extra_recipe:
        raise SupplierError(
            f"поставщик {supplier_id}: в recipe лишние ключи {', '.join(extra_recipe)}"
        )
    if "variants" not in recipe:
        raise SupplierError(f"поставщик {supplier_id}: нет recipe.variants")
    raw_variants = recipe["variants"]
    if not isinstance(raw_variants, Mapping) or not raw_variants:
        raise SupplierError(
            f"поставщик {supplier_id}: recipe.variants должен быть непустым словарём"
        )
    try:
        variants = read_variants({"recipe": {"variants": raw_variants}}, directory, cubes=cubes)
    except ProfileError as ex:
        raise SupplierError(f"поставщик {supplier_id}: неверный рецепт: {ex}") from ex
    if not variants:
        raise SupplierError(f"поставщик {supplier_id}: recipe.variants не содержит вариантов")
    _validate_stash_tail(variants, supplier_id)
    ordered = {variant.id: variant for variant in variants}
    return target, refill_at, description, ordered


def _positive_int(value: object, label: str, supplier_id: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SupplierError(f"поставщик {supplier_id}: {label} должен быть целым >= 1")
    return value


def _non_negative_int(value: object, label: str, supplier_id: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SupplierError(f"поставщик {supplier_id}: {label} должен быть целым >= 0")
    return value


def _validate_stash_tail(variants: tuple[RecipeVariant, ...], supplier_id: str) -> None:
    """Require the final step of every variant to stash the same supplier/type."""
    for variant in variants:
        last = variant.steps[-1]
        if last.cube != "stash":
            raise SupplierError(
                f"поставщик {supplier_id}: последний шаг варианта {variant.id!r} должен быть stash"
            )
        config = last.config
        if config.get("supplier_id") != supplier_id:
            raise SupplierError(
                f"поставщик {supplier_id}: stash варианта {variant.id!r} должен иметь "
                f"supplier_id={supplier_id!r}"
            )
        if config.get("type") != variant.type.value:
            raise SupplierError(
                f"поставщик {supplier_id}: stash варианта {variant.id!r} должен иметь "
                f"type={variant.type.value!r}"
            )


__all__ = [
    "SUPPLIER_FILENAME",
    "SUPPLIER_ID_RE",
    "SupplierInfo",
    "get_supplier",
    "is_safe_supplier_id",
    "list_suppliers",
    "parse_supplier_owner",
    "require_supplier_id",
    "supplier_id_from_owner",
    "supplier_owner_id",
]
