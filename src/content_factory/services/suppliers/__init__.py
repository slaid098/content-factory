"""Supplier registry and the read-only supplier card."""

# isort: skip_file
from content_factory.services.suppliers.registry import (
    SUPPLIER_ID_RE, SupplierInfo, get_supplier, is_safe_supplier_id,
    list_suppliers, parse_supplier_owner, require_supplier_id,
    supplier_id_from_owner, supplier_owner_id,
)  # fmt: skip
from content_factory.services.suppliers.views import (
    get_supplier_view, list_supplier_views,
)  # fmt: skip

__all__ = [
    "SUPPLIER_ID_RE", "SupplierInfo", "get_supplier", "get_supplier_view",
    "is_safe_supplier_id", "list_supplier_views", "list_suppliers",
    "parse_supplier_owner", "require_supplier_id", "supplier_id_from_owner",
    "supplier_owner_id",
]  # fmt: skip
