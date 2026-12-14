"""Copy the operational state of a SQLite database into the configured one.

Usage::

    python -m content_factory.db.import_sqlite --sqlite app_data/db/db.sqlite3

The source is opened read-only; the destination is the database selected by
``CONTENT_FACTORY_DATABASE_URL`` (PostgreSQL) or the default SQLite file. The
copy covers the operational tables, including the uniqueization metadata,
the production manifest of published stock and the delivery snapshots, and
runs in one transaction, so a failure leaves the destination untouched. Every
insert uses ``ON CONFLICT DO NOTHING``, which makes a repeated import harmless
and keeps the delivery history of rows that already exist.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import (
    Connection,
    connect,
    database_url,
    sanitize_error_text,
)
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError

# Parent tables come before their dependants: downloads references videos.
TABLES = (
    "stock_items",
    "stock_uniqueization",
    "content_manifest",
    "delivery_manifest",
    "titles",
    "step_settings",
    "step_state",
    "runtime_state",
    "alert_cooldowns",
    "videos",
    "downloads",
)

# A source created before migration 0023 has no manifest table yet, and one
# created before 0024 has no delivery snapshot table; the destination runs the
# current migrations and receives the legacy rows on the next stock
# synchronization.
_OPTIONAL_TABLES = frozenset({"content_manifest", "delivery_manifest"})

# The destination always names the logical production identity ``asset_id``
# (migration 0025). A source made before that rename still holds the old
# ``content_id``; the import maps it instead of dropping the identity. Both
# names in one source are ambiguous, so the copy stops with an error.
_IDENTITY_ALIASES: dict[str, tuple[str, str]] = {
    "stock_items": ("content_id", "asset_id"),
    "content_manifest": ("content_id", "asset_id"),
    "delivery_manifest": ("content_id", "asset_id"),
}

_BATCH_SIZE = 500


def import_sqlite(sqlite_path: Path) -> dict[str, int]:
    """Copy the operational tables of one SQLite file into the configured DB.

    Args:
        sqlite_path: Existing SQLite database to read.

    Returns:
        Number of rows inserted per table.

    Raises:
        OSError: The source file cannot be opened.
        DatabaseError: The destination rejects the copy; it is rolled back.
        ValueError: The source and the destination are the same SQLite file.
    """
    db_path = get_settings().data_dir / DB_DIR / DB_FILENAME
    if database_url() is None and db_path.resolve() == sqlite_path.resolve():
        raise ValueError("источник и приёмник — один и тот же файл SQLite")
    if not sqlite_path.is_file():
        raise OSError(f"файл базы не найден: {sqlite_path}")
    source = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        missing = [
            table
            for table in TABLES
            if table not in _OPTIONAL_TABLES and not _has_source_table(source, table)
        ]
        if missing:
            raise ValueError(f"в источнике нет таблиц: {', '.join(missing)}")
        destination = connect(db_path)
        try:
            counts = _copy(source, destination)
            destination.commit()
        except BaseException:
            destination.rollback()
            raise
        finally:
            destination.close()
    finally:
        source.close()
    return counts


def _copy(source: sqlite3.Connection, destination: Connection) -> dict[str, int]:
    """Insert every row of the known tables in batches, skipping duplicates."""
    counts: dict[str, int] = {}
    for table in TABLES:
        pairs = _source_pairs(source, destination, table)
        if not pairs:
            counts[table] = 0
            continue
        names = ", ".join(_quote(target) for _source, target in pairs)
        ordered = tuple(target for _source, target in pairs)
        select = ", ".join(
            _quote(origin) if origin == target else f"{_quote(origin)} AS {_quote(target)}"
            for origin, target in pairs
        )
        placeholders = ", ".join("?" for _ in ordered)
        statement = f"INSERT INTO {table} ({names}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"
        cursor = source.execute(f"SELECT {select} FROM {table}")
        inserted = 0
        while True:
            rows = cursor.fetchmany(_BATCH_SIZE)
            if not rows:
                break
            batch = [tuple(row) for row in rows]
            if table == "step_settings":
                batch = [_normalize_settings_row(ordered, row) for row in batch]
            inserted += destination.executemany(statement, batch).rowcount
        counts[table] = inserted
    return counts


def _quote(identifier: str) -> str:
    """Quote a column name that may be an SQL keyword, such as ``limit``."""
    return f'"{identifier}"'


def _normalize_settings_row(
    columns: tuple[str, ...],
    row: tuple[object, ...],
) -> tuple[object, ...]:
    """Pause an imported uniq row before it reaches the destination.

    Only a row copied by this import is rewritten. ``ON CONFLICT DO NOTHING``
    keeps the destination row of an earlier import, so a repeated import does
    not reset an already configured uniq mode or target. The destination runs
    the current migrations, so migration ``0020`` has already passed; a legacy
    source still holds ``auto`` with the old inherited target, and that row
    must not start a paid render without an explicit goal.
    """
    values = dict(zip(columns, row, strict=True))
    if values.get("step") != "uniq":
        return row
    values["mode"] = "manual"
    values["target"] = 0
    values["refill_at"] = 0
    return tuple(values[column] for column in columns)


def _has_source_table(source: sqlite3.Connection, table: str) -> bool:
    """Return whether the source SQLite file has the table."""
    row = source.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _source_columns(source: sqlite3.Connection, table: str) -> set[str]:
    """Return the column names of one source table."""
    rows = source.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _source_pairs(
    source: sqlite3.Connection,
    destination: Connection,
    table: str,
) -> tuple[tuple[str, str], ...]:
    """Return source and destination columns after the identity alias.

    The alias is applied before the intersection with the destination, so a
    source that holds only ``asset_id`` keeps it and a source that holds only
    the pre-0025 ``content_id`` transfers it to ``asset_id``. A source with
    both names cannot choose an identity and is rejected.
    """
    source_columns = _source_columns(source, table)
    targets = set(source_columns)
    origin = _IDENTITY_ALIASES.get(table)
    renamed_from: str | None = None
    new_name: str | None = None
    if origin is not None:
        old, new_name = origin
        if old in source_columns and new_name in source_columns:
            raise ValueError(
                f"в источнике таблицы {table} есть и {old}, и {new_name}: "
                "нельзя выбрать логическую идентичность"
            )
        if old in source_columns:
            targets.remove(old)
            targets.add(new_name)
            renamed_from = old
    pairs: list[tuple[str, str]] = []
    for target in sorted(targets & destination.columns(table)):
        source_name = renamed_from if renamed_from is not None and target == new_name else target
        pairs.append((source_name, target))
    return tuple(pairs)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        prog="python -m content_factory.db.import_sqlite",
        description="Перенести операционное состояние SQLite в текущую базу.",
    )
    parser.add_argument(
        "--sqlite",
        required=True,
        type=Path,
        help="путь к исходной базе SQLite",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the import and return a process exit code."""
    args = _parse_args(argv)
    try:
        counts = import_sqlite(args.sqlite)
    except (OSError, ValueError, ConfigError, DatabaseError, sqlite3.Error) as ex:
        sys.stderr.write(f"импорт не выполнен: {sanitize_error_text(str(ex))}\n")
        return 1
    for table, amount in counts.items():
        sys.stdout.write(f"{table}: {amount}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
