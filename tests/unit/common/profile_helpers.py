"""Shared builders for profile API, delivery and preview tests."""

from __future__ import annotations

import json
import os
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


def add_profile(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    checks: list[dict[str, Any]] | None = None,
    **values: Any,
) -> Path:
    """Create a recipe-only ``profiles/<category>/<name>/profile.yaml``.

    A legacy ``production`` argument is accepted for older fixtures: only its
    content type is kept and translated into a one-step cube recipe.
    """
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    legacy_production = values.pop("production", None)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "niche": category,
        "width": 544,
        "height": 960,
        "audio": True,
        # A profile without an explicit delivery block is `none`; most test
        # profiles exercise generated stock, so they opt in by default.
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "profile-titles-model",
                "rules": "- Describe only what is visible in the frames.",
            }
        },
    }
    if checks is not None:
        data["checks"] = checks
    data.update(values)
    content_type = "photo" if data.get("profile_type") == "posts" else "video"
    if legacy_production:
        first = legacy_production[0]
        if isinstance(first, dict) and first.get("type") in {"photo", "video"}:
            content_type = str(first["type"])
    data.setdefault(
        "recipe",
        {
            "variants": {
                "main": {
                    "type": content_type,
                    "steps": [{"id": "llm_step", "cube": "llm"}],
                }
            }
        },
    )
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    _index(data_dir, category, name)
    return directory


def add_recipe_profile(
    data_dir: Path,
    category: str = "dating",
    name: str = "profile_1",
    *,
    variants: dict[str, Any] | None = None,
    checks: list[dict[str, Any]] | None = None,
    values: dict[str, Any] | None = None,
) -> Path:
    """Create a recipe-only profile with ``recipe.variants`` and no production."""
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "language": "ru",
        "niche": category,
        "recipe": {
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
    production: list[dict[str, Any]] | None = None,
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
        production=production
        if production is not None
        else [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        **values,
    )


def make_uniq_profile(
    data_dir: Path,
    category: str = "uniq",
    name: str = "shorts_ru",
    *,
    pipeline: list[str] | None = None,
    engine_profile: str = "uniq/segment-speed-v1",
    checks: list[dict[str, Any]] | None = None,
    **values: Any,
) -> Path:
    """Create a minimal uniqueization profile without generator fields."""
    directory = data_dir / PROFILES_DIR / category / name
    directory.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": pipeline or ["uniq", "qc", "assembly"],
        "language": "ru",
        "niche": category,
        "engine_profile": engine_profile,
        "content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.5},
    }
    if checks is not None:
        data["checks"] = checks
    data.update(values)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    _index(data_dir, category, name)
    return directory


def make_programmatic_profile(
    data_dir: Path,
    category: str = "script",
    name: str = "shorts_ru",
    *,
    profile_type: str = "shorts",
    pipeline: list[str] | None = None,
    production: list[dict[str, Any]] | None = None,
    **values: Any,
) -> Path:
    """Create a programmatic profile with its producer recipe."""
    if profile_type == "posts":
        default_pipeline = ["generation", "text", "assembly"]
        default_production = [{"producer": "card", "type": "photo", "qa": ["image"]}]
    else:
        default_pipeline = ["generation", "assembly"]
        default_production = [{"producer": "script", "type": "video", "qa": ["mp4"]}]
    return add_profile(
        data_dir,
        category,
        name,
        profile_type=profile_type,
        method="programmatic",
        pipeline=pipeline or default_pipeline,
        production=production or default_production,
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
    mode: StepMode = StepMode.AUTO,
    target: int = 20,
    refill_at: int = 2,
) -> None:
    """Persist one generation step settings row in the operational database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=StepName.GENERATION,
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
