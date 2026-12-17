"""Read-only planning of the explicit production profile split."""

from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path
from typing import Any

from content_factory.constants import CONTENT_DIR, PROFILES_DIR
from content_factory.exceptions import ProfileSplitError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.split import (
    POSTS_PRODUCTION,
    ActionStatus,
    ActiveMapping,
    MappingConfig,
    MigrationPlan,
    SplitMapping,
    SplitPlan,
    SplitStockPlan,
    UniqMapping,
    YamlAction,
)
from content_factory.services.profile_split.assets import (
    _build_posts_data,
    _split_asset_copies,
    _validate_active,
    _validate_split,
    _validate_uniq,
)
from content_factory.services.profile_split.constants import _IDENTITY_KEYS, _UNIQ_KEYS
from content_factory.services.profile_split.inventory import (
    _active_work,
    _existing_profiles,
    _plan_archive,
    _profile_paths,
)
from content_factory.services.profile_split.mapping import _check_slug_collisions
from content_factory.services.profile_split.yaml_io import (
    _changed,
    _ensure_production,
    _keep_video_production,
    _load_yaml,
    _new_uniq_data,
    _renamed,
    _same_identity,
    _set_identity,
)
from content_factory.services.steps import get_photo_goal
from content_factory.services.stock import (
    list_profile_stock_rows,
    profile_photo_moves,
    profile_slugs,
    stock_path_exists,
)


def build_plan(
    mapping: MappingConfig,
    data_dir: Path,
    connection: Connection | None,
    *,
    force: bool,
    now: datetime,
) -> MigrationPlan:
    """Build the plan without writing anything.

    Args:
        mapping: Validated explicit mapping.
        data_dir: Root of the runtime data directory.
        connection: Operational database, or ``None`` when it does not exist.
        force: Allow replacing an existing uniq profile.
        now: Moment used in the archive directory name.

    Returns:
        Plan with separate blockers; apply must not run when it is non-empty.
    """
    blockers = _active_work(connection, now)
    existing = _existing_profiles(data_dir)
    _check_slug_collisions(mapping, blockers)
    active: list[YamlAction] = []
    splits: list[SplitPlan] = []
    for item in mapping.profiles:
        action = _plan_active(item, data_dir, blockers)
        active.append(action)
        if item.split is not None and action.status != "blocked" and action.data is not None:
            split = _plan_split(item, item.split, action.data, data_dir, connection, blockers)
            if split is not None:
                splits.append(split)
    uniq = [_plan_uniq(item, data_dir, force, blockers) for item in mapping.uniq]
    keep = {item.profile_id for item in mapping.profiles}
    keep.update(item.profile_id for item in mapping.uniq)
    keep.update(item.split.profile_id for item in mapping.profiles if item.split is not None)
    archive = _plan_archive(existing, keep, data_dir, now)
    return MigrationPlan(
        data_dir=data_dir,
        mapping=mapping,
        active=active,
        uniq=uniq,
        splits=splits,
        archive=archive,
        existing=tuple(sorted(existing)),
        blockers=blockers,
    )


def _plan_active(
    mapping: ActiveMapping,
    data_dir: Path,
    blockers: list[str],
) -> YamlAction:
    """Plan the identity of one active profile and materialize its recipe."""
    directory, path = _profile_paths(data_dir, mapping.profile_id)
    if not path.is_file():
        blockers.append(f"активный профиль {mapping.profile_id} не найден: {path}")
        return YamlAction(mapping.profile_id, path, "blocked")
    current = _load_yaml(path, blockers)
    if current is None:
        return YamlAction(mapping.profile_id, path, "blocked")
    desired = copy.deepcopy(current)
    _set_identity(desired, mapping.profile_type, mapping.method, mapping.pipeline)
    if not _ensure_production(desired, mapping.profile_id, mapping.method, blockers):
        return YamlAction(mapping.profile_id, path, "blocked")
    if mapping.split is not None and not _keep_video_production(
        desired, mapping.profile_id, blockers
    ):
        return YamlAction(mapping.profile_id, path, "blocked")
    if not _validate_active(desired, mapping.profile_id, directory, data_dir, blockers):
        return YamlAction(mapping.profile_id, path, "blocked")
    changed = _changed(current, desired, _IDENTITY_KEYS)
    return YamlAction(
        mapping.profile_id,
        path,
        "update" if changed else "unchanged",
        desired,
    )


def _plan_uniq(
    mapping: UniqMapping,
    data_dir: Path,
    force: bool,
    blockers: list[str],
) -> YamlAction:
    """Plan the required uniq profile, refusing to replace one without force."""
    directory, path = _profile_paths(data_dir, mapping.profile_id)
    desired_keys = _new_uniq_data(mapping)
    if not path.is_file():
        if directory.exists():
            blockers.append(f"каталог uniq-профиля уже занят: {directory}")
            return YamlAction(mapping.profile_id, path, "blocked")
        if not _validate_uniq(desired_keys, mapping.profile_id, directory, data_dir, blockers):
            return YamlAction(mapping.profile_id, path, "blocked")
        return YamlAction(mapping.profile_id, path, "create", desired_keys)
    current = _load_yaml(path, blockers)
    if current is None:
        return YamlAction(mapping.profile_id, path, "blocked")
    desired = copy.deepcopy(current)
    desired.update(copy.deepcopy(desired_keys))
    changed = _changed(current, desired, _UNIQ_KEYS)
    if changed and not force:
        blockers.append(
            f"uniq-профиль {mapping.profile_id} уже существует и отличается; "
            "повторите с --force, если его можно заменить"
        )
        return YamlAction(mapping.profile_id, path, "blocked")
    if not _validate_uniq(desired, mapping.profile_id, directory, data_dir, blockers):
        return YamlAction(mapping.profile_id, path, "blocked")
    return YamlAction(
        mapping.profile_id,
        path,
        "update" if changed else "unchanged",
        desired,
    )


def _plan_split(
    mapping: ActiveMapping,
    split: SplitMapping,
    source_data: dict[str, Any],
    data_dir: Path,
    connection: Connection | None,
    blockers: list[str],
) -> SplitPlan | None:
    """Plan the optional posts profile, its assets and its photo stock."""
    source_dir, _ = _profile_paths(data_dir, mapping.profile_id)
    target_dir, target_path = _profile_paths(data_dir, split.profile_id)
    profiles_root = data_dir / PROFILES_DIR
    if target_dir.exists() and not target_path.is_file():
        blockers.append(f"каталог split-профиля занят без profile.yaml: {target_dir}")
        return None
    if not target_path.is_file() and not _target_slug_is_free(
        profiles_root, split.profile_id, blockers
    ):
        return None
    action = _plan_posts_yaml(source_data, split, target_path, blockers)
    if action is None or not _validate_split(
        action.data or {}, split.profile_id, target_dir, blockers
    ):
        return None
    try:
        assets = _split_asset_copies(source_dir, target_dir, profiles_root, source_data)
    except ProfileSplitError as ex:
        blockers.append(str(ex))
        return None
    if connection is None:
        blockers.append(
            f"split {mapping.profile_id} -> {split.profile_id} требует БД: "
            "photo_target и строки фотостока некуда переносить"
        )
        return SplitPlan(
            mapping.profile_id,
            split.profile_id,
            YamlAction(split.profile_id, target_path, "blocked"),
            assets,
        )
    stock = _plan_stock(mapping.profile_id, split.profile_id, data_dir, connection, blockers)
    return SplitPlan(
        source_profile_id=mapping.profile_id,
        target_profile_id=split.profile_id,
        yaml=action,
        assets=assets,
        stock=stock,
    )


def _target_slug_is_free(
    profiles_root: Path,
    profile_id: str,
    blockers: list[str],
) -> bool:
    """Return whether no existing profile slug extends the new posts slug."""
    slug = profile_id.replace("/", "_")
    overlapped = sorted(
        (taken, owner)
        for taken, owner in profile_slugs(profiles_root).items()
        if taken == slug or taken.startswith(f"{slug}_")
    )
    if not overlapped:
        return True
    blockers.append(
        f"новый posts-slug {slug} перекрывает slug другого профиля: "
        + ", ".join(f"{taken} ({owner})" for taken, owner in overlapped)
    )
    return False


def _plan_posts_yaml(
    source_data: dict[str, Any],
    split: SplitMapping,
    target_path: Path,
    blockers: list[str],
) -> YamlAction | None:
    """Build the create or update action of the posts profile."""
    if not target_path.is_file():
        return YamlAction(
            split.profile_id,
            target_path,
            "create",
            _build_posts_data(source_data, split),
        )
    current = _load_yaml(target_path, blockers)
    if current is None:
        return None
    if not _same_identity(current, split):
        blockers.append(f"split-профиль {split.profile_id} уже занят другой идентичностью")
        return None
    desired = copy.deepcopy(current)
    _set_identity(desired, split.profile_type, split.method, split.pipeline)
    if "production" not in desired:
        desired["production"] = copy.deepcopy(POSTS_PRODUCTION)
    status: ActionStatus = "update" if _changed(current, desired, _IDENTITY_KEYS) else "unchanged"
    return YamlAction(split.profile_id, target_path, status, desired)


def _plan_stock(
    source_profile_id: str,
    target_profile_id: str,
    data_dir: Path,
    connection: Connection,
    blockers: list[str],
) -> SplitStockPlan:
    """Plan photo files, stock rows and the photo goal of one split.

    An undelivered row must still have its file on disk. A delivered row is
    history: its file may be gone after delivery, so only the row moves and
    its sidecar is never required.
    """
    source_slug = source_profile_id.replace("/", "_")
    target_slug = target_profile_id.replace("/", "_")
    plan = SplitStockPlan()
    slugs = profile_slugs(data_dir / PROFILES_DIR)
    if slugs.get(source_slug) != source_profile_id:
        blockers.append(
            f"slug {source_slug} не разрешается в профиль {source_profile_id}: "
            "префикс фотостока неоднозначен"
        )
        return plan
    for source, destination in profile_photo_moves(
        data_dir / CONTENT_DIR, source_slug, target_slug
    ):
        if source.exists() and destination.exists():
            blockers.append(f"коллизия файлов фотостока: {source} и {destination}")
            continue
        plan.files.append((source, destination))
    for stored, delivered_at in list_profile_stock_rows(
        connection, source_profile_id, ContentType.PHOTO
    ):
        moved = _renamed(stored, source_slug, target_slug)
        if moved is None:
            blockers.append(f"файл фотостока {stored} не начинается с {source_slug}_")
            continue
        source = data_dir / stored
        destination = data_dir / moved
        if delivered_at is None and not source.is_file() and not destination.is_file():
            blockers.append(f"файл фотостока {stored} отсутствует на диске")
            continue
        if source.exists() and destination.exists():
            blockers.append(f"коллизия строк фотостока: {stored} и {moved}")
            continue
        if stock_path_exists(connection, moved):
            blockers.append(f"путь фотостока уже занят: {moved}")
            continue
        plan.rows.append((stored, moved))
    if get_photo_goal(connection, target_profile_id) is None:
        plan.goal = get_photo_goal(connection, source_profile_id)
    return plan
