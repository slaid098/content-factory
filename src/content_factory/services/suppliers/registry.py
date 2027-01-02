"""Registry of suppliers backed by ``data_dir/suppliers/<id>/supplier.yaml``.

A supplier is a directory with a strict YAML contract: only an optional
``description`` is read here. The generation goal, threshold and mode live in
the operational database, not in the supplier directory. Broken suppliers are
skipped by :func:`list_suppliers` so one bad directory never hides the rest,
while :func:`get_supplier` reports the error.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.constants import SUPPLIERS_DIR
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.suppliers.registry import (
    SUPPLIER_ID_RE,
    SupplierInfo,
    is_safe_supplier_id,
    parse_supplier_owner,
    require_supplier_id,
    supplier_id_from_owner,
    supplier_owner_id,
)
from content_factory.utils.filesystem import read_yaml_mapping

SUPPLIER_FILENAME = "supplier.yaml"
_ALLOWED_KEYS = frozenset({"description"})


def get_supplier(data_dir: Path, supplier_id: str) -> SupplierInfo:
    """Read and validate one supplier by id.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.

    Returns:
        Validated supplier fields.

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
    description = _parse_supplier(data, sid)
    return SupplierInfo(
        id=sid,
        directory=directory,
        description=description,
    )


def list_suppliers(data_dir: Path) -> tuple[SupplierInfo, ...]:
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
            suppliers.append(get_supplier(data_dir, entry.name))
        except SupplierError as ex:
            logger.bind(supplier=entry.name, error=ex, error_type=type(ex).__name__).warning(
                "Поставщик {} пропущен: {}", entry.name, ex
            )
    return tuple(suppliers)


def _read_yaml(path: Path) -> Mapping[str, Any]:
    """Read ``supplier.yaml`` as a mapping."""
    try:
        return read_yaml_mapping(path, SUPPLIER_FILENAME)
    except ValueError as ex:
        raise SupplierError(str(ex)) from ex


def _parse_supplier(data: Mapping[str, Any], supplier_id: str) -> str | None:
    """Validate the strict supplier YAML contract and return its description."""
    extra = sorted(str(key) for key in data if key not in _ALLOWED_KEYS)
    if extra:
        raise SupplierError(f"поставщик {supplier_id}: лишние ключи {', '.join(extra)}")
    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise SupplierError(f"поставщик {supplier_id}: description должен быть строкой")
    return description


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
