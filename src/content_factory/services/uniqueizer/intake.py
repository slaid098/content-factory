"""Manual source intake: profile selection, lock and ffprobe gate around import.

The CLI and the ``source_intake`` flow share this module, so both take the
same lock and run the same preflight. The importer stays the owner of the
batch registration: this module only selects ``shorts + uniqueization``
profiles, checks that media probing is possible, holds the source lock and
aggregates the returned counters. A busy lock is a normal skip, not a failure.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from loguru import logger

from content_factory.constants import DB_DIR
from content_factory.db.lock import SOURCE_IMPORT_LOCK, lock_path, try_acquire
from content_factory.schemas.generator.uniqueizer import ImportResult
from content_factory.schemas.profiles.registry import (
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.services.profiles import list_profiles
from content_factory.services.profiles.views import select_profiles
from content_factory.services.uniqueizer.importer import import_sources

SourceIntakeStatus = Literal["done", "source_busy", "preflight"]

_FFPROBE = "ffprobe"
_FFPROBE_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class ImportTotals:
    """Sum of the counters of every profile scanned by one intake pass."""

    added: int = 0
    updated: int = 0
    unchanged: int = 0
    returned: int = 0
    duplicates: int = 0
    conflicts: int = 0
    missing: int = 0
    skipped: int = 0

    @classmethod
    def of(cls, results: Sequence[ImportResult]) -> ImportTotals:
        """Add the counters of every profile result."""
        return cls(
            added=sum(result.added for result in results),
            updated=sum(result.updated for result in results),
            unchanged=sum(result.unchanged for result in results),
            returned=sum(result.returned for result in results),
            duplicates=sum(result.duplicates for result in results),
            conflicts=sum(result.conflicts for result in results),
            missing=sum(result.missing for result in results),
            skipped=sum(result.skipped for result in results),
        )

    def summary(self) -> str:
        """Return the counters as one ``name=value`` line."""
        return (
            f"added={self.added} updated={self.updated} unchanged={self.unchanged} "
            f"returned={self.returned} duplicates={self.duplicates} "
            f"conflicts={self.conflicts} missing={self.missing} skipped={self.skipped}"
        )


@dataclass(frozen=True, slots=True)
class SourceIntakeResult:
    """Outcome of one manual source intake pass."""

    status: SourceIntakeStatus = "done"
    results: tuple[ImportResult, ...] = ()
    reason: str | None = None

    @property
    def totals(self) -> ImportTotals:
        """Return the aggregated counters of the scanned profiles."""
        return ImportTotals.of(self.results)

    @property
    def outcome(self) -> str:
        """Return the short code used by the flow and by the command line."""
        if self.status == "source_busy":
            return "source_busy"
        if self.status == "preflight":
            return f"preflight:{self.reason}"
        return f"done profiles={len(self.results)} {self.totals.summary()}"


def select_uniq_profiles(data_dir: Path) -> tuple[ProfileInfo, ...]:
    """Return the registry profiles whose sources belong to the uniqueizer.

    Only ``shorts + uniqueization`` profiles take part; every other profile
    type or production method is excluded before a folder is touched.
    """
    return select_profiles(
        list_profiles(data_dir),
        language=None,
        niche=None,
        profile_type=ProfileType.SHORTS,
        method=ProductionMethod.UNIQUEIZATION,
    )


def ffprobe_reason() -> str | None:
    """Return why ``ffprobe`` cannot be used, or ``None`` when it works."""
    executable = shutil.which(_FFPROBE)
    if executable is None:
        return "ffprobe не найден в PATH"
    try:
        completed = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            timeout=_FFPROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as ex:
        return f"ffprobe не запустился: {type(ex).__name__}: {ex}"
    if completed.returncode != 0:
        return f"ffprobe завершился с кодом {completed.returncode}"
    return None


def intake_sources(data_dir: Path) -> SourceIntakeResult:
    """Scan the source folders of every uniqueization profile once.

    The source lock covers the ffprobe gate and the whole import, so two
    passes never scan at the same time. A busy lock returns
    ``source_busy`` before the database is opened; a broken probe returns
    ``preflight`` before a source row is touched. A registry without uniq
    profiles is a successful no-op and does not scan other folders.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.

    Returns:
        Aggregated counters, a busy skip or the preflight reason.

    Raises:
        LockError: The lock file cannot be opened or locked.
        DatabaseError: The queue cannot be read or written.
        OSError: A runtime directory or source file cannot be read.
    """
    profiles = select_uniq_profiles(data_dir)
    if not profiles:
        logger.bind(flow="source_intake").info(
            "Приём источников: в реестре нет uniq-профилей; исход done"
        )
        return SourceIntakeResult()
    lock = try_acquire(lock_path(data_dir / DB_DIR, SOURCE_IMPORT_LOCK))
    if lock is None:
        logger.bind(flow="source_intake").info("Приём источников уже идёт; исход source_busy")
        return SourceIntakeResult(status="source_busy")
    try:
        reason = ffprobe_reason()
        if reason is not None:
            logger.bind(flow="source_intake", reason=reason).error(
                "Приём источников не запущен: preflight ffprobe не пройден: {}", reason
            )
            return SourceIntakeResult(status="preflight", reason=reason)
        results = import_sources(data_dir, profiles)
    finally:
        lock.release()
    result = SourceIntakeResult(results=results)
    logger.bind(
        flow="source_intake",
        profiles=[profile.id for profile in profiles],
    ).info("Приём источников завершён: {}", result.outcome)
    return result


__all__ = [
    "ImportTotals",
    "SourceIntakeResult",
    "SourceIntakeStatus",
    "ffprobe_reason",
    "intake_sources",
    "select_uniq_profiles",
]
