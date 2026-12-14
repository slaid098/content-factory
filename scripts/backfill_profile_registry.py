#!/usr/bin/env python3
"""Backfill the profile registry from existing YAML profiles and languages.

Run after the database migration and before the first request that reads the
registry:

    python scripts/backfill_profile_registry.py --data-dir /app/app_data

The command is idempotent and safe to repeat. It never changes a
``profile.yaml`` and never overwrites an existing language target; a profile
without an explicit ``theme``/``niche`` is reported and left out of the
registry instead of receiving a theme from its directory.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from content_factory.config.settings import get_settings
from content_factory.exceptions import ConfigError
from content_factory.exceptions.generator import ProfileError
from content_factory.services.profiles.backfill import backfill_registry


def main(argv: list[str] | None = None) -> int:
    """Run the backfill and print its summary.

    Args:
        argv: Command-line arguments without the program name.

    Returns:
        ``0`` on a complete backfill, ``1`` when some profiles were skipped
        or the database or configuration cannot be read.
    """
    args = _parse_args(argv)
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else get_settings().data_dir
    try:
        result = backfill_registry(data_dir)
    except (ConfigError, ProfileError, OSError) as ex:
        print(f"backfill не выполнен: {ex}", file=sys.stderr)
        return 1
    print(f"профилей проиндексировано: {len(result.indexed)}")
    for profile_id in result.indexed:
        print(f"  + {profile_id}")
    print(f"языков добавлено: {len(result.added_languages)}")
    for code in result.added_languages:
        print(f"  + {code}")
    for skip in result.skipped:
        print(f"пропущен {skip.profile_id}: {skip.reason}", file=sys.stderr)
    return 0 if not result.skipped else 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        help="runtime data directory; defaults to CONTENT_FACTORY_DATA_DIR",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(main())
