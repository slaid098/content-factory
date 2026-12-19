"""Stock asset lookup by logical identity for the delivery API."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.manifest import ORIGIN_UNIQUEIZATION, load_manifest_by_asset_id
from content_factory.schemas.content.assets import ContentAsset

if TYPE_CHECKING:
    from content_factory.db.manifest import ContentManifest


def get_content_asset(data_dir: Path, asset_id: str) -> ContentAsset | None:
    """Return one live stock asset manifest with its generation provenance.

    A uniq copy carries the generation manifest data of its live source asset
    in ``generation``. A missing or expired source is omitted instead of
    failing the lookup.

    Args:
        data_dir: Root of the runtime data directory.
        asset_id: Logical identity of the asset.

    Returns:
        The asset response, or ``None`` when the asset is absent or expired.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    manifest = load_manifest_by_asset_id(db_path, asset_id)
    if manifest is None:
        return None
    generation = _source_generation(db_path, manifest)
    fields: dict[str, Any] = {
        "asset_id": manifest.asset_id,
        "path": manifest.path,
        "asset_sha256": manifest.asset_sha256,
        "profile_id": manifest.profile_id,
        "profile_type": manifest.profile_type,
        "method": manifest.method,
        "theme": manifest.theme,
        "language": manifest.language,
        "content_type": manifest.content_type,
        "origin": manifest.origin,
        "created_at": manifest.created_at,
        "expires_at": manifest.expires_at,
        "data": dict(manifest.data),
    }
    if generation is not None:
        fields["generation"] = generation
    return ContentAsset(**fields)


def _source_generation(
    db_path: Path,
    manifest: ContentManifest,
) -> dict[str, object] | None:
    """Return the source generation manifest data of a uniq asset when alive."""
    if manifest.origin != ORIGIN_UNIQUEIZATION:
        return None
    source_id = manifest.data.get("source_asset_id")
    if not isinstance(source_id, str) or not source_id.strip():
        return None
    source = load_manifest_by_asset_id(db_path, source_id)
    return None if source is None else dict(source.data)


__all__ = ["get_content_asset"]
