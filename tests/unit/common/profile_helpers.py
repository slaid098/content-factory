"""Shared builders for profile API, delivery and preview tests."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from content_factory.config.settings import get_settings
from content_factory.constants import (
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    language_label,
)
from content_factory.db.connection import connect
from content_factory.db.profiles import (
    insert_language,
    insert_theme_if_missing,
    update_language_target,
)
from content_factory.db.steps import upsert_settings
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.registry import LanguageEntry
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings
from content_factory.services.profiles.registry import index_profile
from content_factory.services.stock.layout import photo_sidecar

_FINISHED = datetime(2026, 5, 1, 12, 30, tzinfo=UTC)
_STARTED = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

_LEGACY_KWARGS = frozenset({"production", "generator", "engine_profile", "content_id"})


def _reject_legacy_kwargs(values: Mapping[str, Any]) -> None:
    """Reject legacy profile kwargs instead of writing them into the YAML."""
    found = sorted(_LEGACY_KWARGS.intersection(values))
    if found:
        raise TypeError(f"legacy-параметры не поддерживаются: {', '.join(found)}")


def _default_variants(profile_type: str, method: str) -> dict[str, Any]:
    """Return a minimal recipe variant plan for one profile type and method."""
    if method == "uniqueization":
        return {
            "main": {
                "type": "video",
                "steps": [
                    {"id": "uniq", "cube": "uniq"},
                    {"id": "uniq_qc", "cube": "uniq_qc"},
                ],
            }
        }
    if profile_type == "posts":
        return {
            "main": {
                "type": "photo",
                "steps": [
                    {"id": "card", "cube": "background"},
                    {"id": "image", "cube": "check", "config": {"kind": "image"}},
                ],
            }
        }
    if method == "programmatic":
        return {
            "main": {
                "type": "video",
                "steps": [
                    {"id": "script", "cube": "procedural_video"},
                    {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
                ],
            }
        }
    return {
        "main": {
            "type": "video",
            "steps": [
                {"id": "vast", "cube": "claim", "config": {"supplier": "feed"}},
                {"id": "clef", "cube": "clef"},
                {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
            ],
        }
    }


def _ensure_audio(directory: Path, data: Mapping[str, Any]) -> None:
    """Create one music track when the fixture opts into profile audio."""
    if data.get("audio") is not True:
        return
    folder = directory / str(data.get("audio_dir") or "audio")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "neutral_1.mp3").write_bytes(b"music")


def add_profile(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    checks: list[dict[str, Any]] | None = None,
    **values: Any,
) -> Path:
    """Create a recipe-only ``profiles/<category>/<name>/profile.yaml``."""
    _reject_legacy_kwargs(values)
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    profile_type = str(values.get("profile_type") or "shorts")
    method = str(values.get("method") or "generation")
    data: dict[str, Any] = {
        "profile_type": profile_type,
        "method": method,
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "niche": category,
        # A profile without an explicit delivery block is `none`; most test
        # profiles exercise generated stock, so they opt in by default.
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "profile-titles-model",
                "rules": "- Describe only what is visible in the frames.",
            }
        },
        "recipe": {"variants": _default_variants(profile_type, method)},
    }
    if method != "uniqueization":
        data["width"] = 544
        data["height"] = 960
        data["audio"] = True
    if checks is not None:
        data["checks"] = checks
    data.update(values)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    _ensure_audio(directory, data)
    _index(data_dir, category, name)
    return directory


def add_recipe_profile(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    profile_type: str = "shorts",
    method: str = "generation",
    pipeline: list[str] | None = None,
    variants: dict[str, Any] | None = None,
    recipe: dict[str, Any] | None = None,
    checks: list[dict[str, Any]] | None = None,
    values: dict[str, Any] | None = None,
) -> Path:
    """Create a recipe-only profile with ``recipe.variants`` and no production."""
    if values is not None:
        _reject_legacy_kwargs(values)
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "profile_type": profile_type,
        "method": method,
        "pipeline": pipeline or ["generation", "assembly"],
        "language": "ru",
        "niche": category,
        "recipe": recipe
        if recipe is not None
        else {
            "variants": variants
            if variants is not None
            else {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "llm_step", "cube": "llm"},
                        {"id": "local_step", "cube": "prompts"},
                    ],
                }
            }
        },
    }
    if checks is not None:
        data["checks"] = checks
    if values is not None:
        data.update(values)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    _ensure_audio(directory, data)
    index_profile(data_dir, f"{category}/{name}")
    return directory


def make_typed_profile(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    profile_type: str = "shorts",
    method: str = "generation",
    pipeline: list[str] | None = None,
    **values: Any,
) -> Path:
    """Create a profile with an explicit type, method, pipeline and recipe."""
    return add_profile(
        data_dir,
        category,
        name,
        profile_type=profile_type,
        method=method,
        pipeline=pipeline or ["generation", "text", "assembly"],
        **values,
    )


def make_uniq_profile(
    data_dir: Path,
    category: str = "uniq",
    name: str = "shorts_ru",
    *,
    pipeline: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
    **values: Any,
) -> Path:
    """Create a minimal uniqueization profile with a recipe plan."""
    _reject_legacy_kwargs(values)
    return add_profile(
        data_dir,
        category,
        name,
        profile_type="shorts",
        method="uniqueization",
        pipeline=pipeline or ["generation", "assembly"],
        checks=checks,
        **values,
    )


def make_programmatic_profile(
    data_dir: Path,
    category: str = "script",
    name: str = "shorts_ru",
    *,
    profile_type: str = "shorts",
    pipeline: list[str] | None = None,
    **values: Any,
) -> Path:
    """Create a programmatic profile with its recipe plan."""
    _reject_legacy_kwargs(values)
    if profile_type == "posts":
        default_pipeline = ["generation", "text", "assembly"]
    else:
        default_pipeline = ["generation", "assembly"]
    return add_profile(
        data_dir,
        category,
        name,
        profile_type=profile_type,
        method="programmatic",
        pipeline=pipeline or default_pipeline,
        **values,
    )


def _index(data_dir: Path, category: str, name: str) -> None:
    """Index a fixture profile, tolerating deliberately invalid YAML."""
    with suppress(ProfileError):
        index_profile(data_dir, f"{category}/{name}")


def seed_catalog(
    data_dir: Path,
    *,
    themes: tuple[str, ...] = ("auto", "dating", "psychology", "script"),
    languages: tuple[str, ...] = ("de", "en", "kaz", "ru"),
    targets: dict[str, int] | None = None,
) -> None:
    """Add fixture themes and languages before a profile creation test."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for theme in themes:
            insert_theme_if_missing(connection, theme, theme)
        for code in languages:
            target = (targets or {}).get(code, 0)
            insert_language(
                connection,
                LanguageEntry(code=code, title=language_label(code), stock_target=target),
            )
            update_language_target(connection, code, target)
        connection.commit()
    finally:
        connection.close()
    # ``connect`` reads settings, so a fixture that seeds before the test
    # sets its environment must not leave the first settings cached.
    get_settings.cache_clear()


def add_profile_video(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    niche: str | None = None,
    language: str = "ru",
    filename: str | None = None,
    data: bytes = b"video",
    mtime: float | None = None,
) -> Path:
    """Create one generated mp4 named after its profile slug."""
    directory = data_dir / CONTENT_DIR / (niche or category) / language
    path = directory / (filename or f"{category}_{name}_run_001.mp4")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def add_profile_photo(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    niche: str | None = None,
    language: str = "ru",
    filename: str | None = None,
    data: bytes = b"\xff\xd8photo",
    mtime: float | None = None,
    sidecar: bool = True,
) -> Path:
    """Create one generated photo post named after its profile slug.

    A readable text sidecar is written by default, because the stock index
    counts only photos whose sidecar can be read.
    """
    directory = data_dir / CONTENT_DIR / (niche or category) / language
    path = directory / (filename or f"{category}_{name}_run_001.jpg")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if sidecar:
        photo_sidecar(path).write_text(json.dumps({"text": "текст поста"}), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def write_run_report(
    output_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    language: str = "ru",
    run_id: str = "run-1",
    started_at: datetime = _STARTED,
    finished_at: datetime | None = _FINISHED,
    status: str = "done",
    items: list[dict[str, Any]] | None = None,
    generated: int = 0,
    failed: int = 0,
) -> Path:
    """Write one generator ``run.json`` under ``<output>/<lang>/<slug>/<run>``."""
    directory = output_dir / language / f"{category}_{name}" / run_id
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "run_id": run_id,
        "started_at": started_at.isoformat(),
        "finished_at": None if finished_at is None else finished_at.isoformat(),
        "status": status,
        "profiles": [f"{category}/{name}"],
        "count": len(items or ()),
        "items": items or [],
        "totals": {"generated": generated, "failed": failed, "bytes": 0},
    }
    path = directory / "run.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def set_profile_step(
    data_dir: Path,
    profile_id: str,
    *,
    step: str | StepName = StepName.GENERATION,
    mode: StepMode = StepMode.AUTO,
    target: int = 20,
    refill_at: int = 2,
) -> None:
    """Persist one step settings row in the operational database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=step,
                mode=mode,
                target=target,
                refill_at=refill_at,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _STARTED.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()
