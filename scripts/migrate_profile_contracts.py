#!/usr/bin/env python3
"""Write the explicit title policy of the four active production profiles.

The script is safe by default: without ``--apply`` it prints the plan and
never creates a file. It changes only ``delivery.title`` and keeps every other
field of ``profile.yaml`` in a ``ruamel.yaml`` round-trip form.

Dry-run on the prepared production host:

    python scripts/migrate_profile_contracts.py \\
        --profiles-dir /app/app_data/profiles

Apply after the dry-run and a backup:

    python scripts/migrate_profile_contracts.py \\
        --profiles-dir /app/app_data/profiles --apply

The migration does not start production and does not touch schedules.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from content_factory.config.settings import load_titles_settings
from content_factory.exceptions import ConfigError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.contracts import ContractPlan
from content_factory.services.profile_contracts import (
    apply_contract_plan,
    build_contract_plan,
)

_STATUS = {
    "update": "обновить",
    "unchanged": "без изменений",
    "blocked": "заблокировано",
}


def main(argv: list[str] | None = None) -> int:
    """Print the plan or apply it after every profile validated.

    Args:
        argv: Command-line arguments without the program name.

    Returns:
        ``0`` on a clean dry-run or a successful apply, ``1`` when blocked
        profiles forbid apply or apply fails, ``2`` on unreadable settings or
        profiles directory.
    """
    args = _parse_args(argv)
    profiles_dir = Path(args.profiles_dir).expanduser()
    try:
        titles_settings = load_titles_settings()
    except ConfigError as ex:
        print(f"настройки названий не приняты: {ex}", file=sys.stderr)
        return 2
    try:
        plan = build_contract_plan(profiles_dir, model=titles_settings.model)
    except ProfileError as ex:
        print(f"план не построен: {ex}", file=sys.stderr)
        return 2
    _print_plan(plan, apply=args.apply)
    if plan.errors:
        return 1
    if not args.apply:
        return 0
    try:
        updated = apply_contract_plan(plan)
    except ProfileError as ex:
        print(f"apply не выполнен: {ex}", file=sys.stderr)
        return 1
    if not updated:
        print("нечего применять: профили уже в целевом состоянии")
        return 0
    print(f"apply выполнен, обновлено профилей: {len(updated)}")
    for profile_id in updated:
        print(f"  {profile_id}")
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read the script arguments."""
    parser = argparse.ArgumentParser(
        description="Явная title policy четырёх активных профилей production.",
    )
    parser.add_argument(
        "--profiles-dir",
        required=True,
        help="каталог профилей, обычно app_data/profiles",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="записать план; без флага выполняется только dry-run",
    )
    return parser.parse_args(argv)


def _print_plan(plan: ContractPlan, *, apply: bool) -> None:
    """Print the whole plan in a stable operator-facing form."""
    mode = "apply" if apply else "dry-run (ничего не записывается)"
    print(f"profiles: {plan.profiles_dir}")
    print(f"режим: {mode}")
    print()
    for action in plan.actions:
        print(f"  {action.profile_id}: {action.mode.value} — {_STATUS[action.status]}")
    print()
    if plan.errors:
        print(f"Ошибки ({len(plan.errors)}), apply запрещён:")
        for error in plan.errors:
            print(f"  - {error}")
    else:
        print("Профили валидны, блокеров нет.")


if __name__ == "__main__":
    raise SystemExit(main())
