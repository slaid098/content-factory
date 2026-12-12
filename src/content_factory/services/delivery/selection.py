"""Selection of ready stock files and their sidecar metadata for delivery."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from content_factory.db.stock import load_uniqueization
from content_factory.db.titles import load_titles
from content_factory.db.video_meta import load_video_meta
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.content.video import VideoMeta
from content_factory.schemas.profiles.delivery import TitlePolicy
from content_factory.schemas.stock.uniqueization import StockUniqueization


def select_sources(
    candidates: Sequence[Path],
    count: int,
    *,
    db_path: Path,
    data_dir: Path,
    profile_id: str | None,
    policy: TitlePolicy,
    content_type: ContentType = ContentType.VIDEO,
    query: str | None = None,
) -> tuple[list[Path], dict[str, str], dict[Path, StockUniqueization]]:
    """Pick up to ``count`` candidates, titles and uniq metadata.

    The title policy decides which videos are ready: ``generated`` needs a
    non-empty stored title, while ``fixed`` selects every candidate and takes
    the profile title instead of the stored one. A stored title is returned
    unchanged. A photo needs no title and gets no uniqueization block, because
    its text comes from the sidecar. General stock never gets the block, even
    if a metadata row happens to point at its path.
    """
    if content_type is ContentType.PHOTO:
        return list(candidates[:count]), {}, {}
    stored = load_titles(db_path, [path.stem for path in candidates])
    selected = _policy_pairs(candidates, policy, stored)
    if query is not None:
        meta = load_video_meta(db_path, [path.stem for path, _title in selected])
        selected = [
            (path, title) for path, title in selected if _matches_query(meta, path.stem, query)
        ]
    picked = selected[:count]
    paths = [path for path, _title in picked]
    uniqueization = {} if profile_id is None else _uniqueization_by_path(data_dir, db_path, paths)
    return (
        paths,
        {path.stem: title for path, title in picked},
        uniqueization,
    )


def _uniqueization_by_path(
    data_dir: Path,
    db_path: Path,
    paths: Sequence[Path],
) -> dict[Path, StockUniqueization]:
    """Load stored uniqueization metadata of the selected stock files."""
    relative = {
        path: path.relative_to(data_dir).as_posix()
        for path in paths
        if path.is_relative_to(data_dir)
    }
    if not relative:
        return {}
    records = load_uniqueization(db_path, list(relative.values()))
    return {path: records[name] for path, name in relative.items() if name in records}


def _policy_pairs(
    candidates: Sequence[Path],
    policy: TitlePolicy,
    stored: Mapping[str, str],
) -> list[tuple[Path, str]]:
    """Return candidates with a title under the policy, in candidate order."""
    pairs: list[tuple[Path, str]] = []
    for path in candidates:
        title = policy.title_for(path.stem, stored)
        if title is not None:
            pairs.append((path, title))
    return pairs


def _matches_query(meta: Mapping[str, VideoMeta], sha256: str, query: str) -> bool:
    """Return whether a stock file belongs to the requested topic."""
    item = meta.get(sha256)
    return item is not None and item.query == query
