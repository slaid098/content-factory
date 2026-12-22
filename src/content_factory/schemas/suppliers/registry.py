"""Registry DTO and identifiers of suppliers and their recipe variants."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.cubes.recipe import RecipeVariant
from content_factory.schemas.steps.catalog import RecipeStepBinding

SUPPLIER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
"""Safe supplier id: lowercase slug without path separators."""


@dataclass(frozen=True, slots=True)
class SupplierInfo:
    """One supplier from ``data_dir/suppliers/<id>/supplier.yaml``.

    ``variants`` maps the declared variant ids to their validated recipes in
    YAML declaration order. ``target`` and ``refill_at`` describe the raw pool
    refill goal of every variant.
    """

    id: str
    directory: Path
    variants: Mapping[str, RecipeVariant]
    target: int
    refill_at: int
    description: str | None = field(default=None)


@dataclass(frozen=True, slots=True)
class SupplierStepTarget:
    """Validated supplier and recipe step binding."""

    supplier: SupplierInfo
    binding: RecipeStepBinding

    @property
    def owner_id(self) -> str:
        """Return the queue/settings owner ``supplier/<id>``."""
        return supplier_owner_id(self.supplier.id)


def is_safe_supplier_id(value: object) -> bool:
    """Return whether *value* is a safe supplier id."""
    return isinstance(value, str) and SUPPLIER_ID_RE.fullmatch(value) is not None


def require_supplier_id(value: object) -> str:
    """Validate a supplier id before it reaches SQL or a path.

    Raises:
        SupplierError: The id is missing, not a string or unsafe.
    """
    if not is_safe_supplier_id(value):
        raise SupplierError(f"недопустимый id поставщика {value!r}: допустимы [a-z0-9][a-z0-9_-]*")
    assert isinstance(value, str)
    return value


def supplier_owner_id(supplier_id: str) -> str:
    """Return the queue/settings owner of a supplier: ``supplier/<id>``."""
    return f"supplier/{require_supplier_id(supplier_id)}"


def supplier_id_from_owner(owner_id: object) -> str:
    """Extract and validate the supplier id from ``supplier/<id>``.

    Raises:
        SupplierError: The owner does not have the supplier form or its id is
            unsafe.
    """
    if not isinstance(owner_id, str):
        raise SupplierError(f"недопустимый владелец поставщика: {owner_id!r}")
    prefix = "supplier/"
    if not owner_id.startswith(prefix) or owner_id.count("/") != 1:
        raise SupplierError(f"недопустимый владелец поставщика: {owner_id!r}")
    return require_supplier_id(owner_id[len(prefix) :])


def parse_supplier_owner(owner_id: object) -> str:
    """Alias of :func:`supplier_id_from_owner`."""
    return supplier_id_from_owner(owner_id)


__all__ = [
    "SUPPLIER_ID_RE",
    "SupplierInfo",
    "SupplierStepTarget",
    "is_safe_supplier_id",
    "parse_supplier_owner",
    "require_supplier_id",
    "supplier_id_from_owner",
    "supplier_owner_id",
]
