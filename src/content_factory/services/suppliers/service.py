"""Database reads of supplier generation state for the read-only supplier API.

The capsule entry owns the operational database: it reads ``gen_supplier_state``
of every supplier and shapes plain schemas. A missing database is not an error:
reads answer the paused defaults without creating the file, directory, WAL or
migrations.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.supplier_state import SupplierMode, SupplierState
from content_factory.schemas.suppliers.registry import SupplierInfo
from content_factory.schemas.suppliers.view import SupplierView
from content_factory.services.generation import store
from content_factory.utils.storage import log_storage_failure


def read_supplier_view(data_dir: Path, supplier: SupplierInfo) -> SupplierView:
    """Return the generation state of one supplier.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier: Validated supplier from the registry.

    Returns:
        The supplier mode, goal, threshold and last error; paused defaults
        when the database is missing.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    return read_supplier_views(data_dir, (supplier,))[0]


def read_supplier_views(
    data_dir: Path,
    suppliers: Sequence[SupplierInfo],
) -> tuple[SupplierView, ...]:
    """Return generation states of many suppliers over one database connection.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        suppliers: Validated suppliers from the registry, in view order.

    Returns:
        One view per supplier in the order of ``suppliers``; paused defaults
        when the database is missing. An empty list never opens the database.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    if not suppliers:
        return ()
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return tuple(_view(supplier, None) for supplier in suppliers)
    return _with_connection(
        db_path,
        lambda connection: tuple(
            _view(supplier, store.get_supplier_state(connection, supplier.id))
            for supplier in suppliers
        ),
    )


def _with_connection[Result](
    db_path: Path,
    read: Callable[[Connection], Result],
) -> Result:
    """Run one read against the existing operational database and close it.

    Raises:
        ProfileStorageError: The database cannot be opened or read.
    """
    try:
        connection = connect_readonly(db_path)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise ProfileStorageError("не удалось прочитать поставщиков") from ex
    try:
        return read(connection)
    except DatabaseError as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise ProfileStorageError("не удалось прочитать поставщиков") from ex
    finally:
        connection.close()


def _view(supplier: SupplierInfo, state: SupplierState | None) -> SupplierView:
    """Build one supplier view from its registry entry and stored state."""
    if state is None:
        return SupplierView(
            id=supplier.id,
            description=supplier.description,
            mode=SupplierMode.PAUSED,
            target=0,
            threshold=0,
        )
    return SupplierView(
        id=supplier.id,
        description=supplier.description,
        mode=SupplierMode(state.mode),
        target=state.target,
        threshold=state.threshold,
        pause_reason=state.pause_reason,
        last_error=state.last_error,
    )


__all__ = ["read_supplier_view", "read_supplier_views"]
