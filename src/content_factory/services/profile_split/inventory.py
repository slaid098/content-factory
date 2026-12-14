"""Inventory and active-work checks of the production profile split."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from content_factory.constants import ARCHIVE_DIR, PROFILES_DIR
from content_factory.exceptions import ProfileSplitError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.split import ArchivePlan
from content_factory.services.profile_split.constants import (
    _ARCHIVE_SUBDIR,
    _PROFILE_FILENAME,
    _SHARED_DIR,
)
from content_factory.utils.filesystem import child_directories


def _active_work(connection: Connection | None, now: datetime) -> list[str]:
    """Return running generator, uniq and flow rows that forbid apply."""
    if connection is None:
        return []
    blockers: list[str] = []
    if connection.has_table("generator_runs"):
        rows = connection.execute(
            "SELECT run_id FROM generator_runs WHERE status = 'running' ORDER BY run_id"
        ).fetchall()
        blockers.extend(f"активный generator run {row[0]} не завершён" for row in rows)
    if connection.has_table("uniq_claims"):
        rows = connection.execute(
            """
            SELECT profile_id, source_path, copy_index FROM uniq_claims
            WHERE status = 'running' AND lease_until > ?
            ORDER BY profile_id, source_path, copy_index
            """,
            (now.isoformat(),),
        ).fetchall()
        blockers.extend(
            f"активный uniq claim {row[0]} {row[1]} #{row[2]} не завершён" for row in rows
        )
    if connection.has_table("flow_runs"):
        rows = connection.execute(
            "SELECT flow, id FROM flow_runs WHERE status = 'running' ORDER BY id"
        ).fetchall()
        blockers.extend(f"активный flow {row[0]} #{row[1]} не завершён" for row in rows)
    return blockers


def _plan_archive(
    existing: dict[str, Path],
    keep: set[str],
    data_dir: Path,
    now: datetime,
) -> list[ArchivePlan]:
    """Plan every profile outside the explicit mapping to leave the registry."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    archive: list[ArchivePlan] = []
    for profile_id, source in sorted(existing.items()):
        if profile_id in keep:
            continue
        archive.append(
            ArchivePlan(
                profile_id,
                source,
                _archive_destination(data_dir, profile_id, stamp),
            )
        )
    return archive


def _archive_destination(data_dir: Path, profile_id: str, stamp: str) -> Path:
    """Return a free archive path for one profile outside the active folder."""
    category, name = profile_id.split("/", 1)
    root = data_dir / ARCHIVE_DIR / _ARCHIVE_SUBDIR / stamp / category
    base = root / name
    for attempt in range(1000):
        candidate = base if attempt == 0 else Path(f"{base}-{attempt}")
        if not candidate.exists():
            return candidate
    raise ProfileSplitError(f"не удалось подобрать архивный путь для {profile_id}")


def _existing_profiles(data_dir: Path) -> dict[str, Path]:
    """Return directories with ``profile.yaml`` outside the shared folder."""
    profiles: dict[str, Path] = {}
    for category in child_directories(data_dir / PROFILES_DIR):
        if category.name == _SHARED_DIR:
            continue
        for directory in child_directories(category):
            if (directory / _PROFILE_FILENAME).is_file():
                profiles[f"{category.name}/{directory.name}"] = directory
    return profiles


def _profile_paths(data_dir: Path, profile_id: str) -> tuple[Path, Path]:
    """Return the directory and ``profile.yaml`` path of one profile id."""
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    return directory, directory / _PROFILE_FILENAME
