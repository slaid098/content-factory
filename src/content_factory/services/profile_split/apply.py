"""Apply a profile split plan, including stock moves and the archive."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from content_factory.exceptions import ProfileSplitError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import ProfileIdentity
from content_factory.schemas.profiles.split import (
    ApplyResult,
    ArchivePlan,
    MigrationPlan,
    SplitPlan,
    YamlAction,
)
from content_factory.services.profile_split.inventory import _active_work
from content_factory.services.profile_split.yaml_io import _write_yaml
from content_factory.services.profiles import index_profile, list_profiles, remove_profile
from content_factory.services.steps import move_photo_goal
from content_factory.services.stock import move_profile_stock_row


def apply_plan(
    plan: MigrationPlan,
    connection: Connection | None,
    now: datetime,
) -> ApplyResult:
    """Apply a plan without blockers.

    Profile YAML files are written first, then the split assets and photo
    stock move, and unused profiles go to the archive last. A failure leaves
    enough state for a repeated apply to finish the remaining moves; the
    operator rollback is the snapshot restore from the runbook.

    Args:
        plan: Plan built by :func:`build_plan`.
        connection: Operational database, or ``None`` for a YAML-only plan.
        now: Moment written into moved step settings.

    Returns:
        Summary of the applied changes.

    Raises:
        ProfileSplitError: The plan has blockers, a planned file appeared or
            disappeared, or the migrated registry cannot be read back.
    """
    if plan.blockers:
        raise ProfileSplitError(
            "apply запрещён, сначала устраните блокеры: " + "; ".join(plan.blockers)
        )
    late = _active_work(connection, now)
    if late:
        raise ProfileSplitError("появилась активная работа, повторите dry-run: " + "; ".join(late))
    result = ApplyResult()
    for action in plan.active + plan.uniq:
        _apply_yaml(action, plan.data_dir, result)
    for split in plan.splits:
        _apply_split(split, plan.data_dir, connection, now, result)
    for entry in plan.archive:
        _archive(entry, plan.data_dir, result)
    _verify(plan)
    return result


def _apply_yaml(action: YamlAction, data_dir: Path, result: ApplyResult) -> None:
    """Write one planned YAML file, index it and count the change.

    A failed registry write must not leave a profile file without its row:
    a new profile directory is removed, an updated file is restored from its
    previous bytes, and the registry error is re-raised.
    """
    if action.status == "create":
        if action.data is None:
            raise ProfileSplitError(f"нет данных для создания профиля {action.profile_id}")
        _write_yaml(action.path, action.data)
        try:
            index_profile(data_dir, action.profile_id)
        except BaseException:
            shutil.rmtree(action.path.parent, ignore_errors=True)
            raise
        result.created.append(action.profile_id)
    elif action.status == "update":
        if action.data is None:
            raise ProfileSplitError(f"нет данных для обновления профиля {action.profile_id}")
        previous = action.path.read_bytes()
        _write_yaml(action.path, action.data)
        try:
            index_profile(data_dir, action.profile_id)
        except BaseException:
            action.path.write_bytes(previous)
            raise
        result.updated.append(action.profile_id)


def _apply_split(
    split: SplitPlan,
    data_dir: Path,
    connection: Connection | None,
    now: datetime,
    result: ApplyResult,
) -> None:
    """Create the posts profile, copy its assets and move the photo stock."""
    _apply_yaml(split.yaml, data_dir, result)
    for source, destination in split.assets:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            continue
        if not source.is_file():
            raise ProfileSplitError(f"исчез файл split-профиля: {source}")
        shutil.copy2(source, destination)
    for source, destination in split.stock.files:
        _move_file(source, destination)
        result.files += 1
    if connection is None:
        return
    connection.begin()
    try:
        for stored, moved in split.stock.rows:
            move_profile_stock_row(connection, stored, moved, split.target_profile_id)
            result.rows += 1
        if split.stock.goal is not None and move_photo_goal(
            connection,
            split.source_profile_id,
            split.target_profile_id,
            now.isoformat(),
        ):
            result.goals += 1
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _move_file(source: Path, destination: Path) -> None:
    """Move one planned file without ever replacing the destination."""
    if not source.exists():
        if destination.exists():
            return
        raise ProfileSplitError(f"файл фотостока исчез до apply: {source}")
    if destination.exists():
        raise ProfileSplitError(f"файл фотостока уже существует: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))


def _archive(entry: ArchivePlan, data_dir: Path, result: ApplyResult) -> None:
    """Move one unused profile directory out of the active registry."""
    if entry.destination.exists():
        raise ProfileSplitError(f"архивный путь уже занят: {entry.destination}")
    entry.destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(entry.source), str(entry.destination))
    remove_profile(data_dir, entry.profile_id)
    result.archived.append(entry.profile_id)


def _verify(plan: MigrationPlan) -> None:
    """Read the migrated registry back and check the expected identities."""
    expected = {
        item.profile_id: ProfileIdentity(item.profile_type, item.method, item.pipeline)
        for item in plan.mapping.profiles
    }
    expected.update(
        {
            item.profile_id: ProfileIdentity(item.profile_type, item.method, item.pipeline)
            for item in plan.mapping.uniq
        }
    )
    expected.update(
        {
            item.split.profile_id: ProfileIdentity(
                item.split.profile_type, item.split.method, item.split.pipeline
            )
            for item in plan.mapping.profiles
            if item.split is not None
        }
    )
    profiles = {profile.id: profile for profile in list_profiles(plan.data_dir)}
    for profile_id, identity in sorted(expected.items()):
        profile = profiles.get(profile_id)
        if profile is None:
            raise ProfileSplitError(
                f"после apply профиль {profile_id} не читается строгим registry; "
                "восстановите снимок из runbook"
            )
        if (
            profile.profile_type is not identity.profile_type
            or profile.method is not identity.method
            or profile.pipeline != identity.pipeline
        ):
            raise ProfileSplitError(
                f"после apply у профиля {profile_id} другая идентичность; "
                "восстановите снимок из runbook"
            )
    for entry in plan.archive:
        if entry.source.exists():
            raise ProfileSplitError(f"unused-профиль не архивирован: {entry.source}")
