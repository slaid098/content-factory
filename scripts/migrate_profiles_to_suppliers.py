#!/usr/bin/env python3
"""Migrate legacy profiles to a supplier plus a recipe-only profile.

The core of the migration and the method slices live here. A legacy
``programmatic`` photo profile (``production.producer: card``) becomes one
supplier with a ``background -> stash`` recipe and a recipe-only profile with
``claim -> [llm -> prompts -> prompts] -> overlay -> sidecar -> publish``. A
legacy ``programmatic`` video profile (``production.producer: script``)
becomes a ``background -> procedural_video -> stash`` supplier and a
``claim -> [llm -> prompts -> prompts] -> overlay -> [llm] -> sidecar ->
publish`` profile. A legacy ``uniqueization`` profile imports its sources into
the raw pool and becomes a ``claim -> uniq -> uniq_qc -> [llm] -> sidecar ->
publish`` recipe: the original ``profile.yaml`` is kept next to it as
``uniq_engine.yaml``, ``supplier.yaml`` is never written and no step changes
the media, because the uniqueization publish checks the ``copy_sha256`` of the
``uniq_qc`` result. A legacy ``generation`` profile (``production.producer:
vast``) becomes a ``server -> patch -> comfy -> download -> stash`` supplier
built from its ``workflow.json``/``workflow_roles.json`` and a
``claim -> [llm -> prompts -> prompts] -> overlay -> [llm] -> sidecar ->
publish`` recipe; ``posts`` generation is rejected with an explicit error.

Run inside the api container:

    python scripts/migrate_profiles_to_suppliers.py --data-dir /app/app_data
    python scripts/migrate_profiles_to_suppliers.py --data-dir /app/app_data --apply

Without ``--apply`` the command builds and validates the complete plan of every
selected profile and writes nothing: no directory, asset, raw file, database
row, ``profile.yaml`` or ``supplier.yaml``. Apply writes atomically with a
temp file in the target directory and is all-or-nothing per profile: on any
error the touched files of that profile are restored, and the remaining
profiles still run. A profile that is already recipe-only with ``claim`` as the
first step is skipped, so a repeated apply neither rewrites files nor adds
rows. Existing files with different content are never overwritten silently.

The suppliers are validated by the recipe loader and, after an apply, by
:func:`content_factory.services.suppliers.registry.get_supplier`. The script
imports only modules that survive the legacy removal: cubes, the supplier
registry, step settings, the profile registry and the filesystem helpers.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import (
    CONFIG_DIR,
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    SOURCES_DIR,
    SUPPLIERS_DIR,
)
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect, connect_readonly, db_exists
from content_factory.db.steps import get_settings
from content_factory.exceptions.errors import DatabaseError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, CubeItem, CubeOutcomeStatus
from content_factory.schemas.cubes.overlay import LegacyCardStyle
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.registry import ProductionMethod, ProfileType
from content_factory.services.cubes import CubeError, plan_variants, read_variants
from content_factory.services.cubes.patch import PatchCube
from content_factory.services.profiles.registry import is_safe_profile_id, is_storage_profile_id
from content_factory.services.suppliers.registry import get_supplier
from content_factory.utils.filesystem import read_yaml_mapping
from content_factory.utils.profiles import (
    read_profile_delivery,
    read_profile_identity,
    read_profile_language,
    read_profile_method,
    read_profile_summary,
    read_profile_theme,
    read_profile_title,
    read_profile_type,
)
from content_factory.utils.prompt_library import (
    read_library_role,
    read_negative_prompt,
    read_text_cards,
)
from content_factory.utils.prompts import age_text, read_look_overrides, read_template_file

PROFILE_FILENAME = "profile.yaml"
SUPPLIER_FILENAME = "supplier.yaml"
DEFAULT_TARGET = 20
DEFAULT_REFILL_AT = 2

_SHARED_DIR = "_shared"
_RESERVED_DIRS = frozenset({_SHARED_DIR, "supplier"})
_SOURCES_PREFIX = "sources"
_SUPPLIER_PREFIX = "sup"
_RAW_DIR = "raw"
_RAW_VARIANT = "main"
_ENGINE_FILENAME = "uniq_engine.yaml"
_MAX_SUPPLIER_ID = 64
_WORKFLOW_FILENAME = "workflow.json"
_WORKFLOW_ROLES_FILENAME = "workflow_roles.json"
_WORKFLOWS_DIR = "workflows"
_DEFAULT_WORKFLOW = "video_gen_workflow.json"
_SCENE_TEMPLATES = ("prompt_template.txt", "video_prompt.txt")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")
_PROMPT_PLACEHOLDER_RE = re.compile(r"\{[\w.-]+\}")
_SPIN_RE = re.compile(r"\{[^{}|]+\|[^{}]+\}")
_CARD_QA = ("image",)
_VIDEO_QA = ("clef", "mp4")
_GENERATION_REQUIRED = ("count", "width", "height", "frames", "fps", "image", "gpu", "max_cost")
_WORKFLOW_REQUIRED_ROLES = ("video_latent", "prompt", "conditioning", "sampler", "output")
_WORKFLOW_OPTIONAL_ROLES = ("audio_latent", "negative")
_RENT_INT_KEYS = ("disk_space", "gpu_ram", "inet_down")
_RENT_FLOAT_KEYS = ("inet_up_cost", "inet_down_cost")
_RENT_KEYS = frozenset((*_RENT_INT_KEYS, *_RENT_FLOAT_KEYS))
_BACKGROUND_STYLES = frozenset({"night_glass", "velvet", "graphite"})
_BACKGROUND_PALETTE = ("top", "bottom", "glow", "accent")
_AUDIO_SUFFIXES = (".mp3", ".wav")
_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mpeg", ".mpg"})
_UNIQ_PROFILE_CUBES = frozenset({"claim", "uniq", "uniq_qc", "llm", "sidecar", "publish"})
_UNIQ_QC_KEYS = frozenset({"content_id", "content_id_bin", "timeout_s"})
_UNIQ_CONTENT_ID_KEYS = frozenset({"max_similarity", "allow_unchecked_content_id"})
_UNIQ_UNSUPPORTED_QC_KEYS = ("max_copy_similarity", "max_similarity", "ffprobe")
_UNIQ_MEDIA_KEYS = (
    "overlay",
    "style",
    "format",
    "width",
    "height",
    "fps",
    "frames",
    "crop",
    "audio",
    "audio_dir",
    "music",
    "keep_audio",
    "assembly",
    "looks",
    "look_overrides",
    "workflow",
    "prompt_template",
    "negative_prompt",
)
_UNIQ_GENERATOR_KEYS = ("production", "generator")
_TEXT_JSON_PROMPT = (
    "Верни строго JSON-объект без пояснений и без markdown. "
    'Поля: "block1" — первый блок карточки, "block2" — второй блок или CTA '
    '(пустая строка, если второго блока нет), "text" — полный текст карточки. '
    "Не используй старую разметку <result><block>."
)
_TEXT_SCHEMA: Mapping[str, Mapping[str, str]] = {
    "block1": {"type": "string"},
    "block2": {"type": "string"},
    "text": {"type": "string"},
}
_VIDEO_TEXT_JSON_PROMPT = (
    "Верни строго JSON-объект без пояснений и без markdown. "
    'Поля: "block1" — первый блок текста ролика, "block2" — второй блок '
    "(пустая строка, если второго блока нет). "
    "Не используй старую разметку <result><block>."
)
_VIDEO_TEXT_SCHEMA: Mapping[str, Mapping[str, str]] = {
    "block1": {"type": "string"},
    "block2": {"type": "string"},
}
_TITLE_JSON_PROMPT = (
    "Верни строго JSON-объект без пояснений и без markdown. "
    'Поле: "title" — короткое непустое название ролика на языке профиля.'
)
_TITLE_SCHEMA: Mapping[str, Mapping[str, str]] = {"title": {"type": "string"}}
_LEGACY_STYLE_KEYS = frozenset(item.name for item in fields(LegacyCardStyle))
_STYLE_COLORS = frozenset(
    {"text_color", "text_bg_color", "block2_bg", "block2_text", "footer_color", "footer_accent"}
)
_STYLE_ALPHAS = frozenset({"text_bg_alpha", "block2_alpha", "footer_alpha"})
_STYLE_FLAGS = frozenset({"hug_text", "keep_lines", "cta_divider", "merge_blocks"})
_STYLE_TEXT = frozenset({"footer_text", "footer_note"})
_STYLE_NUMBERS = frozenset(
    {
        "size",
        "block1_y",
        "block2_y",
        "gap",
        "max_text_width",
        "card_width",
        "text_pad_x",
        "cta_scale",
        "footer_size",
        "footer_gap",
    }
)
_STYLE_RANGES: Mapping[str, tuple[float | None, float | None]] = {
    "size": (0.0, None),
    "gap": (0.0, 1.0),
    "max_text_width": (0.2, 0.9),
    "card_width": (0.2, 0.9),
    "text_pad_x": (0.01, 0.10),
    "cta_scale": (0.8, 2.0),
    "footer_size": (0.01, 0.06),
    "footer_gap": (0.0, 0.1),
}
_STYLE_POSITIVE = frozenset({"size"})
_FORBIDDEN_PROFILE_CUBES = frozenset(
    {
        "background",
        "procedural_video",
        "server",
        "comfy",
        "download",
        "stash",
        "uniq",
        "uniq_qc",
    }
)
_REQUIRED_PUBLISH_KEYS = ("niche", "language", "profile_id")
_KEPT_PROFILE_KEYS = (
    "name",
    "profile_type",
    "method",
    "pipeline",
    "theme",
    "niche",
    "language",
    "profile_id",
    "title",
    "summary",
    "delivery",
)

_LEGACY_PIPELINES: Mapping[tuple[ProfileType, ProductionMethod], tuple[tuple[str, ...], ...]] = {
    (ProfileType.SHORTS, ProductionMethod.GENERATION): (
        ("generation", "assembly"),
        ("generation", "text", "assembly"),
    ),
    (ProfileType.SHORTS, ProductionMethod.PROGRAMMATIC): (
        ("generation", "assembly"),
        ("generation", "text", "assembly"),
    ),
    (ProfileType.POSTS, ProductionMethod.PROGRAMMATIC): (("generation", "text", "assembly"),),
    (ProfileType.SHORTS, ProductionMethod.UNIQUEIZATION): (
        ("uniq", "qc", "assembly"),
        ("uniq", "qc", "text", "assembly"),
    ),
}
"""Pipelines the pre-migration loader accepted, including the retired uniq blocks."""


@dataclass(frozen=True, slots=True)
class _LegacyIdentity:
    """Type, method and pipeline of a profile written before the migration."""

    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[str, ...]

    @property
    def wants_text(self) -> bool:
        """Return whether the legacy pipeline declares a text stage."""
        return "text" in self.pipeline


def _legacy_identity(data: Mapping[str, Any], label: str) -> _LegacyIdentity:
    """Read and validate the identity of a legacy profile.

    The migrated output no longer accepts the retired ``uniq`` and ``qc``
    pipeline blocks, so the script validates the source pipeline against its
    own allowlist instead of the current profile rules.
    """
    profile_type = read_profile_type(data, label)
    method = read_profile_method(data, label)
    raw = data.get("pipeline")
    if not isinstance(raw, list) or not raw:
        raise _ProfileError(f"в профиле {label} pipeline должен быть непустым списком")
    if any(not isinstance(value, str) for value in raw):
        raise _ProfileError(f"в профиле {label} pipeline должен состоять из строк")
    pipeline = tuple(value.strip() for value in raw)
    allowed = _LEGACY_PIPELINES.get((profile_type, method))
    if allowed is None:
        raise _ProfileError(
            f"в профиле {label} сочетание {profile_type.value}/{method.value} не поддержано"
        )
    if pipeline not in allowed:
        expected = ", ".join(str(list(item)) for item in allowed)
        raise _ProfileError(
            f"в профиле {label} pipeline {list(pipeline)} недопустим для "
            f"{profile_type.value}/{method.value}: ожидается {expected}"
        )
    return _LegacyIdentity(profile_type=profile_type, method=method, pipeline=pipeline)


class MigrationError(Exception):
    """The migration cannot start because the request itself is invalid."""


class _ProfileError(Exception):
    """One profile cannot be migrated; the reason is reported per profile."""


@dataclass(frozen=True, slots=True)
class MigrationAction:
    """One planned or applied write of a profile migration."""

    kind: str
    target: str
    change: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ProfileMigration:
    """Result of one profile: planned actions and errors with reasons."""

    profile_id: str
    method: str = ""
    supplier_id: str | None = None
    status: str = "planned"
    actions: tuple[MigrationAction, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MigrationReport:
    """Results of all selected profiles in deterministic id order."""

    results: tuple[ProfileMigration, ...]
    apply: bool = False

    @property
    def errors(self) -> tuple[str, ...]:
        """Return every profile error as ``id: reason`` lines."""
        return tuple(
            f"{result.profile_id}: {error}" for result in self.results for error in result.errors
        )

    @property
    def ok(self) -> bool:
        """Return whether every selected profile finished without errors."""
        return not self.errors

    @property
    def exit_code(self) -> int:
        """Return ``0`` without errors and ``1`` when any profile failed."""
        return 0 if self.ok else 1


@dataclass(frozen=True, slots=True)
class _Layout:
    """Resolved data, profiles and sources directories."""

    data_dir: Path
    profiles_dir: Path
    sources_dir: Path


@dataclass(frozen=True, slots=True)
class _FileWrite:
    """One atomic file write of a profile plan."""

    kind: str
    path: Path
    payload: bytes
    detail: str = ""
    source: Path | None = None


@dataclass(frozen=True, slots=True)
class _RawItemWrite:
    """One ``raw_items`` row imported from a legacy sources directory."""

    raw_id: str
    supplier_id: str
    variant_id: str
    content_type: str
    path: str
    meta: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _ProfilePlan:
    """Validated all-or-nothing plan of one profile."""

    profile_id: str
    method: str
    supplier_id: str | None
    writes: tuple[_FileWrite, ...]
    actions: tuple[MigrationAction, ...]
    raw_items: tuple[_RawItemWrite, ...] = ()


@dataclass(slots=True)
class _RunState:
    """Shared read-only state of one migration run."""

    layout: _Layout
    apply: bool
    args_target: int | None
    args_refill_at: int | None
    connection: Any = None
    write_connection: Any = None
    config_goal: GeneratorConfig | None = None
    config_error: str | None = None
    config_loaded: bool = False
    claimed_suppliers: dict[str, str] = field(default_factory=dict)

    def close(self) -> None:
        """Close the optional database connections."""
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.write_connection is not None:
            self.write_connection.close()
            self.write_connection = None


def migrate_profiles_to_suppliers(
    *,
    data_dir: str | Path | None = None,
    profiles_dir: str | Path | None = None,
    sources_dir: str | Path | None = None,
    apply: bool = False,
    profile_ids: Sequence[str] | None = None,
    target: int | None = None,
    refill_at: int | None = None,
) -> MigrationReport:
    """Migrate the selected legacy profiles and return the per-profile report.

    Args:
        data_dir: Runtime data directory; one of it and ``profiles_dir`` is
            required.
        profiles_dir: Directory of profiles; defaults to
            ``<data_dir>/profiles`` and must lie inside ``data_dir``.
        sources_dir: Sources directory; defaults to ``<data_dir>/sources`` and
            must lie inside ``data_dir``.
        apply: Write the plans; ``False`` only validates and reports them.
        profile_ids: Exact profile ids to process; all discovered profiles
            when omitted. An unknown id becomes an error result.
        target: Supplier target override of every migrated supplier.
        refill_at: Supplier refill threshold override.

    Returns:
        Report with the sorted results of every selected profile.

    Raises:
        MigrationError: The paths are inconsistent or unsafe.
    """
    layout = _resolve_layout(data_dir, profiles_dir, sources_dir)
    discovered, discovery_errors = _discover_profiles(layout.profiles_dir)
    args_error = _args_error(target, refill_at)
    state = _RunState(
        layout=layout,
        apply=apply,
        args_target=target,
        args_refill_at=refill_at,
        connection=_open_database(layout),
    )
    try:
        selected = _selected_ids(
            tuple(sorted({*discovered, *discovery_errors})),
            profile_ids,
        )
        if args_error is not None:
            results = [_failed(profile_id, args_error) for profile_id in selected]
        else:
            results = [
                _migrate_one(state, profile_id, discovery_errors.get(profile_id))
                for profile_id in selected
            ]
    finally:
        state.close()
    return MigrationReport(results=tuple(results), apply=apply)


def _args_error(target: int | None, refill_at: int | None) -> str | None:
    """Validate the argument overrides before any profile is planned."""
    if target is not None and (isinstance(target, bool) or target < 1):
        return f"--target должен быть целым >= 1: {target!r}"
    if refill_at is not None and (isinstance(refill_at, bool) or refill_at < 0):
        return f"--refill-at должен быть целым >= 0: {refill_at!r}"
    if target is not None and refill_at is not None and refill_at >= target:
        return f"--refill-at ({refill_at}) должен быть меньше --target ({target})"
    return None


def _resolve_layout(
    data_dir: str | Path | None,
    profiles_dir: str | Path | None,
    sources_dir: str | Path | None,
) -> _Layout:
    """Resolve and validate the three migration directories."""
    data_arg = Path(data_dir).expanduser() if data_dir is not None else None
    profiles_arg = Path(profiles_dir).expanduser() if profiles_dir is not None else None
    if data_arg is None and profiles_arg is None:
        raise MigrationError("укажите --data-dir и/или --profiles-dir")
    if data_arg is None:
        assert profiles_arg is not None
        data_arg = profiles_arg.parent
    if profiles_arg is None:
        profiles_arg = data_arg / PROFILES_DIR
    if data_arg.is_symlink():
        raise MigrationError(f"data_dir не может быть symlink: {data_arg}")
    _reject_symlink_below(profiles_arg, data_arg, "--profiles-dir")
    sources_arg = (
        Path(sources_dir).expanduser() if sources_dir is not None else data_arg / SOURCES_DIR
    )
    _reject_symlink_below(sources_arg, data_arg, "--sources-dir")
    resolved_data = data_arg.resolve(strict=False)
    resolved_profiles = _inside(profiles_arg, resolved_data, "--profiles-dir")
    resolved_sources = _inside(sources_arg, resolved_data, "--sources-dir")
    if not resolved_data.is_dir():
        raise MigrationError(f"data_dir не существует или не каталог: {resolved_data}")
    return _Layout(
        data_dir=resolved_data,
        profiles_dir=resolved_profiles,
        sources_dir=resolved_sources,
    )


def _reject_symlink_below(path: Path, root: Path, label: str) -> None:
    """Reject a symlink between *root* and *path* before resolving it."""
    absolute = path.absolute()
    root_absolute = root.absolute()
    if absolute != root_absolute and not absolute.is_relative_to(root_absolute):
        raise MigrationError(f"{label} должен находиться внутри data_dir {root}: {path}")
    current = absolute
    while current != root_absolute:
        if current.is_symlink():
            raise MigrationError(f"{label} не может быть symlink: {current}")
        current = current.parent


def _inside(path: Path, root: Path, label: str) -> Path:
    """Resolve *path* and prove it stays inside *root*."""
    resolved = path.resolve(strict=False)
    if resolved != root and not resolved.is_relative_to(root):
        raise MigrationError(f"{label} должен находиться внутри data_dir {root}: {path}")
    return resolved


def _open_database(layout: _Layout) -> Any:
    """Open the operational database read-only when it already exists."""
    db_path = layout.data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return None
    try:
        return connect_readonly(db_path)
    except (DatabaseError, OSError) as ex:
        raise MigrationError(f"не удалось открыть БД {db_path}: {ex}") from ex


def _write_connection(state: _RunState) -> Any:
    """Open the writable database lazily, only when raw items must be inserted."""
    if state.write_connection is None:
        db_path = state.layout.data_dir / DB_DIR / DB_FILENAME
        try:
            state.write_connection = connect(db_path)
        except (DatabaseError, OSError) as ex:
            raise _ProfileError(f"не удалось открыть БД {db_path}: {ex}") from ex
    return state.write_connection


def _selected_ids(
    discovered: Sequence[str],
    profile_ids: Sequence[str] | None,
) -> tuple[str, ...]:
    """Return the deterministic processing order of the selected profiles."""
    if profile_ids is None:
        return tuple(sorted(discovered))
    return tuple(sorted(set(profile_ids)))


def _migrate_one(
    state: _RunState,
    profile_id: str,
    discovery_error: str | None,
) -> ProfileMigration:
    """Plan and optionally apply one profile without leaking its errors."""
    if discovery_error is not None:
        return _failed(profile_id, discovery_error)
    if any(part in _RESERVED_DIRS for part in profile_id.split("/")):
        return _failed(
            profile_id,
            f"служебный каталог профиля {profile_id!r} не мигрируется",
        )
    if not is_storage_profile_id(profile_id):
        return _failed(profile_id, f"небезопасный id профиля: {profile_id!r}")
    directory = state.layout.profiles_dir / profile_id
    if directory.is_symlink():
        return _failed(profile_id, f"каталог профиля не может быть symlink: {directory}")
    profile_path = directory / PROFILE_FILENAME
    if profile_path.is_symlink():
        return _failed(profile_id, f"{PROFILE_FILENAME} не может быть symlink")
    if not profile_path.is_file():
        return _failed(profile_id, f"профиль не найден: {profile_path}")
    try:
        data = read_yaml_mapping(profile_path, PROFILE_FILENAME)
    except ValueError as ex:
        return _failed(profile_id, str(ex))
    method = str(data.get("method") or "")
    if _is_migrated(data):
        return ProfileMigration(
            profile_id=profile_id,
            method=method,
            status="skipped",
        )
    if "recipe" in data:
        return _failed(
            profile_id,
            "профиль уже содержит recipe, но не соответствует мигрированной форме: "
            "ручная правка, миграция не выполняется",
            method=method,
        )
    try:
        plan = _build_plan(state, profile_id, directory, data)
        if state.apply:
            _apply_plan(state, plan)
        return ProfileMigration(
            profile_id=profile_id,
            method=plan.method,
            supplier_id=plan.supplier_id,
            status="applied" if state.apply else "planned",
            actions=plan.actions,
        )
    except (_ProfileError, ProfileError, MigrationError, DatabaseError, OSError, ValueError) as ex:
        return _failed(profile_id, str(ex), method=method)


def _failed(profile_id: str, reason: str, *, method: str = "") -> ProfileMigration:
    """Build one failed profile result."""
    return ProfileMigration(profile_id=profile_id, method=method, errors=(reason,))


def _build_plan(
    state: _RunState,
    profile_id: str,
    directory: Path,
    data: Mapping[str, Any],
) -> _ProfilePlan:
    """Validate one profile and build its complete write plan."""
    identity = _legacy_identity(data, profile_id)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        supplier_id = _supplier_id(profile_id, identity.method)
        plan = _plan_uniqueization(
            state,
            profile_id=profile_id,
            directory=directory,
            data=data,
            wants_text=identity.wants_text,
            supplier_id=supplier_id,
        )
        _claim_supplier(state, supplier_id, profile_id)
        return plan
    if identity.method is ProductionMethod.PROGRAMMATIC:
        supplier_id = _supplier_id(profile_id, identity.method)
        goal = _goal_for_profile(state, profile_id)
        if identity.profile_type is ProfileType.POSTS:
            plan = _plan_photo(
                state,
                profile_id=profile_id,
                directory=directory,
                data=data,
                wants_text=identity.wants_text,
                supplier_id=supplier_id,
                goal=goal,
            )
        else:
            plan = _plan_video(
                state,
                profile_id=profile_id,
                directory=directory,
                data=data,
                wants_text=identity.wants_text,
                supplier_id=supplier_id,
                goal=goal,
            )
        _claim_supplier(state, supplier_id, profile_id)
        return plan
    if identity.method is ProductionMethod.GENERATION:
        if identity.profile_type is not ProfileType.SHORTS:
            raise _ProfileError(
                f"профиль {profile_id}: posts+generation не поддерживается: "
                "generation выпускает только video"
            )
        supplier_id = _supplier_id(profile_id, identity.method)
        goal = _goal_for_profile(state, profile_id)
        plan = _plan_generation(
            state,
            profile_id=profile_id,
            directory=directory,
            data=data,
            wants_text=identity.wants_text,
            supplier_id=supplier_id,
            goal=goal,
        )
        _claim_supplier(state, supplier_id, profile_id)
        return plan
    raise _ProfileError(
        f"метод {identity.method.value}/{identity.profile_type.value} "
        "не поддержан этим срезом миграции: переносятся programmatic/photo "
        "(production.producer: card), programmatic/video "
        "(production.producer: script), generation/video (production.producer: vast) "
        "и uniqueization"
    )


def _claim_supplier(state: _RunState, supplier_id: str, profile_id: str) -> None:
    """Reject two profiles whose deterministic supplier ids collide."""
    owner = state.claimed_suppliers.get(supplier_id)
    if owner is not None and owner != profile_id:
        raise _ProfileError(
            f"supplier_id {supplier_id!r} уже занят профилем {owner}: "
            "два профиля дают один supplier_id"
        )
    state.claimed_suppliers[supplier_id] = profile_id


def _supplier_id(profile_id: str, method: ProductionMethod) -> str:
    """Build a deterministic safe supplier id from a profile id."""
    prefix = _SOURCES_PREFIX if method is ProductionMethod.UNIQUEIZATION else _SUPPLIER_PREFIX
    parts = profile_id.split("/")
    raw = "-".join((prefix, *parts))
    slug = _slug(raw)
    if not slug:
        raise _ProfileError(f"не удалось построить supplier_id из {profile_id!r}")
    if len(slug) > _MAX_SUPPLIER_ID:
        digest = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug[: _MAX_SUPPLIER_ID - 9].rstrip('-')}-{digest}"
    return slug


def _slug(value: str) -> str:
    """Lowercase a value to a safe ``[a-z0-9][a-z0-9_-]*`` slug."""
    return _SLUG_RE.sub("-", value.lower()).strip("-")


def _goal_for_profile(state: _RunState, profile_id: str) -> GeneratorConfig:
    """Resolve the supplier goal: args, step settings row, config, defaults."""
    target = state.args_target
    refill_at = state.args_refill_at
    if state.connection is not None:
        base = (
            _config_goal(state)
            if target is None or refill_at is None
            else GeneratorConfig(DEFAULT_TARGET, DEFAULT_REFILL_AT)
        )
        settings = get_settings(state.connection, profile_id, "generation", base)
        if target is None:
            target = settings.target
        if refill_at is None:
            refill_at = settings.refill_at
    elif target is None or refill_at is None:
        config = _config_goal(state)
        target = config.target if target is None else target
        refill_at = config.refill_at if refill_at is None else refill_at
    assert target is not None and refill_at is not None
    _validate_goal(target, refill_at, "поставщика")
    return GeneratorConfig(target=target, refill_at=refill_at)


def _config_goal(state: _RunState) -> GeneratorConfig:
    """Read ``generator.target``/``generator.refill_at`` from ``config.yaml``."""
    if state.config_loaded:
        if state.config_error is not None:
            raise _ProfileError(state.config_error)
        assert state.config_goal is not None
        return state.config_goal
    state.config_loaded = True
    path = state.layout.data_dir / CONFIG_DIR / "config.yaml"
    if path.is_symlink():
        state.config_error = f"config.yaml не может быть symlink: {path}"
        raise _ProfileError(state.config_error)
    if not path.is_file():
        state.config_goal = GeneratorConfig(target=DEFAULT_TARGET, refill_at=DEFAULT_REFILL_AT)
        return state.config_goal
    try:
        raw = read_yaml_mapping(path, "config.yaml")
    except ValueError as ex:
        state.config_error = str(ex)
        raise _ProfileError(state.config_error) from ex
    section = raw.get("generator")
    if section is None:
        state.config_goal = GeneratorConfig(target=DEFAULT_TARGET, refill_at=DEFAULT_REFILL_AT)
        return state.config_goal
    if not isinstance(section, Mapping):
        state.config_error = "config.generator должен быть словарём"
        raise _ProfileError(state.config_error)
    target = _config_int(section, "target", DEFAULT_TARGET)
    refill_at = _config_int(section, "refill_at", DEFAULT_REFILL_AT)
    _validate_goal(target, refill_at, "config.generator")
    state.config_goal = GeneratorConfig(target=target, refill_at=refill_at)
    return state.config_goal


def _config_int(section: Mapping[str, Any], key: str, default: int) -> int:
    """Read one validated integer of the generator config section."""
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _ProfileError(f"config.generator.{key} должен быть целым")
    return value


def _validate_goal(target: int, refill_at: int, label: str) -> None:
    """Require ``target >= 1`` and ``0 <= refill_at < target``."""
    if isinstance(target, bool) or not isinstance(target, int) or target < 1:
        raise _ProfileError(f"target {label} должен быть целым >= 1: {target!r}")
    if isinstance(refill_at, bool) or not isinstance(refill_at, int) or refill_at < 0:
        raise _ProfileError(f"refill_at {label} должен быть целым >= 0: {refill_at!r}")
    if refill_at >= target:
        raise _ProfileError(f"refill_at {label} ({refill_at}) должен быть меньше target ({target})")


def _plan_photo(
    state: _RunState,
    *,
    profile_id: str,
    directory: Path,
    data: Mapping[str, Any],
    wants_text: bool,
    supplier_id: str,
    goal: GeneratorConfig,
) -> _ProfilePlan:
    """Build the supplier and the recipe-only profile of a photo card profile."""
    width, height = _card_size(data, profile_id)
    _card_production(data, profile_id)
    _reject_legacy_quality(directory, data, profile_id)
    style = _legacy_style(data, profile_id)
    theme = read_profile_theme(data, profile_id)
    language = _explicit_language(data, profile_id)
    publish_profile = _publish_profile_id(data, profile_id)
    text_asset = _text_asset(directory, data, profile_id, state.layout.profiles_dir, wants_text)
    looks = _read_looks(directory, profile_id)
    supplier_variants = _supplier_variants(style, looks)
    supplier_payload = _supplier_payload(
        goal, profile_id, supplier_id, supplier_variants, width, height
    )
    _validate_supplier(
        supplier_id,
        supplier_payload,
        state.layout,
        content_type="photo",
        cubes=("background", "stash"),
    )

    profile_payload = _profile_payload(
        data,
        profile_id=profile_id,
        supplier_id=supplier_id,
        variants=tuple(supplier_variants),
        style=style,
        width=width,
        height=height,
        crop=_crop(data, profile_id),
        theme=theme,
        language=language,
        publish_profile=publish_profile,
        wants_text=wants_text,
        text_asset=text_asset,
    )
    _validate_profile(profile_id, directory, profile_payload)

    writes = [
        _FileWrite(
            kind="supplier",
            path=state.layout.data_dir / SUPPLIERS_DIR / supplier_id / SUPPLIER_FILENAME,
            payload=_dump_yaml(supplier_payload),
            detail=f"поставщик {supplier_id}",
        )
    ]
    if text_asset is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=directory / "recipe" / "text_prompt.txt",
                payload=text_asset.prompt.encode("utf-8"),
                detail="текстовый промпт",
            )
        )
    if text_asset is not None and text_asset.copy_to is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=text_asset.copy_to,
                payload=text_asset.payload,
                detail=f"шрифт {text_asset.copy_to.name}",
            )
        )
    writes.append(
        _FileWrite(
            kind="profile",
            path=directory / PROFILE_FILENAME,
            payload=_dump_yaml(profile_payload),
            detail="recipe-only профиль",
        )
    )
    actions = _check_conflicts(writes, directory, state.layout.data_dir)
    return _ProfilePlan(
        profile_id=profile_id,
        method=ProductionMethod.PROGRAMMATIC.value,
        supplier_id=supplier_id,
        writes=tuple(writes),
        actions=_actions(writes, actions),
    )


@dataclass(frozen=True, slots=True)
class _TitleSource:
    """Legacy source of the non-empty video title: fixed value or LLM step."""

    fixed: str | None = None
    config: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _VideoLook:
    """One legacy look that becomes a separate background variant."""

    variant: str
    style: Mapping[str, Any]


def _plan_video(
    state: _RunState,
    *,
    profile_id: str,
    directory: Path,
    data: Mapping[str, Any],
    wants_text: bool,
    supplier_id: str,
    goal: GeneratorConfig,
) -> _ProfilePlan:
    """Build the supplier and the recipe-only profile of a video profile."""
    width, height, frames, fps = _video_params(data, profile_id)
    _video_production(data, profile_id)
    _reject_legacy_quality(directory, data, profile_id)
    style = _legacy_style(data, profile_id)
    theme = read_profile_theme(data, profile_id)
    language = _explicit_language(data, profile_id)
    publish_profile = _publish_profile_id(data, profile_id)
    title = _video_title(data, profile_id)
    text_asset = _text_asset(
        directory,
        data,
        profile_id,
        state.layout.profiles_dir,
        wants_text,
        content_type="video",
    )
    audio = _video_audio(directory, data, profile_id)
    looks = _video_looks(directory, profile_id)
    supplier_variants = {look.variant: look.style for look in looks}
    supplier_payload = _video_supplier_payload(
        goal,
        profile_id,
        supplier_id,
        supplier_variants,
        width=width,
        height=height,
        frames=frames,
        fps=fps,
    )
    _validate_supplier(
        supplier_id,
        supplier_payload,
        state.layout,
        content_type="video",
        cubes=("background", "procedural_video", "stash"),
    )

    profile_payload = _video_profile_payload(
        data,
        profile_id=profile_id,
        supplier_id=supplier_id,
        variants=tuple(supplier_variants),
        style=style,
        width=width,
        height=height,
        crop=_crop(data, profile_id),
        fps=fps,
        theme=theme,
        language=language,
        publish_profile=publish_profile,
        audio=audio,
        text_asset=text_asset,
        title=title,
    )
    _validate_profile(profile_id, directory, profile_payload)

    writes = [
        _FileWrite(
            kind="supplier",
            path=state.layout.data_dir / SUPPLIERS_DIR / supplier_id / SUPPLIER_FILENAME,
            payload=_dump_yaml(supplier_payload),
            detail=f"поставщик {supplier_id}",
        )
    ]
    if text_asset is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=directory / "recipe" / "text_prompt.txt",
                payload=text_asset.prompt.encode("utf-8"),
                detail="текстовый промпт",
            )
        )
    if text_asset is not None and text_asset.copy_to is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=text_asset.copy_to,
                payload=text_asset.payload,
                detail=f"шрифт {text_asset.copy_to.name}",
            )
        )
    writes.append(
        _FileWrite(
            kind="profile",
            path=directory / PROFILE_FILENAME,
            payload=_dump_yaml(profile_payload),
            detail="recipe-only профиль",
        )
    )
    actions = _check_conflicts(writes, directory, state.layout.data_dir)
    return _ProfilePlan(
        profile_id=profile_id,
        method=ProductionMethod.PROGRAMMATIC.value,
        supplier_id=supplier_id,
        writes=tuple(writes),
        actions=_actions(writes, actions),
    )


@dataclass(frozen=True, slots=True)
class _SourceFile:
    """One legacy uniqueization source file with its stable identity."""

    key: str
    path: Path
    digest: str


def _plan_uniqueization(
    state: _RunState,
    *,
    profile_id: str,
    directory: Path,
    data: Mapping[str, Any],
    wants_text: bool,
    supplier_id: str,
) -> _ProfilePlan:
    """Build the raw pool import and the claim-first uniqueization recipe."""
    present = [key for key in _UNIQ_GENERATOR_KEYS if key in data]
    if present:
        raise _ProfileError(
            f"профиль {profile_id}: uniqueization запрещает legacy-поля {', '.join(present)}"
        )
    theme = read_profile_theme(data, profile_id)
    language = _explicit_language(data, profile_id)
    publish_profile = _publish_profile_id(data, profile_id)
    _reject_uniq_media_mutation(directory, data, profile_id)
    text_asset = _uniq_text_asset(
        directory,
        data,
        profile_id,
        state.layout.profiles_dir,
        wants_text,
    )
    engine_path = directory / _ENGINE_FILENAME
    engine_profile = engine_path.relative_to(state.layout.data_dir).as_posix()
    sources = _uniq_sources(state.layout, language, profile_id)
    raw_items, raw_writes = _uniq_raw_plan(
        state,
        profile_id=profile_id,
        supplier_id=supplier_id,
        language=language,
        sources=sources,
    )
    profile_payload = _uniq_profile_payload(
        data,
        profile_id=profile_id,
        supplier_id=supplier_id,
        engine_profile=engine_profile,
        content_id=_uniq_content_id(data, profile_id),
        theme=theme,
        language=language,
        publish_profile=publish_profile,
        text_asset=text_asset,
        wants_text=wants_text,
    )
    _validate_uniq_profile(profile_id, directory, profile_payload)

    writes = list(raw_writes)
    if text_asset is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=directory / "recipe" / "text_prompt.txt",
                payload=text_asset.prompt.encode("utf-8"),
                detail="текстовый промпт",
            )
        )
        if text_asset.copy_to is not None:
            writes.append(
                _FileWrite(
                    kind="asset",
                    path=text_asset.copy_to,
                    payload=text_asset.payload,
                    detail=f"шрифт {text_asset.copy_to.name}",
                )
            )
    writes.append(
        _FileWrite(
            kind="engine",
            path=engine_path,
            payload=_read_regular_bytes(
                directory / PROFILE_FILENAME,
                state.layout.data_dir,
                profile_id,
            ),
            detail=f"legacy engine profile {engine_profile}",
        )
    )
    writes.append(
        _FileWrite(
            kind="profile",
            path=directory / PROFILE_FILENAME,
            payload=_dump_yaml(profile_payload),
            detail="recipe-only профиль",
        )
    )
    changes = _check_conflicts(writes, directory, state.layout.data_dir)
    return _ProfilePlan(
        profile_id=profile_id,
        method=ProductionMethod.UNIQUEIZATION.value,
        supplier_id=supplier_id,
        writes=tuple(writes),
        actions=_actions(writes, changes),
        raw_items=tuple(raw_items),
    )


def _uniq_sources(
    layout: _Layout,
    language: str,
    profile_id: str,
) -> tuple[_SourceFile, ...]:
    """Collect every regular video file of ``sources/<language>/<slug>``."""
    directory = layout.sources_dir / language / profile_id.replace("/", "_")
    for candidate in (layout.sources_dir / language, directory):
        if candidate.is_symlink():
            raise _ProfileError(f"каталог источников {candidate} не может быть symlink")
    if not directory.is_dir():
        raise _ProfileError(f"профиль {profile_id}: каталог источников не найден: {directory}")
    resolved_directory = directory.resolve()
    if not resolved_directory.is_relative_to(layout.data_dir):
        raise _ProfileError(f"каталог источников {directory} выходит за data_dir")
    files: list[_SourceFile] = []
    stack: list[Path] = [resolved_directory]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda item: item.name)
        except OSError as ex:
            raise _ProfileError(f"не удалось прочитать {current}: {ex}") from ex
        for entry in entries:
            if entry.is_symlink():
                raise _ProfileError(f"источник {entry} не может быть symlink")
            if entry.is_dir():
                stack.append(entry)
                continue
            if not entry.is_file():
                raise _ProfileError(f"источник {entry} не является обычным файлом")
            if entry.suffix.lower() not in _VIDEO_SUFFIXES:
                continue
            resolved = entry.resolve()
            if not resolved.is_relative_to(layout.data_dir):
                raise _ProfileError(f"источник {entry} выходит за data_dir")
            relative = entry.relative_to(resolved_directory).as_posix()
            files.append(
                _SourceFile(
                    key=relative,
                    path=resolved,
                    digest=_sha256_file(resolved, profile_id),
                )
            )
    if not files:
        raise _ProfileError(
            f"профиль {profile_id}: в каталоге источников нет видеофайлов: {directory}"
        )
    return tuple(sorted(files, key=lambda item: item.key))


def _uniq_raw_plan(
    state: _RunState,
    *,
    profile_id: str,
    supplier_id: str,
    language: str,
    sources: Sequence[_SourceFile],
) -> tuple[list[_RawItemWrite], list[_FileWrite]]:
    """Build the raw file writes and rows of every imported source."""
    rows: list[_RawItemWrite] = []
    writes: list[_FileWrite] = []
    slug = profile_id.replace("/", "_")
    for source in sources:
        raw_id = hashlib.sha256(f"{supplier_id}:{_RAW_VARIANT}:{source.key}".encode()).hexdigest()
        relative = f"{_RAW_DIR}/{supplier_id}/{_RAW_VARIANT}/{raw_id}{source.path.suffix}"
        target = state.layout.data_dir / relative
        meta = {
            "language": language,
            "slug": slug,
            "path": source.key,
            "name": source.path.name,
            "sha256": source.digest,
        }
        if state.connection is not None:
            existing = raw_pool_db.get_raw_item(state.connection, raw_id)
            if existing is not None:
                _check_raw_item(existing, supplier_id, relative, meta, profile_id, target, source)
        rows.append(
            _RawItemWrite(
                raw_id=raw_id,
                supplier_id=supplier_id,
                variant_id=_RAW_VARIANT,
                content_type="video",
                path=relative,
                meta=meta,
            )
        )
        writes.append(
            _FileWrite(
                kind="raw",
                path=target,
                payload=b"",
                detail=f"источник {source.key}",
                source=source.path,
            )
        )
    return rows, writes


def _check_raw_item(
    existing: Any,
    supplier_id: str,
    relative: str,
    meta: Mapping[str, Any],
    profile_id: str,
    target: Path,
    source: _SourceFile,
) -> None:
    """Reject a stored raw item that disagrees with the imported source."""
    fields_match = (
        existing.supplier_id == supplier_id
        and existing.variant_id == _RAW_VARIANT
        and existing.content_type == "video"
        and existing.path == relative
    )
    if not fields_match or dict(existing.meta) != dict(meta):
        raise _ProfileError(
            f"профиль {profile_id}: raw_id {existing.raw_id} уже занят другими данными"
        )
    if target.is_symlink() or not target.is_file():
        raise _ProfileError(
            f"профиль {profile_id}: raw-файл {target} отсутствует или является symlink"
        )
    if _sha256_file(target, profile_id) != source.digest:
        raise _ProfileError(
            f"профиль {profile_id}: raw-файл {target} уже существует с другим содержимым"
        )


def _uniq_content_id(data: Mapping[str, Any], profile_id: str) -> Mapping[str, Any]:
    """Map the legacy ``content_id`` block onto the thin uniq_qc config."""
    unsupported = [key for key in _UNIQ_UNSUPPORTED_QC_KEYS if key in data]
    if unsupported:
        raise _ProfileError(
            f"профиль {profile_id}: неподдерживаемые legacy-настройки QC: {', '.join(unsupported)}"
        )
    checks = data.get("checks")
    if _has_value(checks):
        raise _ProfileError(f"профиль {profile_id}: неподдерживаемые legacy-настройки QC: checks")
    jade = data.get("jade")
    if _has_value(jade):
        raise _ProfileError(f"профиль {profile_id}: неподдерживаемые legacy-настройки QC: jade")
    raw = data.get("content_id")
    if not isinstance(raw, Mapping):
        raise _ProfileError(f"профиль {profile_id}: content_id обязателен и должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _UNIQ_CONTENT_ID_KEYS)
    if unknown:
        raise _ProfileError(
            f"профиль {profile_id}: неподдерживаемые legacy-настройки QC: {', '.join(unknown)}"
        )
    max_similarity = raw.get("max_similarity")
    if isinstance(max_similarity, bool) or not isinstance(max_similarity, (int, float)):
        raise _ProfileError(
            f"профиль {profile_id}: content_id.max_similarity обязателен и должен быть числом"
        )
    if not math.isfinite(max_similarity) or not 0 <= max_similarity <= 1:
        raise _ProfileError(
            f"профиль {profile_id}: content_id.max_similarity должен быть в диапазоне 0..1"
        )
    content_id: dict[str, Any] = {"max_similarity": float(max_similarity)}
    if "allow_unchecked_content_id" in raw:
        allow_unchecked = raw["allow_unchecked_content_id"]
        if not isinstance(allow_unchecked, bool):
            raise _ProfileError(
                f"профиль {profile_id}: content_id.allow_unchecked_content_id должен быть bool"
            )
        content_id["allow_unchecked_content_id"] = allow_unchecked
    return {"content_id": content_id}


def _reject_uniq_media_mutation(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
) -> None:
    """Reject legacy post-processing that would break the uniq_qc sha256."""
    found = [key for key in _UNIQ_MEDIA_KEYS if key in data and _has_value(data[key])]
    # Legacy card/overlay fields live at the top level even without a `style`
    # mapping; an explicit value of any kind means an overlay was rendered.
    found.extend(sorted(key for key in _LEGACY_STYLE_KEYS if data.get(key) is not None))
    assets = sorted(
        entry.name
        for entry in directory.iterdir()
        if entry.is_file() and (entry.name == "looks.yaml" or entry.name.startswith("workflow"))
    )
    if found or assets:
        details = ", ".join([*found, *assets])
        raise _ProfileError(
            f"профиль {profile_id}: unsupported legacy overlay/assembly: {details}; "
            "uniqueization не перекодирует медиа"
        )


def _has_value(value: Any) -> bool:
    """Return whether a legacy setting asks for any behaviour."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and value == 0:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (Mapping, Sequence, set, frozenset)):
        return bool(value)
    return True


def _uniq_text_asset(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
    profiles_root: Path,
    wants_text: bool,
) -> _TextAsset | None:
    """Read the legacy text prompt, model and font of a uniqueization profile."""
    if not wants_text:
        return None
    prompt = _read_text_prompt(directory, profile_id)
    raw_model = data.get("text_model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise _ProfileError(f"у профиля {profile_id} нет text_model для шага llm")
    model = raw_model.strip()
    copy_to: Path | None = None
    payload = b""
    font = ""
    raw_font = data.get("font")
    if raw_font is not None:
        if not isinstance(raw_font, str) or not raw_font.strip():
            raise _ProfileError(f"у профиля {profile_id} неверный font")
        font_path = _resolve_font(directory, raw_font, profiles_root, profile_id)
        _reject_separate_footer_font(data, directory, profiles_root, profile_id, font_path)
        font = str(font_path)
        if not font_path.is_relative_to(directory):
            copy_to = directory / "fonts" / font_path.name
            payload = _read_regular_bytes(font_path, profiles_root.parent, profile_id)
    return _TextAsset(
        prompt=prompt,
        model=model,
        font=font,
        config={
            "role": "generate",
            "model": model,
            "system": prompt,
            "prompt": _VIDEO_TEXT_JSON_PROMPT,
            "schema": {name: dict(spec) for name, spec in _VIDEO_TEXT_SCHEMA.items()},
        },
        copy_to=copy_to,
        payload=payload,
    )


def _uniq_profile_payload(
    data: Mapping[str, Any],
    *,
    profile_id: str,
    supplier_id: str,
    engine_profile: str,
    content_id: Mapping[str, Any],
    theme: str,
    language: str,
    publish_profile: str,
    text_asset: _TextAsset | None,
    wants_text: bool,
) -> dict[str, Any]:
    """Build the recipe-only profile YAML content of a uniqueization profile."""
    payload = _kept_profile(data, theme=theme, language=language, publish_profile=publish_profile)
    payload["pipeline"] = (
        ["generation", "text", "assembly"] if wants_text else ["generation", "assembly"]
    )
    payload["recipe"] = {
        "variants": {
            _RAW_VARIANT: {
                "type": "video",
                "steps": _uniq_steps(
                    supplier_id=supplier_id,
                    engine_profile=engine_profile,
                    content_id=content_id,
                    theme=theme,
                    language=language,
                    publish_profile=publish_profile,
                    text_asset=text_asset,
                ),
            }
        }
    }
    return payload


def _uniq_steps(
    *,
    supplier_id: str,
    engine_profile: str,
    content_id: Mapping[str, Any],
    theme: str,
    language: str,
    publish_profile: str,
    text_asset: _TextAsset | None,
) -> list[dict[str, Any]]:
    """Build the claim -> uniq -> uniq_qc -> [llm] -> sidecar -> publish chain."""
    steps: list[dict[str, Any]] = [
        {
            "id": "claim",
            "cube": "claim",
            "config": {"supplier": supplier_id, "variant": _RAW_VARIANT},
        },
        {
            "id": "uniq",
            "cube": "uniq",
            "inputs": {
                "media": {"$step": "claim", "output": "media"},
                "raw_id": {"$step": "claim", "output": "raw_id"},
                "copy_index": {"$step": "claim", "output": "claim_index"},
            },
            "config": {"engine_profile": engine_profile, "max_attempts": 3},
        },
        {
            "id": "uniq_qc",
            "cube": "uniq_qc",
            "inputs": {
                "media": {"$step": "uniq", "output": "media"},
                "source": {"$step": "uniq", "output": "source"},
                "result": {"$step": "uniq", "output": "result"},
                "metadata": {"$step": "uniq", "output": "metadata"},
            },
            "config": dict(content_id),
        },
    ]
    sidecar_inputs: dict[str, Any] = {"media": {"$step": "uniq_qc", "output": "media"}}
    if text_asset is not None:
        steps.append({"id": "text", "cube": "llm", "config": dict(text_asset.config)})
        sidecar_inputs["payload"] = {"$step": "text", "output": "data"}
    steps.append(
        {
            "id": "sidecar",
            "cube": "sidecar",
            "inputs": sidecar_inputs,
            "config": {"fields": {"type": "video", "language": language}},
        }
    )
    steps.append(
        {
            "id": "publish",
            "cube": "publish",
            "inputs": {
                "media": {"$step": "uniq_qc", "output": "media"},
                "sidecar": {"$step": "sidecar", "output": "sidecar"},
                "uniq": {"$step": "uniq_qc", "output": "metadata"},
            },
            "config": {
                "type": "video",
                "niche": theme,
                "language": language,
                "profile_id": publish_profile,
                "origin": "uniqueization",
                "uniq_input": "uniq",
            },
        }
    )
    return steps


def _validate_uniq_profile(
    profile_id: str,
    directory: Path,
    payload: Mapping[str, Any],
) -> None:
    """Validate the identity and the uniqueization recipe of the new profile."""
    read_profile_identity(payload, profile_id)
    read_profile_delivery(payload, profile_id)
    read_profile_title(payload, profile_id)
    read_profile_summary(payload, profile_id)
    read_profile_theme(payload, profile_id)
    read_profile_language(payload, profile_id)
    try:
        variants = read_variants(payload, directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: неверный рецепт: {ex}") from ex
    if not variants:
        raise _ProfileError(f"профиль {profile_id}: recipe.variants пуст")
    plan_variants(variants)
    for variant in variants:
        cubes = [step.cube for step in variant.steps]
        if variant.type != "video":
            raise _ProfileError(
                f"профиль {profile_id}: вариант {variant.id!r} должен иметь type: video"
            )
        if cubes[0] != "claim" or cubes[-1] != "publish":
            raise _ProfileError(
                f"профиль {profile_id}: вариант {variant.id!r} должен начинаться с claim "
                "и заканчиваться publish"
            )
        if any(cube not in _UNIQ_PROFILE_CUBES for cube in cubes):
            raise _ProfileError(
                f"профиль {profile_id}: uniqueization не перекодирует медиа: "
                "в рецепте допустимы только claim, uniq, uniq_qc, llm, sidecar, publish"
            )
        if not {"uniq", "uniq_qc", "sidecar"} <= set(cubes):
            raise _ProfileError(
                f"профиль {profile_id}: в варианте {variant.id!r} нет uniq, uniq_qc или sidecar"
            )
        _validate_uniq_steps(profile_id, variant)


def _validate_uniq_steps(profile_id: str, variant: Any) -> None:
    """Check the exact config contract of uniq, uniq_qc and publish."""
    for step in variant.steps:
        if step.cube == "uniq":
            unknown = sorted(
                key for key in step.config if key not in {"engine_profile", "max_attempts"}
            )
            if unknown or step.config.get("max_attempts") != 3:
                raise _ProfileError(
                    f"профиль {profile_id}: uniq должен задавать engine_profile и max_attempts: 3"
                )
        elif step.cube == "uniq_qc":
            unknown = sorted(key for key in step.config if key not in _UNIQ_QC_KEYS)
            content_id = step.config.get("content_id")
            if unknown or not isinstance(content_id, Mapping):
                raise _ProfileError(
                    f"профиль {profile_id}: uniq_qc принимает только content_id, "
                    "content_id_bin и timeout_s"
                )
            inner = sorted(key for key in content_id if key not in _UNIQ_CONTENT_ID_KEYS)
            if inner:
                raise _ProfileError(
                    f"профиль {profile_id}: неподдерживаемые ключи content_id: {', '.join(inner)}"
                )
            max_similarity = content_id.get("max_similarity")
            if (
                isinstance(max_similarity, bool)
                or not isinstance(max_similarity, (int, float))
                or not 0 <= max_similarity <= 1
            ):
                raise _ProfileError(
                    f"профиль {profile_id}: content_id.max_similarity должен быть в 0..1"
                )
        elif step.cube == "publish":
            if step.config.get("origin") != "uniqueization":
                raise _ProfileError(
                    f"профиль {profile_id}: publish uniqueization должен иметь origin уникализации"
                )
            if step.config.get("type") != "video":
                raise _ProfileError(f"профиль {profile_id}: publish должен иметь type: video")


def _sha256_file(path: Path, profile_id: str) -> str:
    """Return the sha256 hex digest of one regular file."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as ex:
        raise _ProfileError(f"не удалось прочитать {path} профиля {profile_id}: {ex}") from ex
    return digest.hexdigest()


def _video_params(
    data: Mapping[str, Any],
    profile_id: str,
) -> tuple[int, int, int, int]:
    """Read the even size, frame count and frame rate of the video source."""
    width = _generator_int(data, "width", profile_id)
    height = _generator_int(data, "height", profile_id)
    for value, label in ((width, "width"), (height, "height")):
        if not 2 <= value <= 8192 or value % 2:
            raise _ProfileError(
                f"генератор {profile_id}: {label} должен быть чётным целым в диапазоне 2..8192"
            )
    frames = _generator_int(data, "frames", profile_id)
    if frames < 2:
        raise _ProfileError(f"генератор {profile_id}: frames должен быть целым >= 2")
    _reject_frames_jitter(data, profile_id)
    fps = _generator_int(data, "fps", profile_id)
    return width, height, frames, fps


def _reject_frames_jitter(data: Mapping[str, Any], profile_id: str) -> None:
    """Reject legacy frame-count variation the fixed recipe cannot express."""
    value = data.get("frames_jitter")
    if value is None:
        block = data.get("generator")
        if isinstance(block, Mapping):
            value = block.get("frames_jitter")
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise _ProfileError(
            f"генератор {profile_id}: frames_jitter должен быть целым 0: "
            "вариация числа кадров не выражается рецептом procedural_video"
        )
    if value != 0:
        raise _ProfileError(
            f"генератор {profile_id}: frames_jitter={value} не выражается рецептом "
            "procedural_video: число кадров в рецепте фиксировано"
        )


def _video_production(data: Mapping[str, Any], profile_id: str) -> None:
    """Validate the single ``script``/``video`` production step of a video profile."""
    raw = data.get("production")
    if raw is None:
        raise _ProfileError(f"у профиля {profile_id} нет production")
    if isinstance(raw, Mapping):
        steps: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        steps = list(raw)
    else:
        raise _ProfileError(f"production профиля {profile_id} должен быть словарём или списком")
    if len(steps) != 1:
        raise _ProfileError(
            f"programmatic/video {profile_id}: production должен содержать ровно один шаг"
        )
    step = steps[0]
    if not isinstance(step, Mapping):
        raise _ProfileError(f"шаг production профиля {profile_id} должен быть словарём")
    extra = sorted(str(key) for key in step if key not in {"producer", "type", "qa"})
    if extra:
        raise _ProfileError(f"production профиля {profile_id}: лишние ключи {', '.join(extra)}")
    if step.get("producer") != "script":
        raise _ProfileError(
            f"programmatic/video {profile_id}: producer должен быть script, "
            f"получено {step.get('producer')!r}"
        )
    kind = step.get("type", "video")
    if kind != "video":
        raise _ProfileError(
            f"programmatic/video {profile_id}: producer script несовместим с type {kind!r}"
        )
    qa = step.get("qa", list(_VIDEO_QA))
    if not isinstance(qa, (list, tuple)) or tuple(qa) != _VIDEO_QA:
        raise _ProfileError(
            f"QA профиля {profile_id} не выражается рецептом: ожидалось {list(_VIDEO_QA)}, "
            f"получено {qa!r}"
        )


def _video_title(data: Mapping[str, Any], profile_id: str) -> _TitleSource:
    """Read the legacy title source that keeps a non-empty sidecar title."""
    delivery = read_profile_delivery(data, profile_id)
    title = delivery.title
    if title.mode is TitleMode.GENERATED:
        if title.model is None or title.rules is None:  # pragma: no cover - reader validates
            raise _ProfileError(f"у профиля {profile_id} неполный delivery.title generated")
        return _TitleSource(
            config={
                "role": "generate",
                "model": title.model,
                "system": title.rules,
                "prompt": _TITLE_JSON_PROMPT,
                "schema": {name: dict(spec) for name, spec in _TITLE_SCHEMA.items()},
            }
        )
    if title.mode is TitleMode.FIXED:
        if title.value is None:  # pragma: no cover - reader validates
            raise _ProfileError(f"у профиля {profile_id} пустой delivery.title fixed")
        return _TitleSource(fixed=title.value)
    raise _ProfileError(
        f"у профиля {profile_id} нет источника непустого title для видео: "
        "нужен delivery.title режима fixed или generated"
    )


def _video_audio(directory: Path, data: Mapping[str, Any], profile_id: str) -> tuple[str, ...]:
    """Return the legacy music tracks or an empty tuple for a silent final.

    A programmatic source video is silent and legacy music is off by default,
    so the audio-off final is ``silent``; the overlay ``keep`` mode has no
    legacy programmatic equivalent. Several tracks rotate through the overlay
    audio rotation, so the whole sorted list is kept.
    """
    return _legacy_audio_tracks(directory, data, profile_id, default=False)


def _generation_audio(directory: Path, data: Mapping[str, Any], profile_id: str) -> tuple[str, ...]:
    """Return the legacy music tracks or an empty tuple for a stripped final.

    A generation profile mixes music by default, unlike a programmatic one.
    """
    return _legacy_audio_tracks(directory, data, profile_id, default=True)


def _legacy_audio_tracks(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
    *,
    default: bool,
) -> tuple[str, ...]:
    """Read the legacy audio tracks with the method's default switch."""
    raw = data.get("audio", default)
    if raw is None or raw is False:
        return ()
    if raw is not True:
        raise _ProfileError(
            f"audio профиля {profile_id} должен быть bool: "
            f"legacy-семантика {raw!r} не выражается конфигом overlay"
        )
    name = data.get("audio_dir")
    if name is None:
        folder_name = "audio"
    elif isinstance(name, str) and name.strip():
        folder_name = name.strip()
    else:
        raise _ProfileError(f"audio_dir профиля {profile_id} должен быть непустой строкой")
    relative = Path(folder_name)
    if (
        relative.is_absolute()
        or "\\" in folder_name
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise _ProfileError(
            f"audio_dir профиля {profile_id} должен быть путём внутри профиля: {folder_name!r}"
        )
    folder = directory
    for part in relative.parts:
        folder = folder / part
        if folder.is_symlink():
            raise _ProfileError(
                f"audio_dir профиля {profile_id} не может проходить через symlink: {folder}"
            )
    if not folder.is_dir():
        raise _ProfileError(f"audio_dir профиля {profile_id} не найден: {folder}")
    if not folder.resolve().is_relative_to(directory.resolve()):
        raise _ProfileError(f"audio_dir профиля {profile_id} выходит за профиль: {folder}")
    tracks = sorted(
        entry
        for entry in folder.iterdir()
        if entry.is_file() and entry.suffix.lower() in _AUDIO_SUFFIXES
    )
    if not tracks:
        raise _ProfileError(f"audio профиля {profile_id} включён, но в {folder} нет файлов mp3/wav")
    paths: list[str] = []
    for track in tracks:
        if track.is_symlink():
            raise _ProfileError(f"аудиотрек профиля {profile_id} не может быть symlink: {track}")
        paths.append((relative / track.name).as_posix())
    return tuple(paths)


def _video_looks(directory: Path, profile_id: str) -> tuple[_VideoLook, ...]:
    """Read the background looks or fall back to one ``night_glass`` variant."""
    raw_looks = _look_items(directory, profile_id)
    if raw_looks is None:
        return (_VideoLook(variant="main", style={"name": "night_glass"}),)
    looks: list[_VideoLook] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_looks, start=1):
        if not isinstance(raw, Mapping):
            raise _ProfileError(f"looks.yaml профиля {profile_id}: look {index} не словарь")
        raw_id = str(raw.get("id") or "").strip()
        variant = _slug(raw_id)
        if not raw_id or not variant:
            raise _ProfileError(
                f"looks.yaml профиля {profile_id}: у look {index} нет безопасного id"
            )
        if variant in seen:
            raise _ProfileError(f"looks.yaml профиля {profile_id}: повтор id {variant!r}")
        seen.add(variant)
        looks.append(_VideoLook(variant=variant, style=_video_look_style(raw, raw_id, profile_id)))
    return tuple(looks)


def _video_look_style(raw: Mapping[str, Any], look_id: str, profile_id: str) -> Mapping[str, Any]:
    """Translate one look card into a ``background`` style or reject it."""
    raw_style = raw.get("style")
    if raw_style is None:
        raw_style = look_id
    if not isinstance(raw_style, str) or not raw_style.strip():
        raise _ProfileError(
            f"looks.yaml профиля {profile_id}: style look {look_id!r} должен быть непустой строкой"
        )
    name = raw_style.strip().lower()
    if name not in _BACKGROUND_STYLES:
        allowed = ", ".join(sorted(_BACKGROUND_STYLES))
        raise _ProfileError(
            f"лук {look_id!r} профиля {profile_id} не выражается конфигом background: "
            f"стиль {name!r} не входит в {allowed}"
        )
    style: dict[str, Any] = {"name": name}
    for key in _BACKGROUND_PALETTE:
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or _HEX_COLOR_RE.fullmatch(value) is None:
            raise _ProfileError(
                f"looks.yaml профиля {profile_id}: {key} look {look_id!r} "
                "должен быть цветом #RRGGBB"
            )
        style[key] = value
    grain = _video_grain(raw.get("grain"), look_id, profile_id)
    if grain is not None:
        style["grain"] = grain
    return style


def _video_grain(value: Any, look_id: str, profile_id: str) -> float | None:
    """Validate one legacy grain value and clamp it like the background cube."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _ProfileError(
            f"looks.yaml профиля {profile_id}: grain look {look_id!r} должен быть числом"
        )
    try:
        number = float(value)
    except OverflowError as ex:
        raise _ProfileError(
            f"looks.yaml профиля {profile_id}: grain look {look_id!r} должен быть конечным числом"
        ) from ex
    except ValueError as ex:
        raise _ProfileError(
            f"looks.yaml профиля {profile_id}: grain look {look_id!r} должен быть числом"
        ) from ex
    if not math.isfinite(number):
        raise _ProfileError(
            f"looks.yaml профиля {profile_id}: grain look {look_id!r} должен быть конечным числом"
        )
    return max(0.0, min(1.0, number))


def _video_supplier_payload(
    goal: GeneratorConfig,
    profile_id: str,
    supplier_id: str,
    variants: Mapping[str, Mapping[str, Any]],
    *,
    width: int,
    height: int,
    frames: int,
    fps: int,
) -> dict[str, Any]:
    """Build the strict supplier YAML content of the video method."""
    recipe_variants: dict[str, Any] = {}
    for variant_id, style in variants.items():
        recipe_variants[variant_id] = {
            "type": "video",
            "steps": [
                {
                    "id": "background",
                    "cube": "background",
                    "config": {
                        "style": dict(style),
                        "width": width,
                        "height": height,
                    },
                },
                {
                    "id": "video",
                    "cube": "procedural_video",
                    "inputs": {"media": {"$step": "background", "output": "media"}},
                    "config": {
                        "frames": frames,
                        "fps": fps,
                        "width": width,
                        "height": height,
                    },
                },
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {"media": {"$step": "video", "output": "media"}},
                    "config": {"supplier_id": supplier_id, "type": "video"},
                },
            ],
        }
    return {
        "target": goal.target,
        "refill_at": goal.refill_at,
        "description": f"Мигрировано из legacy-профиля {profile_id} (programmatic/video).",
        "recipe": {"variants": recipe_variants},
    }


def _video_profile_payload(
    data: Mapping[str, Any],
    *,
    profile_id: str,
    supplier_id: str,
    variants: Sequence[str],
    style: Mapping[str, Any],
    width: int,
    height: int,
    crop: str,
    fps: int,
    theme: str,
    language: str,
    publish_profile: str,
    audio: tuple[str, ...],
    text_asset: _TextAsset | None,
    title: _TitleSource,
) -> dict[str, Any]:
    """Build the recipe-only profile YAML content of a video profile."""
    payload = _kept_profile(data, theme=theme, language=language, publish_profile=publish_profile)
    format_spec = {"width": width, "height": height, "crop": crop, "fps": fps}
    recipe_variants: dict[str, Any] = {}
    for variant in variants:
        recipe_variants[variant] = {
            "type": "video",
            "steps": _video_steps(
                profile_id=profile_id,
                supplier_id=supplier_id,
                variant=variant,
                style=style,
                format_spec=format_spec,
                theme=theme,
                language=language,
                publish_profile=publish_profile,
                audio=audio,
                text_asset=text_asset,
                title=title,
            ),
        }
    payload["recipe"] = {"variants": recipe_variants}
    return payload


def _video_steps(
    *,
    profile_id: str,
    supplier_id: str,
    variant: str,
    style: Mapping[str, Any],
    format_spec: Mapping[str, Any] | None,
    theme: str,
    language: str,
    publish_profile: str,
    audio: tuple[str, ...],
    text_asset: _TextAsset | None,
    title: _TitleSource,
) -> list[dict[str, Any]]:
    """Build the claim-first recipe steps of one video variant."""
    steps: list[dict[str, Any]] = [
        {
            "id": "claim",
            "cube": "claim",
            "config": {"supplier": supplier_id, "variant": variant},
        }
    ]
    overlay_inputs: dict[str, Any] = {"media": {"$step": "claim", "output": "media"}}
    if text_asset is not None:
        steps.append(
            {
                "id": "text",
                "cube": "llm",
                "config": dict(text_asset.config),
            }
        )
        values = {"$step": "text", "output": "data"}
        for block in ("block1", "block2"):
            step_id = f"text_{block}"
            steps.append(
                {
                    "id": step_id,
                    "cube": "prompts",
                    "inputs": {"template": "{" + block + "}", "values": values},
                }
            )
            overlay_inputs[block] = {"$step": step_id, "output": "prompt"}
    overlay_config: dict[str, Any] = {
        "output": f"{_media_stem(profile_id, variant)}.mp4",
        "audio": {"mode": "silent"},
    }
    if text_asset is not None:
        overlay_style = dict(style)
        overlay_style["font"] = text_asset.font
        overlay_config["style"] = overlay_style
    if format_spec is not None:
        overlay_config["format"] = dict(format_spec)
    if len(audio) == 1:
        overlay_config["audio"] = {"mode": "music"}
        overlay_config["audio_input"] = "music"
        overlay_inputs["music"] = audio[0]
    elif audio:
        overlay_config["audio"] = {"mode": "music"}
        overlay_config["audio_tracks"] = list(audio)
    steps.append(
        {
            "id": "overlay",
            "cube": "overlay",
            "inputs": overlay_inputs,
            "config": overlay_config,
        }
    )
    sidecar_inputs: dict[str, Any] = {"media": {"$step": "overlay", "output": "media"}}
    sidecar_fields: dict[str, Any] = {"type": "video", "language": language}
    if title.fixed is not None:
        sidecar_fields["title"] = title.fixed
    if title.config is not None:
        steps.append(
            {
                "id": "title",
                "cube": "llm",
                "config": dict(title.config),
            }
        )
        sidecar_inputs["payload"] = {"$step": "title", "output": "data"}
    steps.append(
        {
            "id": "sidecar",
            "cube": "sidecar",
            "inputs": sidecar_inputs,
            "config": {"fields": sidecar_fields},
        }
    )
    steps.append(
        {
            "id": "publish",
            "cube": "publish",
            "inputs": {
                "media": {"$step": "overlay", "output": "media"},
                "sidecar": {"$step": "sidecar", "output": "sidecar"},
            },
            "config": {
                "type": "video",
                "niche": theme,
                "language": language,
                "profile_id": publish_profile,
                "origin": "generation",
            },
        }
    )
    return steps


@dataclass(frozen=True, slots=True)
class _GenerationLook:
    """One legacy appearance card before its scene prompt is materialized."""

    variant: str
    values: Mapping[str, Any]
    override: str | None


@dataclass(frozen=True, slots=True)
class _GenerationVariant:
    """One generation supplier variant with its materialized patch rules."""

    variant: str
    prompt: str
    stem: str
    rules: tuple[Mapping[str, Any], ...]


def _plan_generation(
    state: _RunState,
    *,
    profile_id: str,
    directory: Path,
    data: Mapping[str, Any],
    wants_text: bool,
    supplier_id: str,
    goal: GeneratorConfig,
) -> _ProfilePlan:
    """Build the LTX-style supplier and the claim-first generation recipe."""
    width, height, frames, fps = _video_params(data, profile_id)
    _generation_production(data, profile_id)
    _require_generation_fields(data, profile_id)
    server = _generation_server(data, profile_id)
    _reject_legacy_quality(directory, data, profile_id)
    style = _legacy_style(data, profile_id)
    theme = read_profile_theme(data, profile_id)
    language = _explicit_language(data, profile_id)
    publish_profile = _publish_profile_id(data, profile_id)
    title = _video_title(data, profile_id)
    text_asset = _text_asset(
        directory,
        data,
        profile_id,
        state.layout.profiles_dir,
        wants_text,
        content_type="video",
        scene_template=True,
    )
    audio = _generation_audio(directory, data, profile_id)
    roles, graph = _generation_workflow(state, directory, profile_id)
    variants = _generation_variants(
        directory,
        data,
        profile_id,
        roles,
        width=width,
        height=height,
        frames=frames,
        fps=fps,
    )
    supplier_payload = _generation_supplier_payload(
        goal,
        profile_id,
        supplier_id,
        server,
        variants,
        roles,
    )
    document = {"roles": dict(roles), "graph": graph}
    _validate_supplier(
        supplier_id,
        supplier_payload,
        state.layout,
        content_type="video",
        cubes=("server", "patch", "comfy", "download", "stash"),
        documents={_WORKFLOW_FILENAME: document},
    )
    _validate_generation_recipe(
        supplier_id,
        profile_id=profile_id,
        variants=variants,
        roles=roles,
        document=document,
        data_dir=state.layout.data_dir,
    )
    profile_payload = _generation_profile_payload(
        data,
        profile_id=profile_id,
        supplier_id=supplier_id,
        variants=variants,
        style=style,
        theme=theme,
        language=language,
        publish_profile=publish_profile,
        audio=audio,
        text_asset=text_asset,
        title=title,
    )
    _validate_profile(profile_id, directory, profile_payload)

    supplier_dir = state.layout.data_dir / SUPPLIERS_DIR / supplier_id
    writes = [
        _FileWrite(
            kind="supplier",
            path=supplier_dir / SUPPLIER_FILENAME,
            payload=_dump_yaml(supplier_payload),
            detail=f"поставщик {supplier_id}",
        ),
        _FileWrite(
            kind="asset",
            path=supplier_dir / _WORKFLOW_FILENAME,
            payload=_dump_json(document),
            detail=f"workflow поставщика {supplier_id}",
        ),
    ]
    if text_asset is not None:
        writes.append(
            _FileWrite(
                kind="asset",
                path=directory / "recipe" / "text_prompt.txt",
                payload=text_asset.prompt.encode("utf-8"),
                detail="текстовый промпт",
            )
        )
        if text_asset.copy_to is not None:
            writes.append(
                _FileWrite(
                    kind="asset",
                    path=text_asset.copy_to,
                    payload=text_asset.payload,
                    detail=f"шрифт {text_asset.copy_to.name}",
                )
            )
    writes.append(
        _FileWrite(
            kind="profile",
            path=directory / PROFILE_FILENAME,
            payload=_dump_yaml(profile_payload),
            detail="recipe-only профиль",
        )
    )
    changes = _check_conflicts(writes, directory, state.layout.data_dir)
    return _ProfilePlan(
        profile_id=profile_id,
        method=ProductionMethod.GENERATION.value,
        supplier_id=supplier_id,
        writes=tuple(writes),
        actions=_actions(writes, changes),
    )


def _generation_production(data: Mapping[str, Any], profile_id: str) -> None:
    """Validate the single ``vast``/``video`` production step."""
    raw = data.get("production")
    if raw is None:
        raise _ProfileError(f"у профиля {profile_id} нет production")
    if isinstance(raw, Mapping):
        steps: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        steps = list(raw)
    else:
        raise _ProfileError(f"production профиля {profile_id} должен быть словарём или списком")
    if len(steps) != 1:
        raise _ProfileError(
            f"generation/video {profile_id}: production должен содержать ровно один шаг"
        )
    step = steps[0]
    if not isinstance(step, Mapping):
        raise _ProfileError(f"шаг production профиля {profile_id} должен быть словарём")
    extra = sorted(str(key) for key in step if key not in {"producer", "type", "qa"})
    if extra:
        raise _ProfileError(f"production профиля {profile_id}: лишние ключи {', '.join(extra)}")
    if step.get("producer") != "vast":
        raise _ProfileError(
            f"generation/video {profile_id}: producer должен быть vast, "
            f"получено {step.get('producer')!r}"
        )
    kind = step.get("type", "video")
    if kind != "video":
        raise _ProfileError(
            f"generation/video {profile_id}: producer vast несовместим с type {kind!r}"
        )
    qa = step.get("qa", list(_VIDEO_QA))
    if not isinstance(qa, (list, tuple)) or tuple(qa) != _VIDEO_QA:
        raise _ProfileError(
            f"QA профиля {profile_id} не выражается рецептом: ожидалось {list(_VIDEO_QA)}, "
            f"получено {qa!r}"
        )


def _generation_value(data: Mapping[str, Any], key: str) -> Any:
    """Read a legacy generator field from the root or the ``generator`` block."""
    if key in data:
        return data[key]
    block = data.get("generator")
    if isinstance(block, Mapping):
        return block.get(key)
    return None


def _require_generation_fields(data: Mapping[str, Any], profile_id: str) -> None:
    """Require every mandatory legacy generation field."""
    block = data.get("generator")
    if block is not None and not isinstance(block, Mapping):
        raise _ProfileError(f"generator профиля {profile_id} должен быть словарём")
    missing = [key for key in _GENERATION_REQUIRED if _generation_value(data, key) is None]
    if missing:
        raise _ProfileError(
            f"у профиля {profile_id} нет обязательных generation-полей: {', '.join(missing)}"
        )
    _generator_int(data, "count", profile_id)


def _generation_text(data: Mapping[str, Any], key: str, profile_id: str) -> str:
    """Read a mandatory non-empty string generator field."""
    value = _generation_value(data, key)
    if not isinstance(value, str) or not value.strip():
        raise _ProfileError(f"генератор {profile_id}: {key} должен быть непустой строкой")
    return value.strip()


def _generation_server(data: Mapping[str, Any], profile_id: str) -> Mapping[str, Any]:
    """Build the ``server`` cube config from the legacy generator settings."""
    name = profile_id
    block = data.get("generator")
    if isinstance(block, Mapping) and block.get("name") is not None:
        raw_name = block["name"]
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise _ProfileError(f"генератор {profile_id}: name должен быть непустой строкой")
        name = raw_name.strip()
    cost = _generation_value(data, "max_cost")
    try:
        max_cost = float(cost) if not isinstance(cost, bool) else cost
    except (TypeError, ValueError, OverflowError) as ex:
        raise _ProfileError(f"генератор {profile_id}: max_cost должен быть числом") from ex
    if not isinstance(max_cost, float) or not math.isfinite(max_cost) or max_cost <= 0:
        raise _ProfileError(f"генератор {profile_id}: max_cost должен быть положительным числом")
    profile: dict[str, Any] = {
        "name": name,
        "gpu": _generation_text(data, "gpu", profile_id),
        "image": _generation_text(data, "image", profile_id),
        "max_cost": max_cost,
    }
    rent = _generation_rent(data, profile_id)
    if rent:
        profile["rent"] = rent
    return {"profile": profile}


def _generation_rent(data: Mapping[str, Any], profile_id: str) -> dict[str, Any]:
    """Merge the optional ``rent`` mapping with the legacy rental fields."""
    block = data.get("generator")
    raw = None
    if isinstance(block, Mapping) and "rent" in block:
        raw = block["rent"]
    elif "rent" in data:
        raw = data["rent"]
    rent: dict[str, Any] = {}
    if raw is not None:
        if not isinstance(raw, Mapping):
            raise _ProfileError(f"rent профиля {profile_id} должен быть словарём")
        extra = sorted(str(key) for key in raw if key not in _RENT_KEYS)
        if extra:
            raise _ProfileError(f"rent профиля {profile_id}: лишние ключи {', '.join(extra)}")
        for key, value in raw.items():
            rent[str(key)] = _rent_value(str(key), value, profile_id)
    for key in (*_RENT_INT_KEYS, *_RENT_FLOAT_KEYS):
        if key not in data:
            continue
        value = _rent_value(key, data[key], profile_id)
        if key in rent and rent[key] != value:
            raise _ProfileError(
                f"профиль {profile_id}: {key} расходится с generator.rent ({rent[key]} != {value})"
            )
        rent[key] = value
    return rent


def _rent_value(key: str, value: Any, profile_id: str) -> int | float:
    """Validate one rental filter against the ``server`` cube contract."""
    label = f"rent.{key} профиля {profile_id}"
    if key in _RENT_INT_KEYS:
        minimum = 1 if key == "disk_space" else 0
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise _ProfileError(f"{label} должен быть целым >= {minimum}")
        return value
    try:
        number = float(value) if not isinstance(value, bool) else value
    except (TypeError, ValueError, OverflowError) as ex:
        raise _ProfileError(f"{label} должен быть числом") from ex
    if not isinstance(number, float) or not math.isfinite(number) or number < 0:
        raise _ProfileError(f"{label} должен быть неотрицательным числом")
    return number


def _generation_workflow(
    state: _RunState,
    directory: Path,
    profile_id: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Read the legacy graph and its semantic node roles."""
    path = directory / _WORKFLOW_FILENAME
    if path.is_symlink():
        raise _ProfileError(f"{_WORKFLOW_FILENAME} профиля {profile_id} не может быть symlink")
    if not path.exists():
        path = state.layout.profiles_dir / _SHARED_DIR / _WORKFLOWS_DIR / _DEFAULT_WORKFLOW
        if not path.is_file():
            raise _ProfileError(
                f"у профиля {profile_id} нет {_WORKFLOW_FILENAME} и нет общего {path}"
            )
    raw = _read_json_asset(path, state.layout.profiles_dir, profile_id)
    if not isinstance(raw, Mapping) or not raw:
        raise _ProfileError(f"workflow профиля {profile_id} должен быть непустым объектом")
    roles_raw = raw.get("roles")
    graph_raw: Any = raw.get("graph") if roles_raw is not None else raw
    if roles_raw is not None and not isinstance(graph_raw, Mapping):
        raise _ProfileError(f"workflow профиля {profile_id}: graph должен быть объектом")
    if roles_raw is None:
        roles_path = directory / _WORKFLOW_ROLES_FILENAME
        if roles_path.is_symlink():
            raise _ProfileError(
                f"{_WORKFLOW_ROLES_FILENAME} профиля {profile_id} не может быть symlink"
            )
        if roles_path.exists():
            roles_raw = _read_json_asset(
                roles_path,
                state.layout.profiles_dir,
                profile_id,
            )
    if roles_raw is None:
        raise _ProfileError(
            f"у профиля {profile_id} нет ролей workflow: нужен {_WORKFLOW_ROLES_FILENAME} "
            "или поле roles в workflow"
        )
    roles = _generation_roles(roles_raw, profile_id)
    graph = _generation_graph(graph_raw, roles, profile_id)
    return roles, graph


def _read_json_asset(path: Path, root: Path, profile_id: str) -> Any:
    """Read one JSON asset inside the profiles root without following links."""
    payload = _read_regular_bytes(path, root, profile_id)
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise _ProfileError(f"битый JSON {path.name} профиля {profile_id}: {ex}") from ex


def _generation_roles(raw: Any, profile_id: str) -> dict[str, str]:
    """Validate the legacy workflow role map."""
    if not isinstance(raw, Mapping):
        raise _ProfileError(f"карта ролей workflow профиля {profile_id} должна быть объектом")
    roles: dict[str, str] = {}
    for role in (*_WORKFLOW_REQUIRED_ROLES, *_WORKFLOW_OPTIONAL_ROLES):
        if role not in raw:
            continue
        node = raw[role]
        if not isinstance(node, str) or not node:
            raise _ProfileError(
                f"карта ролей workflow профиля {profile_id}: "
                f"роль {role!r} должна быть непустым id узла"
            )
        roles[role] = node
    missing = [role for role in _WORKFLOW_REQUIRED_ROLES if role not in roles]
    if missing:
        raise _ProfileError(
            f"в карте ролей workflow профиля {profile_id} нет обязательных ролей: "
            f"{', '.join(missing)}"
        )
    return roles


def _generation_graph(
    raw: Any,
    roles: dict[str, str],
    profile_id: str,
) -> dict[str, Any]:
    """Validate the graph nodes the role map points to."""
    if not isinstance(raw, Mapping) or not raw:
        raise _ProfileError(f"workflow профиля {profile_id} должен быть непустым объектом")
    graph = copy.deepcopy(dict(raw))
    for role in _WORKFLOW_REQUIRED_ROLES:
        node = roles[role]
        data = graph.get(node)
        if not isinstance(data, Mapping) or not isinstance(data.get("inputs"), Mapping):
            raise _ProfileError(
                f"workflow профиля {profile_id}: роль {role!r} указывает "
                f"на узел {node!r} без словаря inputs"
            )
    for role in _WORKFLOW_OPTIONAL_ROLES:
        optional = roles.get(role)
        if optional is None:
            continue
        data = graph.get(optional)
        if not isinstance(data, Mapping) or not isinstance(data.get("inputs"), Mapping):
            del roles[role]
    return graph


def _generation_template(directory: Path, profile_id: str) -> str:
    """Read the required legacy scene template."""
    for name in _SCENE_TEMPLATES:
        path = directory / name
        if path.is_symlink():
            raise _ProfileError(f"{name} профиля {profile_id} не может быть symlink")
        if path.exists() and not path.is_file():
            raise _ProfileError(f"{name} профиля {profile_id} должен быть обычным файлом")
    try:
        _, text = read_template_file(directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: {ex}") from ex
    return text


def _generation_looks(directory: Path, profile_id: str) -> tuple[_GenerationLook, ...]:
    """Read the required look cards and their prompt overrides."""
    raw_looks = _look_items(directory, profile_id)
    if raw_looks is None:
        raise _ProfileError(
            f"у профиля {profile_id} нет looks.yaml: generation требует карточки луков"
        )
    overrides_path = directory / "look_overrides.yaml"
    if overrides_path.is_symlink():
        raise _ProfileError(f"look_overrides.yaml профиля {profile_id} не может быть symlink")
    try:
        overrides = read_look_overrides(directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: {ex}") from ex
    looks: list[_GenerationLook] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_looks, start=1):
        if not isinstance(raw, Mapping):
            raise _ProfileError(f"looks.yaml профиля {profile_id}: look {index} не словарь")
        raw_id = str(raw.get("id") or "").strip()
        variant = _slug(raw_id)
        if not raw_id or not variant:
            raise _ProfileError(
                f"looks.yaml профиля {profile_id}: у look {index} нет безопасного id"
            )
        if variant in seen:
            raise _ProfileError(f"looks.yaml профиля {profile_id}: повтор id {variant!r}")
        seen.add(variant)
        looks.append(
            _GenerationLook(
                variant=variant,
                values={str(key): value for key, value in raw.items()},
                override=overrides.pop(raw_id, None),
            )
        )
    if overrides:
        unknown = ", ".join(sorted(overrides))
        raise _ProfileError(
            f"look_overrides.yaml профиля {profile_id}: override неизвестных луков {unknown}"
        )
    return tuple(looks)


def _generation_variants(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
    roles: Mapping[str, str],
    *,
    width: int,
    height: int,
    frames: int,
    fps: int,
) -> tuple[_GenerationVariant, ...]:
    """Materialize one supplier variant per look with its fixed scene prompt."""
    template = _generation_template(directory, profile_id)
    looks = _generation_looks(directory, profile_id)
    cfg = _generation_cfg(data, profile_id)
    negative = _generation_negative(directory, profile_id, roles)
    single = len(looks) == 1
    variants: list[_GenerationVariant] = []
    seen: set[str] = set()
    for look in looks:
        variant = "main" if single else look.variant
        if variant in seen:
            raise _ProfileError(
                f"профиль {profile_id}: два лука дают один supplier-вариант {variant!r}"
            )
        seen.add(variant)
        prompt = _generation_prompt(template, look, profile_id)
        stem = _media_stem(profile_id, variant)
        rules = _generation_patch_rules(
            roles=roles,
            prompt=prompt,
            negative=negative,
            cfg=cfg,
            width=width,
            height=height,
            frames=frames,
            fps=fps,
            stem=stem,
        )
        variants.append(
            _GenerationVariant(
                variant=variant,
                prompt=prompt,
                stem=stem,
                rules=tuple(rules),
            )
        )
    return tuple(variants)


def _generation_cfg(data: Mapping[str, Any], profile_id: str) -> float | None:
    """Read the optional legacy sampler ``cfg`` value."""
    raw = _generation_value(data, "cfg")
    if raw is None:
        return None
    try:
        value = float(raw) if not isinstance(raw, bool) else raw
    except (TypeError, ValueError, OverflowError) as ex:
        raise _ProfileError(f"генератор {profile_id}: cfg должен быть числом") from ex
    if not isinstance(value, float) or not math.isfinite(value):
        raise _ProfileError(f"генератор {profile_id}: cfg должен быть конечным числом")
    return value


def _generation_negative(
    directory: Path,
    profile_id: str,
    roles: Mapping[str, str],
) -> str | None:
    """Read the optional negative prompt and require its workflow role."""
    path = directory / "negative_prompt.txt"
    if path.is_symlink():
        raise _ProfileError(f"negative_prompt.txt профиля {profile_id} не может быть symlink")
    try:
        text = read_negative_prompt(directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: {ex}") from ex
    if text is None:
        return None
    if "negative" not in roles:
        raise _ProfileError(
            f"negative_prompt.txt профиля {profile_id} не выражается: в workflow нет роли negative"
        )
    return text


def _generation_prompt(
    template: str,
    look: _GenerationLook,
    profile_id: str,
) -> str:
    """Fill the scene template of one look or reject it explicitly."""
    if look.override is not None:
        return look.override
    spin = _SPIN_RE.search(template)
    if spin is not None:
        raise _ProfileError(
            f"лук {look.variant!r} профиля {profile_id}: спин-вариант {spin.group(0)!r} "
            "не выражается fixed-правилом patch"
        )
    values = dict(look.values)
    values["age_text"] = age_text(values.get("age"))
    missing = sorted(
        {
            match.group(0)[1:-1]
            for match in _PROMPT_PLACEHOLDER_RE.finditer(template)
            if match.group(0)[1:-1] not in values
        }
    )
    if missing:
        raise _ProfileError(
            f"лук {look.variant!r} профиля {profile_id}: в промпте нет значений "
            f"{', '.join(missing)}"
        )
    text = template
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def _generation_patch_rules(
    *,
    roles: Mapping[str, str],
    prompt: str,
    negative: str | None,
    cfg: float | None,
    width: int,
    height: int,
    frames: int,
    fps: int,
    stem: str,
) -> list[dict[str, Any]]:
    """Build the ``patch`` rules that fill the legacy graph per item."""
    rules: list[dict[str, Any]] = [
        _fixed_rule(("video_latent", "width"), width),
        _fixed_rule(("video_latent", "height"), height),
        _fixed_rule(("video_latent", "length"), frames),
    ]
    if "audio_latent" in roles:
        rules.append(_fixed_rule(("audio_latent", "frames_number"), frames))
        rules.append(_fixed_rule(("audio_latent", "frame_rate"), fps))
    rules.append(_fixed_rule(("prompt", "text"), prompt))
    if negative is not None and "negative" in roles:
        rules.append(_fixed_rule(("negative", "text"), negative))
    rules.append({"path": ["@sampler", "inputs", "seed"], "op": "seed"})
    if cfg is not None:
        rules.append(_fixed_rule(("sampler", "cfg"), cfg))
    rules.extend(
        [
            _fixed_rule(("conditioning", "frame_rate"), fps),
            _fixed_rule(("output", "frame_rate"), fps),
            _fixed_rule(("output", "filename_prefix"), stem),
            _fixed_rule(("output", "save_metadata"), False),
        ]
    )
    return rules


def _fixed_rule(role_path: tuple[str, str], value: Any) -> dict[str, Any]:
    """Build one ``fixed`` patch rule for a semantic role input."""
    role, key = role_path
    return {"path": [f"@{role}", "inputs", key], "op": "fixed", "value": value}


def _generation_supplier_payload(
    goal: GeneratorConfig,
    profile_id: str,
    supplier_id: str,
    server: Mapping[str, Any],
    variants: Sequence[_GenerationVariant],
    roles: Mapping[str, str],
) -> dict[str, Any]:
    """Build the strict ``server -> patch -> comfy -> download -> stash`` supplier."""
    recipe_variants: dict[str, Any] = {}
    for variant in variants:
        media = f"{variant.stem}.mp4"
        recipe_variants[variant.variant] = {
            "type": "video",
            "steps": [
                {"id": "server", "cube": "server", "config": copy.deepcopy(dict(server))},
                {
                    "id": "patch",
                    "cube": "patch",
                    "inputs": {"document": {"$file": _WORKFLOW_FILENAME}},
                    "config": {
                        "unpack": "graph",
                        "rules": [copy.deepcopy(dict(rule)) for rule in variant.rules],
                    },
                },
                {
                    "id": "comfy",
                    "cube": "comfy",
                    "inputs": {
                        "server": {"$step": "server", "output": "server"},
                        "graph": {"$step": "patch", "output": "document"},
                    },
                    "config": {
                        "stages": [
                            {
                                "graph_input": "graph",
                                "outputs": {"video": roles["output"]},
                            }
                        ]
                    },
                },
                {
                    "id": "download",
                    "cube": "download",
                    "inputs": {"outputs": {"$step": "comfy", "output": "outputs"}},
                    "config": {"outputs": {"video": media}},
                },
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {"media": media},
                    "config": {"supplier_id": supplier_id, "type": "video"},
                },
            ],
        }
    return {
        "target": goal.target,
        "refill_at": goal.refill_at,
        "description": f"Мигрировано из legacy-профиля {profile_id} (generation/video).",
        "recipe": {"variants": recipe_variants},
    }


def _generation_profile_payload(
    data: Mapping[str, Any],
    *,
    profile_id: str,
    supplier_id: str,
    variants: Sequence[_GenerationVariant],
    style: Mapping[str, Any],
    theme: str,
    language: str,
    publish_profile: str,
    audio: tuple[str, ...],
    text_asset: _TextAsset | None,
    title: _TitleSource,
) -> dict[str, Any]:
    """Build the recipe-only profile YAML content of a generation profile."""
    payload = _kept_profile(data, theme=theme, language=language, publish_profile=publish_profile)
    recipe_variants: dict[str, Any] = {}
    for variant in variants:
        recipe_variants[variant.variant] = {
            "type": "video",
            "steps": _video_steps(
                profile_id=profile_id,
                supplier_id=supplier_id,
                variant=variant.variant,
                style=style,
                format_spec=None,
                theme=theme,
                language=language,
                publish_profile=publish_profile,
                audio=audio,
                text_asset=text_asset,
                title=title,
            ),
        }
    payload["recipe"] = {"variants": recipe_variants}
    return payload


def _validate_generation_recipe(
    supplier_id: str,
    *,
    profile_id: str,
    variants: Sequence[_GenerationVariant],
    roles: Mapping[str, str],
    document: Mapping[str, Any],
    data_dir: Path,
) -> None:
    """Apply every patch rule to the graph and check the declared output node."""
    context = CubeContext(data_dir=data_dir, work_dir=data_dir)
    cube = PatchCube()
    for variant in variants:
        config = {
            "unpack": "graph",
            "rules": [copy.deepcopy(dict(rule)) for rule in variant.rules],
        }
        items = [
            CubeItem(
                key=f"{supplier_id}:{variant.variant}",
                inputs={"document": copy.deepcopy(dict(document))},
            )
        ]
        try:
            result = cube.run(items, config, context=context)
        except CubeError as ex:
            raise _ProfileError(
                f"поставщик {supplier_id}: правила patch варианта {variant.variant!r} "
                f"не выражаются: {ex}"
            ) from ex
        outcome = result.outcomes[0]
        if outcome.status is not CubeOutcomeStatus.OK:
            raise _ProfileError(
                f"поставщик {supplier_id}: правило patch варианта {variant.variant!r} "
                f"не применяется: {outcome.reason}"
            )
        patched = outcome.outputs.get("document")
        if not isinstance(patched, Mapping):
            raise _ProfileError(
                f"поставщик {supplier_id}: patch варианта {variant.variant!r} не вернул граф"
            )
        prompt_node = patched.get(roles["prompt"])
        if not isinstance(prompt_node, Mapping) or not isinstance(
            prompt_node.get("inputs"), Mapping
        ):
            raise _ProfileError(
                f"поставщик {supplier_id}: в графе варианта {variant.variant!r} "
                f"нет узла промпта {roles['prompt']!r}"
            )
        if prompt_node["inputs"].get("text") != variant.prompt:
            raise _ProfileError(
                f"поставщик {supplier_id}: patch варианта {variant.variant!r} "
                "не проставил промпт в граф"
            )
        if not isinstance(patched.get(roles["output"]), Mapping):
            raise _ProfileError(
                f"поставщик {supplier_id}: в графе варианта {variant.variant!r} "
                f"нет выходного узла {roles['output']!r}"
            )
    if not variants:  # pragma: no cover - looks.yaml is never empty
        raise _ProfileError(f"у профиля {profile_id} нет вариантов generation")


@dataclass(frozen=True, slots=True)
class _TextAsset:
    """Resolved text prompt, model, font and LLM config of a photo card profile."""

    prompt: str
    model: str
    font: str
    config: Mapping[str, Any]
    copy_to: Path | None = None
    payload: bytes = b""


def _text_asset(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
    profiles_root: Path,
    wants_text: bool,
    *,
    content_type: str = "photo",
    scene_template: bool = False,
) -> _TextAsset | None:
    """Read the legacy text prompt, model and font or reject the profile.

    ``scene_template`` marks generation profiles, whose ``prompt_template.txt``
    is the supplier scene prompt rather than a text step source.
    """
    if not wants_text:
        return None
    video = content_type == "video"
    prompt = _read_text_prompt(directory, profile_id, scene_template=scene_template)
    raw_model = data.get("text_model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise _ProfileError(f"у профиля {profile_id} нет text_model для шага llm")
    raw_font = data.get("font")
    if not isinstance(raw_font, str) or not raw_font.strip():
        raise _ProfileError(f"у профиля {profile_id} нет font для карточки")
    font_path = _resolve_font(directory, raw_font, profiles_root, profile_id)
    _reject_separate_footer_font(data, directory, profiles_root, profile_id, font_path)
    root = profiles_root.parent
    copy_to: Path | None = None
    payload = b""
    if not font_path.is_relative_to(directory):
        copy_to = directory / "fonts" / font_path.name
        payload = _read_regular_bytes(font_path, root, profile_id)
    model = raw_model.strip()
    return _TextAsset(
        prompt=prompt,
        model=model,
        font=str(copy_to if copy_to is not None else font_path),
        config={
            "role": "generate",
            "model": model,
            "system": prompt,
            "prompt": _VIDEO_TEXT_JSON_PROMPT if video else _TEXT_JSON_PROMPT,
            "schema": {
                name: dict(spec)
                for name, spec in (_VIDEO_TEXT_SCHEMA if video else _TEXT_SCHEMA).items()
            },
        },
        copy_to=copy_to,
        payload=payload,
    )


def _read_text_prompt(directory: Path, profile_id: str, *, scene_template: bool = False) -> str:
    """Read the first legacy text card, preferring ``prompts.yaml``."""
    _check_prompt_source(directory, "prompts.yaml", profile_id)
    _check_prompt_source(directory, "text_prompt.txt", profile_id)
    if not scene_template:
        _reject_prompt_template(directory, profile_id)
    try:
        cards = read_text_cards(directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: {ex}") from ex
    if not cards:
        raise _ProfileError(f"у профиля {profile_id} нет пригодного текстового промпта")
    prompt = cards[0].body.strip()
    if not prompt:
        raise _ProfileError(f"у профиля {profile_id} пустой текстовый промпт")
    placeholder = _PROMPT_PLACEHOLDER_RE.search(prompt)
    if placeholder is not None:
        raise _ProfileError(
            f"промпт профиля {profile_id} содержит подстановку {placeholder.group(0)!r}: "
            "llm-кубик не выражает её без потери"
        )
    return prompt


def _reject_prompt_template(directory: Path, profile_id: str) -> None:
    """Reject the scene template the text recipe cannot reproduce."""
    name = "prompt_template.txt"
    _check_prompt_source(directory, name, profile_id)
    if (directory / name).exists():
        raise _ProfileError(
            f"{name} профиля {profile_id} не выражается рецептом: "
            "шаблон сцены не переносится в текстовый шаг llm"
        )


def _check_prompt_source(directory: Path, name: str, profile_id: str) -> None:
    """Reject a symlinked or non-file legacy prompt source."""
    path = directory / name
    if path.is_symlink():
        raise _ProfileError(f"{name} профиля {profile_id} не может быть symlink")
    if path.exists() and not path.is_file():
        raise _ProfileError(f"{name} профиля {profile_id} должен быть обычным файлом")


def _reject_separate_footer_font(
    data: Mapping[str, Any],
    directory: Path,
    profiles_root: Path,
    profile_id: str,
    font_path: Path,
) -> None:
    """Reject a footer font that the single overlay font cannot express."""
    raw = data.get("footer_font")
    if raw is None or raw is False:
        return
    if not isinstance(raw, str) or not raw.strip():
        raise _ProfileError(f"footer_font профиля {profile_id} должен быть непустой строкой")
    footer_path = _resolve_font(directory, raw.strip(), profiles_root, profile_id)
    if footer_path != font_path:
        raise _ProfileError(
            f"footer_font профиля {profile_id} отличается от font: "
            "overlay-кубик поддерживает только один шрифт"
        )


def _resolve_font(directory: Path, name: str, profiles_root: Path, profile_id: str) -> Path:
    """Resolve a legacy font name in the profile or shared fonts."""
    if "/" in name or "\\" in name or name in {"", ".", ".."}:
        raise _ProfileError(f"небезопасное имя шрифта {name!r} у профиля {profile_id}")
    root = profiles_root.parent
    for candidate in (
        directory / "fonts" / name,
        profiles_root / _SHARED_DIR / "fonts" / name,
    ):
        if candidate.is_symlink():
            raise _ProfileError(f"шрифт {name!r} не может быть symlink: {candidate}")
        if candidate.is_file():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root):
                raise _ProfileError(f"шрифт {name!r} выходит за data_dir: {candidate}")
            return resolved
    raise _ProfileError(f"шрифт {name!r} не найден у профиля {profile_id}")


def _card_size(data: Mapping[str, Any], profile_id: str) -> tuple[int, int]:
    """Read the required legacy width and height of a photo card."""
    width = _generator_int(data, "width", profile_id)
    height = _generator_int(data, "height", profile_id)
    for value, label in ((width, "width"), (height, "height")):
        if not 2 <= value <= 8192:
            raise _ProfileError(
                f"генератор {profile_id}: {label} должен быть целым в диапазоне 2..8192"
            )
    return width, height


def _generator_int(data: Mapping[str, Any], key: str, profile_id: str) -> int:
    """Read a positive legacy generator integer from the root or its block."""
    value = data.get(key)
    if value is None:
        block = data.get("generator")
        if isinstance(block, Mapping):
            value = block.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _ProfileError(f"генератор {profile_id}: {key} должен быть целым >= 1")
    return value


def _card_production(data: Mapping[str, Any], profile_id: str) -> None:
    """Validate the single ``card``/``photo`` production step of a photo profile."""
    raw = data.get("production")
    if raw is None:
        raise _ProfileError(f"у профиля {profile_id} нет production")
    if isinstance(raw, Mapping):
        steps: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        steps = list(raw)
    else:
        raise _ProfileError(f"production профиля {profile_id} должен быть словарём или списком")
    if len(steps) != 1:
        raise _ProfileError(
            f"programmatic/photo {profile_id}: production должен содержать ровно один шаг"
        )
    step = steps[0]
    if not isinstance(step, Mapping):
        raise _ProfileError(f"шаг production профиля {profile_id} должен быть словарём")
    extra = sorted(str(key) for key in step if key not in {"producer", "type", "qa"})
    if extra:
        raise _ProfileError(f"production профиля {profile_id}: лишние ключи {', '.join(extra)}")
    if step.get("producer") != "card":
        raise _ProfileError(
            f"programmatic/photo {profile_id}: producer должен быть card, "
            f"получено {step.get('producer')!r}"
        )
    kind = step.get("type", "photo")
    if kind != "photo":
        raise _ProfileError(
            f"programmatic/photo {profile_id}: producer card несовместим с type {kind!r}"
        )
    qa = step.get("qa", list(_CARD_QA))
    if not isinstance(qa, (list, tuple)) or tuple(qa) != _CARD_QA:
        raise _ProfileError(
            f"QA профиля {profile_id} не выражается рецептом: ожидалось {list(_CARD_QA)}, "
            f"получено {qa!r}"
        )


def _reject_legacy_quality(
    directory: Path,
    data: Mapping[str, Any],
    profile_id: str,
) -> None:
    """Reject legacy text checks and Jade that the recipe cannot express."""
    jade = data.get("jade")
    if jade is not None and jade is not False:
        raise _ProfileError(
            f"jade профиля {profile_id} не выражается рецептом: гейт Jade не переносится"
        )
    checks = data.get("checks")
    if checks is not None:
        if not isinstance(checks, list):
            raise _ProfileError(f"checks профиля {profile_id} должен быть списком")
        if checks:
            raise _ProfileError(
                f"checks профиля {profile_id} не выражаются рецептом: текстовые проверки "
                "не переносятся"
            )
    try:
        qa_cards = read_library_role(directory, "qa")
    except ProfileError as ex:
        raise _ProfileError(f"prompts.yaml профиля {profile_id}: {ex}") from ex
    if qa_cards:
        raise _ProfileError(f"QA-роль prompts.yaml профиля {profile_id} не выражается рецептом")


def _legacy_style(data: Mapping[str, Any], profile_id: str) -> dict[str, Any]:
    """Collect and validate the legacy card style fields of a profile."""
    style: dict[str, Any] = {}
    hug_text = data.get("hug_text", False)
    if not isinstance(hug_text, bool):
        raise _ProfileError(f"style.hug_text профиля {profile_id} должен быть bool")
    card_width = data.get("card_width")
    if hug_text and card_width is not None:
        raise _ProfileError(f"style профиля {profile_id}: hug_text и card_width взаимоисключающие")
    for key in sorted(_LEGACY_STYLE_KEYS):
        if key not in data or data[key] is None:
            continue
        style[key] = _style_value(key, data[key], profile_id)
    style.setdefault("text_color", "#000000")
    style.setdefault("text_bg_color", "#FFFFFF")
    return style


def _style_value(key: str, value: Any, profile_id: str) -> Any:
    """Validate one legacy style value against the overlay card contract."""
    label = f"style.{key} профиля {profile_id}"
    if key in _STYLE_COLORS:
        if not isinstance(value, str) or _HEX_COLOR_RE.fullmatch(value) is None:
            raise _ProfileError(f"{label} должен быть цветом #RRGGBB")
        return value
    if key in _STYLE_ALPHAS:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
            raise _ProfileError(f"{label} должен быть целым 0..255")
        return value
    if key in _STYLE_FLAGS:
        if not isinstance(value, bool):
            raise _ProfileError(f"{label} должен быть bool")
        return value
    if key in _STYLE_TEXT:
        if not isinstance(value, str):
            raise _ProfileError(f"{label} должен быть строкой")
        return value
    if key in _STYLE_NUMBERS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _ProfileError(f"{label} должен быть числом")
        try:
            number = float(value)
        except OverflowError as ex:
            raise _ProfileError(f"{label} должен быть конечным числом") from ex
        if not math.isfinite(number):
            raise _ProfileError(f"{label} должен быть конечным числом")
        minimum, maximum = _STYLE_RANGES.get(key, (None, None))
        if minimum is not None:
            if key in _STYLE_POSITIVE and number <= minimum:
                raise _ProfileError(f"{label} должен быть > {minimum:g}")
            if key not in _STYLE_POSITIVE and number < minimum:
                raise _ProfileError(f"{label} должен быть >= {minimum:g}")
        if maximum is not None and number > maximum:
            raise _ProfileError(f"{label} должен быть <= {maximum:g}")
        return number
    raise _ProfileError(f"{label}: поле не выражается конфигом overlay")


def _explicit_language(data: Mapping[str, Any], profile_id: str) -> str:
    """Require an explicit language instead of the loader's ``ru`` fallback."""
    raw = data.get("language")
    if not isinstance(raw, str) or not raw.strip():
        raise _ProfileError(f"у профиля {profile_id} нет language")
    return read_profile_language(data, profile_id)


def _publish_profile_id(data: Mapping[str, Any], profile_id: str) -> str:
    """Return the publish address: the legacy key or the profile id."""
    raw = data.get("profile_id")
    if raw is None:
        return profile_id
    if not isinstance(raw, str) or not is_safe_profile_id(raw):
        raise _ProfileError(f"небезопасный profile_id {raw!r} у профиля {profile_id}")
    return raw


def _crop(data: Mapping[str, Any], profile_id: str) -> str:
    """Read the optional legacy crop mode of the overlay format."""
    raw = data.get("crop", "crop")
    if not isinstance(raw, str) or raw not in {"crop", "pad"}:
        raise _ProfileError(f"crop профиля {profile_id} должен быть 'crop' или 'pad'")
    return raw


@dataclass(frozen=True, slots=True)
class _Look:
    """One legacy look that becomes a separate supplier variant."""

    variant: str
    color: str | None


def _read_looks(directory: Path, profile_id: str) -> tuple[_Look, ...]:
    """Read optional looks that split the supplier into several backgrounds."""
    raw_looks = _look_items(directory, profile_id)
    if raw_looks is None:
        return ()
    looks: list[_Look] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_looks, start=1):
        if not isinstance(raw, Mapping):
            raise _ProfileError(f"looks.yaml профиля {profile_id}: look {index} не словарь")
        variant = _slug(str(raw.get("id") or ""))
        if not variant:
            raise _ProfileError(
                f"looks.yaml профиля {profile_id}: у look {index} нет безопасного id"
            )
        if variant in seen:
            raise _ProfileError(f"looks.yaml профиля {profile_id}: повтор id {variant!r}")
        seen.add(variant)
        color = raw.get("text_bg_color")
        if color is not None and (
            not isinstance(color, str) or _HEX_COLOR_RE.fullmatch(color) is None
        ):
            raise _ProfileError(
                f"looks.yaml профиля {profile_id}: text_bg_color look {variant!r} "
                "должен быть цветом #RRGGBB"
            )
        looks.append(_Look(variant=variant, color=color))
    return tuple(looks)


def _look_items(directory: Path, profile_id: str) -> list[Any] | None:
    """Read the optional ``looks.yaml`` list without parsing one method's fields."""
    path = directory / "looks.yaml"
    if path.is_symlink():
        raise _ProfileError(f"looks.yaml профиля {profile_id} не может быть symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise _ProfileError(f"looks.yaml профиля {profile_id} должен быть обычным файлом")
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as ex:
        raise _ProfileError(f"не удалось прочитать looks.yaml профиля {profile_id}: {ex}") from ex
    if isinstance(payload, Mapping):
        raw_looks = payload.get("looks")
    elif isinstance(payload, list):
        raw_looks = payload
    else:
        raise _ProfileError(
            f"looks.yaml профиля {profile_id} должен быть словарём или списком looks"
        )
    if not isinstance(raw_looks, list):
        raise _ProfileError(f"looks.yaml профиля {profile_id} должен содержать список looks")
    if not raw_looks:
        raise _ProfileError(f"looks.yaml профиля {profile_id} не содержит карточек")
    return raw_looks


def _supplier_variants(
    style: Mapping[str, Any],
    looks: Sequence[_Look],
) -> dict[str, Mapping[str, Any]]:
    """Build the supplier recipe variants: one per look or a single main."""
    if not looks:
        return {"main": {"color": style["text_bg_color"]}}
    return {look.variant: {"color": look.color or style["text_bg_color"]} for look in looks}


def _supplier_payload(
    goal: GeneratorConfig,
    profile_id: str,
    supplier_id: str,
    variants: Mapping[str, Mapping[str, Any]],
    width: int,
    height: int,
) -> dict[str, Any]:
    """Build the strict supplier YAML content of the photo method."""
    recipe_variants: dict[str, Any] = {}
    for variant_id, spec in variants.items():
        color = str(spec["color"])
        recipe_variants[variant_id] = {
            "type": "photo",
            "steps": [
                {
                    "id": "background",
                    "cube": "background",
                    "config": {
                        "style": {
                            "name": "graphite",
                            "top": color,
                            "bottom": color,
                            "glow": color,
                            "accent": color,
                            "grain": 0,
                        },
                        "width": width,
                        "height": height,
                    },
                },
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {"media": {"$step": "background", "output": "media"}},
                    "config": {"supplier_id": supplier_id, "type": "photo"},
                },
            ],
        }
    return {
        "target": goal.target,
        "refill_at": goal.refill_at,
        "description": f"Мигрировано из legacy-профиля {profile_id} (programmatic/photo).",
        "recipe": {"variants": recipe_variants},
    }


def _profile_payload(
    data: Mapping[str, Any],
    *,
    profile_id: str,
    supplier_id: str,
    variants: Sequence[str],
    style: Mapping[str, Any],
    width: int,
    height: int,
    crop: str,
    theme: str,
    language: str,
    publish_profile: str,
    wants_text: bool,
    text_asset: _TextAsset | None,
) -> dict[str, Any]:
    """Build the recipe-only profile YAML content."""
    payload = _kept_profile(data, theme=theme, language=language, publish_profile=publish_profile)
    recipe_variants: dict[str, Any] = {}
    for variant in variants:
        recipe_variants[variant] = {
            "type": "photo",
            "steps": _photo_steps(
                profile_id=profile_id,
                supplier_id=supplier_id,
                variant=variant,
                style=style,
                width=width,
                height=height,
                crop=crop,
                theme=theme,
                language=language,
                publish_profile=publish_profile,
                text_asset=text_asset if wants_text else None,
            ),
        }
    payload["recipe"] = {"variants": recipe_variants}
    return payload


def _kept_profile(
    data: Mapping[str, Any],
    *,
    theme: str,
    language: str,
    publish_profile: str,
) -> dict[str, Any]:
    """Keep the non-legacy identity fields and drop generation settings."""
    payload: dict[str, Any] = {
        key: data[key]
        for key in _KEPT_PROFILE_KEYS
        if key in data and data[key] is not None and key != "niche"
    }
    payload["theme"] = theme
    payload["niche"] = theme
    payload["language"] = language
    payload["profile_id"] = publish_profile
    return payload


def _photo_steps(
    *,
    profile_id: str,
    supplier_id: str,
    variant: str,
    style: Mapping[str, Any],
    width: int,
    height: int,
    crop: str,
    theme: str,
    language: str,
    publish_profile: str,
    text_asset: _TextAsset | None,
) -> list[dict[str, Any]]:
    """Build the claim-first recipe steps of one photo variant."""
    steps: list[dict[str, Any]] = [
        {
            "id": "claim",
            "cube": "claim",
            "config": {"supplier": supplier_id, "variant": variant},
        }
    ]
    overlay_inputs: dict[str, Any] = {"media": {"$step": "claim", "output": "media"}}
    if text_asset is not None:
        steps.append(
            {
                "id": "text",
                "cube": "llm",
                "config": dict(text_asset.config),
            }
        )
        values = {"$step": "text", "output": "data"}
        for block in ("block1", "block2"):
            step_id = f"text_{block}"
            steps.append(
                {
                    "id": step_id,
                    "cube": "prompts",
                    "inputs": {"template": "{" + block + "}", "values": values},
                }
            )
            overlay_inputs[block] = {"$step": step_id, "output": "prompt"}
    overlay_style = dict(style)
    if text_asset is not None:
        overlay_style["font"] = text_asset.font
    steps.append(
        {
            "id": "overlay",
            "cube": "overlay",
            "inputs": overlay_inputs,
            "config": {
                "output": f"{_media_stem(profile_id, variant)}.png",
                "style": overlay_style,
                "format": {"width": width, "height": height, "crop": crop},
            },
        }
    )
    sidecar_inputs: dict[str, Any] = {"media": {"$step": "overlay", "output": "media"}}
    if text_asset is not None:
        sidecar_inputs["payload"] = {"$step": "text", "output": "data"}
    steps.append(
        {
            "id": "sidecar",
            "cube": "sidecar",
            "inputs": sidecar_inputs,
            "config": {"fields": {"type": "photo", "language": language}},
        }
    )
    steps.append(
        {
            "id": "publish",
            "cube": "publish",
            "inputs": {
                "media": {"$step": "overlay", "output": "media"},
                "sidecar": {"$step": "sidecar", "output": "sidecar"},
            },
            "config": {
                "type": "photo",
                "niche": theme,
                "language": language,
                "profile_id": publish_profile,
                "origin": "generation",
            },
        }
    )
    return steps


def _media_stem(profile_id: str, variant: str) -> str:
    """Build the safe media stem shared by the overlay and its sidecar."""
    return f"{_slug(profile_id.replace('/', '_'))}_{_slug(variant)}"


def _validate_supplier(
    supplier_id: str,
    payload: Mapping[str, Any],
    layout: _Layout,
    *,
    content_type: str,
    cubes: Sequence[str],
    documents: Mapping[str, Any] | None = None,
) -> None:
    """Validate the strict supplier contract and its recipe without writing.

    ``$file`` markers need files in the supplier directory, which does not
    exist during a dry run; *documents* substitutes them in memory so the
    recipe is validated with the same loader without touching the disk.
    """
    if "production" in payload:
        raise _ProfileError(f"поставщик {supplier_id}: production запрещён")
    extra = sorted(
        str(key) for key in payload if key not in {"target", "refill_at", "recipe", "description"}
    )
    if extra:
        raise _ProfileError(f"поставщик {supplier_id}: лишние ключи {', '.join(extra)}")
    recipe = payload.get("recipe")
    if not isinstance(recipe, Mapping):  # pragma: no cover - built by this script
        raise _ProfileError(f"поставщик {supplier_id}: recipe должен быть словарём")
    extra_recipe = sorted(str(key) for key in recipe if key != "variants")
    if extra_recipe:
        raise _ProfileError(f"поставщик {supplier_id}: в recipe лишние ключи")
    raw_variants = recipe.get("variants")
    if not isinstance(raw_variants, Mapping) or not raw_variants:
        raise _ProfileError(f"поставщик {supplier_id}: recipe.variants должен быть непустым")
    directory = layout.data_dir / SUPPLIERS_DIR / supplier_id
    if directory.is_symlink():
        raise _ProfileError(f"поставщик {supplier_id}: каталог не может быть symlink")
    validation_variants = (
        _inline_documents(raw_variants, documents) if documents is not None else raw_variants
    )
    try:
        variants = read_variants({"recipe": {"variants": validation_variants}}, directory)
    except ProfileError as ex:
        raise _ProfileError(f"поставщик {supplier_id}: неверный рецепт: {ex}") from ex
    if not variants:
        raise _ProfileError(f"поставщик {supplier_id}: recipe.variants пуст")
    plan_variants(variants)
    for variant in variants:
        if tuple(step.cube for step in variant.steps) != tuple(cubes):
            raise _ProfileError(
                f"поставщик {supplier_id}: шаги варианта {variant.id!r} должны быть "
                f"{', '.join(cubes)}"
            )
        last = variant.steps[-1]
        if last.config.get("supplier_id") != supplier_id or last.config.get("type") != content_type:
            raise _ProfileError(
                f"поставщик {supplier_id}: stash варианта {variant.id!r} должен ссылаться "
                f"на этот поставщик и тип {content_type}"
            )


def _inline_documents(variants: Any, documents: Mapping[str, Any]) -> Any:
    """Replace ``$file`` markers with their planned documents for validation."""
    if isinstance(variants, Mapping):
        if set(variants.keys()) == {"$file"}:
            name = variants["$file"]
            if isinstance(name, str) and name in documents:
                return copy.deepcopy(documents[name])
            return {key: _inline_documents(value, documents) for key, value in variants.items()}
        return {key: _inline_documents(value, documents) for key, value in variants.items()}
    if isinstance(variants, (list, tuple)):
        return [_inline_documents(item, documents) for item in variants]
    return variants


def _validate_profile(
    profile_id: str,
    directory: Path,
    payload: Mapping[str, Any],
) -> None:
    """Validate the recipe and the identity fields of the new profile."""
    read_profile_identity(payload, profile_id)
    read_profile_delivery(payload, profile_id)
    read_profile_title(payload, profile_id)
    read_profile_summary(payload, profile_id)
    read_profile_theme(payload, profile_id)
    read_profile_language(payload, profile_id)
    try:
        variants = read_variants(payload, directory)
    except ProfileError as ex:
        raise _ProfileError(f"профиль {profile_id}: неверный рецепт: {ex}") from ex
    if not variants:
        raise _ProfileError(f"профиль {profile_id}: recipe.variants пуст")
    plan_variants(variants)
    _validate_first_claim(profile_id, variants)
    _reject_generation_steps(profile_id, variants)
    _validate_recipe_tail(profile_id, variants)


def _validate_first_claim(profile_id: str, variants: Sequence[Any]) -> None:
    """Require the first step of every variant to be ``claim``."""
    for variant in variants:
        if variant.steps[0].cube != "claim":
            raise _ProfileError(
                f"профиль {profile_id}: первый шаг варианта {variant.id!r} должен быть claim"
            )


def _reject_generation_steps(profile_id: str, variants: Sequence[Any]) -> None:
    """Reject generation cubes inside a recipe-only profile."""
    for variant in variants:
        for step in variant.steps:
            if step.cube in _FORBIDDEN_PROFILE_CUBES:
                raise _ProfileError(
                    f"профиль {profile_id}: шаг {step.id!r} кубика {step.cube!r} "
                    "недопустим в рецепте: сырьё приходит только через claim"
                )


def _validate_recipe_tail(profile_id: str, variants: Sequence[Any]) -> None:
    """Require a sidecar step before the final publish step."""
    for variant in variants:
        cubes = [step.cube for step in variant.steps]
        if cubes[-1] != "publish":
            raise _ProfileError(
                f"профиль {profile_id}: последний шаг варианта {variant.id!r} должен быть publish"
            )
        if "sidecar" not in cubes:
            raise _ProfileError(
                f"профиль {profile_id}: в варианте {variant.id!r} нет шага sidecar для публикации"
            )


def _check_conflicts(
    writes: Sequence[_FileWrite],
    profile_dir: Path,
    data_dir: Path,
) -> tuple[str, ...]:
    """Compare every write with the existing file and reject silent overwrites."""
    changes: list[str] = []
    target = profile_dir / PROFILE_FILENAME
    for write in writes:
        _reject_symlink_chain(write.path, data_dir)
        if not write.path.exists():
            changes.append("create")
            continue
        if not write.path.is_file():
            raise _ProfileError(f"{write.path} существует и не является обычным файлом")
        if _write_matches(write):
            changes.append("unchanged")
            continue
        if write.path == target:
            changes.append("update")
            continue
        raise _ProfileError(
            f"{write.path} уже существует с другим содержимым: файл не перезаписывается"
        )
    return tuple(changes)


def _write_matches(write: _FileWrite) -> bool:
    """Return whether the target already holds exactly the planned bytes."""
    if not write.path.is_file():
        return False
    if write.source is None:
        return write.path.read_bytes() == write.payload
    return _sha256_file(write.path, "миграция") == _sha256_file(write.source, "миграция")


def _reject_symlink_chain(path: Path, root: Path) -> None:
    """Reject a symlink anywhere between *root* and the write target."""
    if not path.is_relative_to(root):
        raise _ProfileError(f"путь выходит за data_dir: {path}")
    current = path
    while current != root:
        if current.is_symlink():
            raise _ProfileError(f"symlink запрещён в пути записи: {current}")
        current = current.parent


def _actions(writes: Sequence[_FileWrite], changes: Sequence[str]) -> tuple[MigrationAction, ...]:
    """Pair planned writes with their change kind for the report."""
    return tuple(
        MigrationAction(kind=write.kind, target=str(write.path), change=change, detail=write.detail)
        for write, change in zip(writes, changes, strict=True)
    )


def _apply_plan(state: _RunState, plan: _ProfilePlan) -> None:
    """Write every file of one plan atomically, rolling back on any error."""
    backups: list[tuple[Path, bytes | None]] = []
    created: list[Path] = []
    try:
        for write in plan.writes:
            if _write_matches(write):
                continue
            _ensure_directory(write.path.parent, state.layout.data_dir, created)
            previous = write.path.read_bytes() if write.path.exists() else None
            if write.source is not None:
                _atomic_copy_file(write.source, write.path)
            else:
                _atomic_write_bytes(write.path, write.payload)
            backups.append((write.path, previous))
        _insert_raw_items(state, plan)
        if any(write.kind == "supplier" for write in plan.writes):
            assert plan.supplier_id is not None
            get_supplier(state.layout.data_dir, plan.supplier_id)
    except BaseException:
        if plan.raw_items and state.write_connection is not None:
            state.write_connection.rollback()
        _rollback(backups, created)
        raise


def _insert_raw_items(state: _RunState, plan: _ProfilePlan) -> None:
    """Insert every planned raw item in one transaction."""
    if not plan.raw_items:
        return
    connection = _write_connection(state)
    now = datetime.now(UTC)
    for row in plan.raw_items:
        raw_pool_db.insert_raw_item(
            connection,
            raw_id=row.raw_id,
            supplier_id=row.supplier_id,
            variant_id=row.variant_id,
            content_type=row.content_type,
            path=row.path,
            meta=row.meta,
            now=now,
        )
    connection.commit()


def _ensure_directory(path: Path, root: Path, created: list[Path]) -> None:
    """Create the missing directory chain without following symlinks."""
    if not path.is_relative_to(root):
        raise _ProfileError(f"каталог выходит за data_dir: {path}")
    missing: list[Path] = []
    current = path
    while current != root:
        if current.is_symlink():
            raise _ProfileError(f"каталог не может быть symlink: {current}")
        if current.exists():
            if not current.is_dir():
                raise _ProfileError(f"путь существует и не каталог: {current}")
            break
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        created.append(directory)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write bytes through a temp file in the same directory and rename."""
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temp_name).replace(path)
    except BaseException:
        with suppress(OSError):
            Path(temp_name).unlink()
        raise


def _atomic_copy_file(source: Path, path: Path) -> None:
    """Copy *source* through a temp file in the target directory and rename."""
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle, source.open("rb") as origin:
            shutil.copyfileobj(origin, handle, 1024 * 1024)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temp_name).replace(path)
    except BaseException:
        with suppress(OSError):
            Path(temp_name).unlink()
        raise


def _rollback(backups: Sequence[tuple[Path, bytes | None]], created: Sequence[Path]) -> None:
    """Restore the previous file contents and remove new files and directories."""
    for path, previous in reversed(backups):
        try:
            if previous is None:
                if path.exists() and not path.is_symlink():
                    path.unlink()
            else:
                _atomic_write_bytes(path, previous)
        except OSError:
            continue
    for directory in reversed(created):
        try:
            directory.rmdir()
        except OSError:
            continue


def _dump_yaml(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping to deterministic UTF-8 YAML bytes."""
    return yaml.safe_dump(
        dict(payload),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).encode("utf-8")


def _dump_json(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping to deterministic UTF-8 JSON bytes."""
    return (json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_regular_bytes(path: Path, root: Path, profile_id: str) -> bytes:
    """Read bytes from a regular file inside *root* and reject symlinks."""
    if path.is_symlink():
        raise _ProfileError(f"файл {path} профиля {profile_id} не может быть symlink")
    if not path.is_file():
        raise _ProfileError(f"файл {path} профиля {profile_id} не найден")
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise _ProfileError(f"файл {path} профиля {profile_id} выходит за data_dir")
    try:
        return resolved.read_bytes()
    except OSError as ex:
        raise _ProfileError(f"не удалось прочитать {path}: {ex}") from ex


def _is_migrated(data: Mapping[str, Any]) -> bool:
    """Return whether the profile is already recipe-only in migrated form."""
    recipe = data.get("recipe")
    if not isinstance(recipe, Mapping):
        return False
    variants = recipe.get("variants")
    if not isinstance(variants, Mapping) or not variants:
        return False
    for variant in variants.values():
        if not isinstance(variant, Mapping):
            return False
        steps = variant.get("steps")
        if not isinstance(steps, list) or not steps:
            return False
        if any(not isinstance(step, Mapping) for step in steps):
            return False
        if steps[0].get("cube") != "claim":
            return False
        cubes = {step.get("cube") for step in steps}
        if cubes & {"uniq", "uniq_qc"}:
            if not cubes <= _UNIQ_PROFILE_CUBES:
                return False
        elif cubes & _FORBIDDEN_PROFILE_CUBES:
            return False
    if "production" in data or "generator" in data:
        return False
    return not any(key in data for key in ("engine_profile", "content_id", "checks", "jade"))


def _discover_profiles(profiles_dir: Path) -> tuple[tuple[str, ...], dict[str, str]]:
    """Scan ``<profiles_dir>`` for profile ids and unsafe entries."""
    if profiles_dir.is_symlink():
        raise MigrationError(f"profiles_dir не может быть symlink: {profiles_dir}")
    if not profiles_dir.is_dir():
        raise MigrationError(f"profiles_dir не существует или не каталог: {profiles_dir}")
    found: list[str] = []
    errors: dict[str, str] = {}
    stack: list[Path] = [profiles_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(Path(current).iterdir(), key=lambda item: item.name)
        except OSError as ex:
            raise MigrationError(f"не удалось прочитать {current}: {ex}") from ex
        for entry in entries:
            relative = entry.relative_to(profiles_dir)
            if any(part in _RESERVED_DIRS for part in relative.parts):
                continue
            if entry.is_symlink():
                _record_symlink(entry, relative, profiles_dir, errors)
                continue
            if entry.is_dir():
                stack.append(entry)
                continue
            if entry.name != PROFILE_FILENAME or not entry.is_file():
                continue
            parent = entry.parent.relative_to(profiles_dir)
            if not parent.parts:
                continue
            found.append(parent.as_posix())
    return tuple(sorted(found)), errors


def _record_symlink(
    entry: Path,
    relative: Path,
    profiles_dir: Path,
    errors: dict[str, str],
) -> None:
    """Record a symlinked profile directory or ``profile.yaml`` as an error."""
    if entry.name == PROFILE_FILENAME:
        parent = entry.parent.relative_to(profiles_dir)
        if not parent.parts:
            return
        errors.setdefault(parent.as_posix(), f"{PROFILE_FILENAME} не может быть symlink: {entry}")
        return
    if entry.is_dir() and len(relative.parts) <= 2:
        errors.setdefault(relative.as_posix(), f"каталог профиля не может быть symlink: {entry}")


def _parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Миграция legacy-профилей в пару «поставщик + recipe-only профиль». "
            "Без --apply ничего не пишет."
        ),
    )
    parser.add_argument("--data-dir", help="каталог данных, например /app/app_data")
    parser.add_argument(
        "--profiles-dir",
        help="каталог профилей; по умолчанию <data-dir>/profiles",
    )
    parser.add_argument(
        "--sources-dir",
        help="каталог источников; по умолчанию <data-dir>/sources",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="записать план; без флага выполняется только dry-run",
    )
    parser.add_argument(
        "--profile",
        action="append",
        help="точный id профиля; можно повторять",
    )
    parser.add_argument("--target", type=int, help="переопределить target поставщика")
    parser.add_argument(
        "--refill-at",
        type=int,
        help="переопределить refill_at поставщика",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the migration CLI and return a process exit code."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as ex:
        return 0 if ex.code is None else int(ex.code)
    try:
        report = migrate_profiles_to_suppliers(
            data_dir=args.data_dir,
            profiles_dir=args.profiles_dir,
            sources_dir=args.sources_dir,
            apply=bool(args.apply),
            profile_ids=tuple(args.profile) if args.profile else None,
            target=args.target,
            refill_at=args.refill_at,
        )
    except MigrationError as ex:
        print(f"миграция не запущена: {ex}", file=sys.stderr)
        return 2
    _print_report(report)
    return report.exit_code


def _print_report(report: MigrationReport) -> None:
    """Print every profile result and error to stdout/stderr."""
    for result in report.results:
        if result.errors:
            print(f"{result.profile_id}: ошибка", file=sys.stderr)
            for error in result.errors:
                print(f"  - {error}", file=sys.stderr)
            continue
        if result.status == "skipped":
            print(f"{result.profile_id}: уже мигрирован, пропущен")
            continue
        changes = ", ".join(
            f"{action.change} {action.kind} {Path(action.target).name}" for action in result.actions
        )
        print(f"{result.profile_id}: {result.status} {result.method} → {changes}")
    if report.ok:
        print(
            "миграция: ошибок нет" if report.apply else "dry-run: план валиден, ничего не записано"
        )


if __name__ == "__main__":
    raise SystemExit(main())
