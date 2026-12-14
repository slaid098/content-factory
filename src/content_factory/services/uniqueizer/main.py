"""Import sources of every uniqueization profile into the uniqueizer queue.

Usage::

    python -m content_factory.services.uniqueizer.main --data-dir app_data

The command shares the orchestration path with the ``source_intake`` flow: it
takes the source lock, checks ``ffprobe`` and scans only
``<data_dir>/sources/<language>/<uniq_slug>`` folders of ``shorts +
uniqueization`` profiles. A repeated run is idempotent; a busy lock is a normal
skip.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from content_factory.config.settings import get_settings
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError, LockError
from content_factory.schemas.generator.uniqueizer import ImportResult
from content_factory.services.uniqueizer.intake import intake_sources


def main(argv: Sequence[str] | None = None) -> int:
    """Run the bulk importer and print counters per profile."""
    parser = argparse.ArgumentParser(
        prog="python -m content_factory.services.uniqueizer.main",
        description="Импорт источников уникализатора",
    )
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        data_dir = args.data_dir or get_settings().data_dir
        result = intake_sources(data_dir)
    except (ConfigError, LockError, DatabaseError, OSError) as ex:
        sys.stderr.write(f"не удалось импортировать источники: {ex}\n")
        return 1
    if result.status == "source_busy":
        sys.stdout.write("импорт источников уже идёт\n")
        return 0
    if result.status == "preflight":
        sys.stderr.write(f"не удалось импортировать источники: {result.reason}\n")
        return 1
    if not result.results:
        sys.stdout.write("источники не найдены\n")
    for item in result.results:
        sys.stdout.write(f"{_line(item)}\n")
    return 0


def _line(result: ImportResult) -> str:
    """Format the counters of one profile for the command line."""
    return (
        f"{result.language} {result.profile_id}: "
        f"добавлено {result.added}, обновлено {result.updated}, "
        f"без изменений {result.unchanged}, вернулось {result.returned}, "
        f"дубликатов {result.duplicates}, конфликтов {result.conflicts}, "
        f"пропущено {result.skipped}, пропало {result.missing}"
    )


if __name__ == "__main__":
    raise SystemExit(main())
