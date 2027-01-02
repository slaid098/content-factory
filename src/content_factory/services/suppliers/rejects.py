"""Reject store: move a rejected artifact out of the supplier work tree.

A reject is the artifact of an item whose step answered ``rejected``. It must
never reach the raw pool, so the store moves it there only after approval: the
file leaves the work directory and the consumer profile cannot pick it up as
stock. The target ``data_dir/rejects/<supplier_id>/<variant_id>/<item_key><ext>``
carries the item key, because every run of one variant writes the same recipe
output path and only the key tells stored rejects apart. Existing files in the
store belong to earlier work and are never overwritten. A failed move does not
break the pass: it is logged with the item context, and the queue keeps the
item ``rejected`` with the reason it already has.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from loguru import logger

from content_factory.schemas.suppliers.registry import is_safe_supplier_id

_REJECTS_DIR = "rejects"
"""Directory of stored rejects inside the runtime data directory."""

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9]+")
_MAX_EXTENSION_LENGTH = 16


def store_reject(
    data_dir: Path,
    *,
    supplier_id: str,
    variant_id: str,
    item_key: str,
    source: Path,
) -> Path | None:
    """Move a rejected artifact to the reject store.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.
        variant_id: Safe variant id of the supplier recipe.
        item_key: Key of the rejected production item; it names the stored file.
        source: Existing artifact of that item, usually its work-file.

    Returns:
        Destination path of the moved file, or ``None`` when the name is
        unsafe, the source is not a regular file, the destination already
        holds a foreign file, or the move failed. Every refusal is logged with
        the item context and never raises, so one bad reject does not stop the
        pass.
    """
    bound = {
        "supplier_id": supplier_id,
        "variant_id": variant_id,
        "item_key": item_key,
        "source": str(source),
    }
    if not _is_safe_name(supplier_id, variant_id, item_key):
        logger.bind(**bound).warning("Брак {} не сохранён: небезопасное имя", source)
        return None
    if source.is_symlink() or not source.is_file():
        logger.bind(**bound).warning("Брак {} не сохранён: это не обычный файл", source)
        return None
    destination = _reject_path(
        data_dir,
        supplier_id=supplier_id,
        variant_id=variant_id,
        item_key=item_key,
        source=source,
    )
    if destination.is_symlink() or destination.exists():
        logger.bind(**bound, target=str(destination)).warning(
            "Брак {} не сохранён: {} уже занят, файл не перезаписан",
            source,
            destination,
        )
        return None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))
    except OSError as ex:
        logger.bind(
            **bound,
            target=str(destination),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось перенести брак {} в {}", source, destination)
        return None
    return destination


def _is_safe_name(supplier_id: str, variant_id: str, item_key: str) -> bool:
    """Return whether every path segment stays inside the store."""
    return (
        is_safe_supplier_id(supplier_id)
        and _SAFE_SEGMENT_RE.fullmatch(variant_id) is not None
        and _SAFE_SEGMENT_RE.fullmatch(item_key) is not None
    )


def _reject_path(
    data_dir: Path,
    *,
    supplier_id: str,
    variant_id: str,
    item_key: str,
    source: Path,
) -> Path:
    """Return the stored path of one reject, unique by its item key."""
    return data_dir / _REJECTS_DIR / supplier_id / variant_id / f"{item_key}{_extension(source)}"


def _extension(source: Path) -> str:
    """Return the safe extension of the source, or ``.bin``."""
    suffix = source.suffix
    if 0 < len(suffix) <= _MAX_EXTENSION_LENGTH and _EXTENSION_RE.fullmatch(suffix):
        return suffix
    return ".bin"
