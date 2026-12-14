"""Selection of ready stock files and the values handed out with them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from loguru import logger

from content_factory.db.manifest import ContentManifest, load_manifests
from content_factory.db.stock import load_uniqueization
from content_factory.db.titles import load_titles
from content_factory.db.video_meta import load_video_meta
from content_factory.schemas.content.delivery import ContentType, DeliveryAsset
from content_factory.schemas.content.video import VideoMeta
from content_factory.schemas.profiles.delivery import TitlePolicy
from content_factory.schemas.stock.uniqueization import StockUniqueization
from content_factory.services.stock import photo_text

_Selected = tuple[Path, str | None, ContentManifest]


def select_sources(
    candidates: Sequence[Path],
    count: int,
    *,
    db_path: Path,
    data_dir: Path,
    language: str,
    profile_id: str | None,
    policy: TitlePolicy,
    content_type: ContentType = ContentType.VIDEO,
    query: str | None = None,
    hashtags: Sequence[str] = (),
) -> list[DeliveryAsset]:
    """Pick up to ``count`` candidates and their delivery values.

    The title policy decides which videos are ready: ``generated`` needs a
    non-empty stored title, while ``fixed`` takes the profile title and
    ``none`` delivers the video with a null title. A photo needs no title and
    gets no hashtags, because its sidecar carries only the post text. General
    stock never gets a uniqueization snapshot, even if a metadata row happens
    to point at its path. A record without a content manifest or logical
    identity is left out of the archive with an error: the rest of the
    selection is still delivered.

    Args:
        candidates: Undelivered stock paths in selection order.
        count: Maximum number of assets to return.
        db_path: Path to the operational SQLite database.
        data_dir: Root of the runtime data directory.
        language: Language code of the delivery address.
        profile_id: Profile identifier, ``None`` for General.
        policy: Title policy of the profile or of General.
        content_type: Media type of the archive.
        query: Exact video topic; ``None`` selects every topic.
        hashtags: Profile hashtags written for videos.

    Returns:
        Ready assets in archive entry order.
    """
    if count <= 0 or not candidates:
        return []
    ready = _ready_candidates(candidates, db_path, policy, content_type, query)
    relative = _relative_paths(ready, data_dir)
    manifests = load_manifests(db_path, list(relative.values()))
    picked = _with_manifest(ready, relative, manifests, count)
    paths = [path for path, _title, _manifest in picked]
    uniqueization = _uniqueization_by_path(data_dir, db_path, paths, profile_id, content_type)
    texts = {path: _photo_text(path) for path in paths} if content_type is ContentType.PHOTO else {}
    return [
        _asset(
            path,
            title,
            manifest,
            relative[path],
            language=language,
            profile_id=profile_id,
            content_type=content_type,
            hashtags=hashtags,
            text=texts.get(path),
            uniqueization=uniqueization.get(path),
        )
        for path, title, manifest in picked
    ]


def _ready_candidates(
    candidates: Sequence[Path],
    db_path: Path,
    policy: TitlePolicy,
    content_type: ContentType,
    query: str | None,
) -> list[tuple[Path, str | None]]:
    """Return candidates with the title the policy allows, in stock order."""
    if content_type is ContentType.PHOTO:
        return [(path, None) for path in candidates]
    stored = load_titles(db_path, [path.stem for path in candidates])
    ready = _policy_pairs(candidates, policy, stored)
    if query is None:
        return ready
    meta = load_video_meta(db_path, [path.stem for path, _title in ready])
    return [(path, title) for path, title in ready if _matches_query(meta, path.stem, query)]


def _policy_pairs(
    candidates: Sequence[Path],
    policy: TitlePolicy,
    stored: Mapping[str, str],
) -> list[tuple[Path, str | None]]:
    """Return candidates with a title under the policy, in candidate order.

    A ``none`` policy has no title but its stock is still ready; a generated
    title that is absent keeps the file out of delivery.
    """
    pairs: list[tuple[Path, str | None]] = []
    for path in candidates:
        title = policy.title_for(path.stem, stored)
        if title is not None or not policy.needs_generation:
            pairs.append((path, title))
    return pairs


def _relative_paths(
    candidates: Sequence[tuple[Path, str | None]],
    data_dir: Path,
) -> dict[Path, str]:
    """Map candidates to their relative POSIX stock path inside ``data_dir``."""
    relative: dict[Path, str] = {}
    for path, _title in candidates:
        if path.is_relative_to(data_dir):
            relative[path] = path.relative_to(data_dir).as_posix()
    return relative


def _with_manifest(
    candidates: Sequence[tuple[Path, str | None]],
    relative: Mapping[Path, str],
    manifests: Mapping[str, ContentManifest],
    count: int,
) -> list[_Selected]:
    """Keep candidates with a manifest and a logical identity, up to *count*."""
    picked: list[_Selected] = []
    for path, title in candidates:
        name = relative.get(path)
        manifest = None if name is None else manifests.get(name)
        if manifest is None or not manifest.content_id.strip():
            logger.bind(
                path=name or str(path),
                error_type="MissingManifest",
            ).error("У записи выдачи нет content_id или манифеста, она пропущена: {}", path)
            continue
        picked.append((path, title, manifest))
        if len(picked) >= count:
            break
    return picked


def _uniqueization_by_path(
    data_dir: Path,
    db_path: Path,
    paths: Sequence[Path],
    profile_id: str | None,
    content_type: ContentType,
) -> dict[Path, StockUniqueization]:
    """Load stored uniqueization metadata of the selected profile videos."""
    if profile_id is None or content_type is ContentType.PHOTO:
        return {}
    relative = {
        path: path.relative_to(data_dir).as_posix()
        for path in paths
        if path.is_relative_to(data_dir)
    }
    if not relative:
        return {}
    records = load_uniqueization(db_path, list(relative.values()))
    return {path: records[name] for path, name in relative.items() if name in records}


def _asset(
    path: Path,
    title: str | None,
    manifest: ContentManifest,
    relative: str,
    *,
    language: str,
    profile_id: str | None,
    content_type: ContentType,
    hashtags: Sequence[str],
    text: str | None,
    uniqueization: StockUniqueization | None,
) -> DeliveryAsset:
    """Build one delivered asset from its selected values and manifest."""
    video = content_type is ContentType.VIDEO
    return DeliveryAsset(
        path=path,
        relative=relative,
        content_id=manifest.content_id,
        asset_sha256=manifest.asset_sha256,
        language=language,
        content_type=content_type,
        profile_id=profile_id,
        title=title if video else None,
        hashtags=tuple(hashtags) if video else (),
        text=None if video else (text or ""),
        uniqueization=None if uniqueization is None else uniqueization.provenance(),
    )


def _photo_text(source: Path) -> str:
    """Return the post text of a photo; an unreadable sidecar means no text."""
    try:
        return photo_text(source)
    except (OSError, ValueError) as ex:
        sidecar = source.with_suffix(".json")
        logger.bind(
            path=str(sidecar),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Sidecar поста не читается, текст выдан пустым: {}", sidecar)
        return ""


def _matches_query(meta: Mapping[str, VideoMeta], sha256: str, query: str) -> bool:
    """Return whether a stock file belongs to the requested topic."""
    item = meta.get(sha256)
    return item is not None and item.query == query


__all__ = ["select_sources"]
