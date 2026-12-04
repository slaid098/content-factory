#!/usr/bin/env python3
"""Browser-incident CLI: list recent incidents and show one in full.

Run inside the api container:

    docker compose exec -T api python scripts/incidents.py list --days 14

``list`` prints a table of the newest incidents; ``show`` prints the stored
directory, the screenshot path and the whole ``meta.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta

from content_factory.config.settings import get_settings
from content_factory.schemas.incidents.store import StoredIncident
from content_factory.services.incidents import get_incident, list_incidents

_HEADERS = ("id", "created_at", "error_class", "profile_id", "screenshot")
_DEFAULT_LIMIT = 50


def _format_moment(value: datetime | None) -> str:
    """Render an aware UTC moment for the table, or ``-`` when unset."""
    if value is None:
        return "-"
    return value.astimezone(UTC).isoformat()


def render_table(incidents: list[StoredIncident]) -> str:
    """Render the ``list`` table with stable column widths."""
    rows = [
        (
            incident.meta.id,
            _format_moment(incident.meta.created_at),
            incident.meta.error_class,
            incident.meta.profile_id or "-",
            incident.meta.screenshot or "-",
        )
        for incident in incidents
    ]
    widths = [
        max([len(header), *(len(row[index]) for row in rows)])
        for index, header in enumerate(_HEADERS)
    ]
    lines = [
        "  ".join(header.ljust(widths[index]) for index, header in enumerate(_HEADERS)),
        "  ".join("-" * width for width in widths),
    ]
    lines.extend(
        "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)) for row in rows
    )
    return "\n".join(lines)


def _list(args: argparse.Namespace) -> int:
    """Print recent incidents, newest first."""
    if args.days is not None and args.days < 1:
        print("--days must be a positive integer", file=sys.stderr)
        return 2
    since = None
    if args.days is not None:
        since = datetime.now(UTC) - timedelta(days=args.days)
    incidents = list_incidents(since=since, limit=_DEFAULT_LIMIT, settings=get_settings())
    if not incidents:
        print("no incidents")
        return 0
    print(render_table(incidents))
    return 0


def _show(args: argparse.Namespace) -> int:
    """Print one incident directory, screenshot path and metadata."""
    incident = get_incident(args.id, settings=get_settings())
    if incident is None:
        print(f"incident {args.id} not found", file=sys.stderr)
        return 1
    print(f"path: {incident.path}")
    screenshot = incident.screenshot_path
    print(f"screenshot: {screenshot if screenshot is not None else '-'}")
    print("meta.json:")
    print(json.dumps(incident.meta.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0


def _parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="List recent browser incidents and show one in full.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    listing = subparsers.add_parser("list", help="list recent incidents, newest first")
    listing.add_argument(
        "--days",
        type=int,
        default=None,
        help="only incidents of the last N days (default: all stored)",
    )

    show = subparsers.add_parser("show", help="show one incident by id")
    show.add_argument("id", help="incident id")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as ex:
        return 0 if ex.code is None else int(ex.code)
    if args.command == "list":
        return _list(args)
    return _show(args)


if __name__ == "__main__":
    sys.exit(main())
