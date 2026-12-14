#!/usr/bin/env python3
"""Apply the explicit production profile split.

The script is a thin CLI over :mod:`content_factory.services.profile_split`.
It is safe by default: without ``--apply`` it only prints the plan and never
writes a profile, a file or a database row.

Dry-run on the prepared production host:

    python scripts/migrate_profile_split.py --data-dir /app/app_data

Apply after freeze, drain and backup, with a manual typed confirmation:

    python scripts/migrate_profile_split.py --data-dir /app/app_data --apply

``--yes`` skips the typed confirmation for a controlled non-interactive run.
``--force`` allows replacing an existing ``uniq/shorts_ru`` that differs from
the mapping; it is never needed on a first apply.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect, connect_readonly, db_exists
from content_factory.exceptions import ProfileSplitError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.split import ApplyResult, MigrationPlan
from content_factory.services.profile_split import apply_plan, build_plan, load_mapping

_STATUS = {
    "create": "создать",
    "update": "обновить",
    "unchanged": "без изменений",
    "blocked": "заблокировано",
}


def main(argv: list[str] | None = None) -> int:
    """Print the plan or apply it after confirmation.

    Args:
        argv: Command-line arguments without the program name.

    Returns:
        ``0`` on a clean dry-run or a successful apply, ``1`` when blockers
        forbid apply or apply fails, ``2`` on an unreadable mapping.
    """
    args = _parse_args(argv)
    mapping_path = (
        Path(args.mapping).expanduser()
        if args.mapping
        else Path(__file__).resolve().with_name("profile_split.yaml")
    )
    try:
        mapping = load_mapping(mapping_path)
    except ProfileSplitError as ex:
        print(f"mapping не принят: {ex}", file=sys.stderr)
        return 2
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else get_settings().data_dir
    now = datetime.now(UTC)
    connection = _open_connection(data_dir, apply=False)
    try:
        plan = build_plan(
            mapping,
            data_dir,
            connection,
            force=args.force,
            now=now,
        )
        _print_plan(plan, mapping_path, data_dir, apply=args.apply)
        if plan.blockers:
            return 1
        if not args.apply:
            return 0
        if not plan.has_changes:
            print("нечего применять: профили уже в целевом состоянии")
            return 0
        if not args.yes and not _confirm():
            return 1
        if connection is not None:
            connection.close()
        connection = _open_connection(data_dir, apply=True)
        plan = build_plan(
            mapping,
            data_dir,
            connection,
            force=args.force,
            now=now,
        )
        if plan.blockers:
            print("после подтверждения план изменился, apply отменён:", file=sys.stderr)
            for blocker in plan.blockers:
                print(f"  - {blocker}", file=sys.stderr)
            return 1
        try:
            result = apply_plan(plan, connection, now)
        except ProfileSplitError as ex:
            print(f"apply не выполнен: {ex}", file=sys.stderr)
            return 1
        _print_result(result)
        return 0
    finally:
        if connection is not None:
            connection.close()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read the script arguments."""
    parser = argparse.ArgumentParser(
        description="Точечная миграция трёх активных профилей по явному mapping.",
    )
    parser.add_argument(
        "--mapping",
        help="путь к mapping YAML; по умолчанию рядом со скриптом",
    )
    parser.add_argument(
        "--data-dir",
        help="каталог app_data; по умолчанию CONTENT_FACTORY_DATA_DIR",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="записать план; без флага выполняется только dry-run",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="не спрашивать подтверждение (только для контролируемого запуска)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="заменить существующий uniq-профиль, если он отличается",
    )
    return parser.parse_args(argv)


def _open_connection(data_dir: Path, *, apply: bool) -> Connection | None:
    """Open the operational database when it already exists."""
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return None
    return connect(db_path) if apply else connect_readonly(db_path)


def _confirm() -> bool:
    """Ask the operator to type the apply word."""
    try:
        answer = input("Введите apply для подтверждения: ")
    except EOFError:
        print(
            "нет TTY для подтверждения; для контролируемого запуска используйте --yes",
            file=sys.stderr,
        )
        return False
    return answer.strip() == "apply"


def _print_plan(
    plan: MigrationPlan,
    mapping_path: Path,
    data_dir: Path,
    *,
    apply: bool,
) -> None:
    """Print the whole plan in a stable operator-facing form."""
    mode = "apply" if apply else "dry-run (ничего не записывается)"
    print(f"mapping: {mapping_path}")
    print(f"data: {data_dir}")
    print(f"режим: {mode}")
    print()
    print(f"Активные профили ({len(plan.active)}):")
    for action, item in zip(plan.active, plan.mapping.profiles, strict=True):
        pipeline = ", ".join(block.value for block in item.pipeline)
        print(
            f"  {action.profile_id}: {item.profile_type.value}/{item.method.value}, "
            f"pipeline={pipeline} — {_STATUS[action.status]}"
        )
    print()
    print(f"Uniq-профили ({len(plan.uniq)}):")
    for action, item in zip(plan.uniq, plan.mapping.uniq, strict=True):
        pipeline = ", ".join(block.value for block in item.pipeline)
        print(
            f"  {action.profile_id}: {item.profile_type.value}/{item.method.value}, "
            f"pipeline={pipeline}, engine={item.engine_profile} — {_STATUS[action.status]}"
        )
    if plan.splits:
        print()
        print(f"Combined split ({len(plan.splits)}):")
        for split in plan.splits:
            goal = (
                f", photo_target {split.stock.goal.target} -> target"
                if split.stock.goal is not None
                else ""
            )
            print(
                f"  {split.source_profile_id} -> {split.target_profile_id}: "
                f"YAML {_STATUS[split.yaml.status]}, файлов {len(split.stock.files)}, "
                f"строк стока {len(split.stock.rows)}{goal}"
            )
    print()
    print(f"Unused профили в архив ({len(plan.archive)}):")
    for entry in plan.archive:
        print(f"  {entry.profile_id} -> {entry.destination.relative_to(data_dir)}")
    if not plan.archive:
        print("  нет")
    print()
    print(f"Найдено профилей в активном каталоге: {len(plan.existing)}")
    for profile_id in plan.existing:
        print(f"  {profile_id}")
    print()
    if plan.blockers:
        print(f"Блокеры ({len(plan.blockers)}), apply запрещён:")
        for blocker in plan.blockers:
            print(f"  - {blocker}")
    else:
        print("Блокеров нет.")


def _print_result(result: ApplyResult) -> None:
    """Print what apply changed."""
    print("apply выполнен:")
    print(f"  создано профилей: {len(result.created)}")
    for profile_id in result.created:
        print(f"    {profile_id}")
    print(f"  обновлено профилей: {len(result.updated)}")
    for profile_id in result.updated:
        print(f"    {profile_id}")
    print(f"  архивировано профилей: {len(result.archived)}")
    for profile_id in result.archived:
        print(f"    {profile_id}")
    print(f"  перенесено файлов фотостока: {result.files}")
    print(f"  перенесено строк стока: {result.rows}")
    print(f"  перенесено photo target: {result.goals}")


if __name__ == "__main__":
    raise SystemExit(main())
