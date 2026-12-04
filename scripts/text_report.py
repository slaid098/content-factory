#!/usr/bin/env python3
"""Read-only text quality report of one generator profile.

Run inside the api container:

    docker compose exec -T api python scripts/text_report.py \
        --profile psychology/profile_9 --limit 20

The command joins accepted text cards with published titles and prints the
newest rows as a compact table. ``--json`` prints the same report as JSON.
It never writes to the database and does not run migrations.
"""

from __future__ import annotations

import argparse
import sys

from content_factory.config.settings import get_settings
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.services.generator.text_report import (
    build_report,
    render_json,
    render_text,
)
from content_factory.services.profiles.registry import is_safe_profile_id

_DEFAULT_LIMIT = 20


def _positive_limit(value: str) -> int:
    """Parse ``--limit`` as a positive integer or reject the argument."""
    try:
        limit = int(value)
    except ValueError as ex:
        raise argparse.ArgumentTypeError("--limit must be a positive integer") from ex
    if limit < 1:
        raise argparse.ArgumentTypeError("--limit must be a positive integer")
    return limit


def _parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Show the newest accepted text cards of one profile.",
    )
    parser.add_argument(
        "--profile",
        required=True,
        help="profile id, for example psychology/profile_9",
    )
    parser.add_argument(
        "--limit",
        type=_positive_limit,
        default=_DEFAULT_LIMIT,
        help=f"number of newest rows (default: {_DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the report as JSON",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as ex:
        return 0 if ex.code is None else int(ex.code)
    if not is_safe_profile_id(args.profile):
        print(f"unsafe profile id: {args.profile!r}", file=sys.stderr)
        return 2
    try:
        report = build_report(get_settings().data_dir, args.profile, args.limit)
    except (OSError, DatabaseError, ConfigError) as ex:
        print(f"failed to read the database: {ex}", file=sys.stderr)
        return 1
    print(render_json(report) if args.json else render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
