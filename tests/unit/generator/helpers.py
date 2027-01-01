"""Fixture profiles and fake ports for generator tests."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any

import yaml

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.db.profile_text import (
    add_topic,
    upsert_check,
    upsert_prompt,
    upsert_text_settings,
)
from content_factory.db.profiles import get_registry_profile
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.server import ServerConnection, ServerInfo
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.generator.profiles import _Profile, load_profile
from content_factory.services.profiles.registry import index_profile

_LEGACY_KWARGS = frozenset({"production", "generator", "engine_profile", "content_id"})


def _reject_legacy_kwargs(values: dict[str, Any]) -> None:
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


def make_profile(
    root: Path,
    name: str = "dating/profile_2",
    *,
    profile_type: str = "shorts",
    method: str = "generation",
    pipeline: list[str] | None = None,
    variants: dict[str, Any] | None = None,
    recipe: dict[str, Any] | None = None,
    looks: int = 3,
    width: int = 512,
    height: int = 896,
    renderer: str = "default",
    audio: bool = True,
    audio_dir: str | None = None,
    block2_y: bool = True,
    frames_jitter: int = 11,
    hug_text: bool | str = False,
    max_text_width: float | str | None = None,
    checks: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Create a small recipe-only generation profile under *root*."""
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "prompt_template.txt").write_text(
        "A {age}-year-old woman, {age_text}, {hair_color_text}, {pose_text}. "
        "Shot in {day|evening} light.",
        encoding="utf-8",
    )
    (directory / "text_prompt.txt").write_text("Сгенерируй текст карточки.", encoding="utf-8")
    (directory / "negative_prompt.txt").write_text("blurry, low quality", encoding="utf-8")
    (directory / "looks.yaml").write_text(
        yaml.safe_dump(
            {
                "looks": [
                    {
                        "id": f"c{index:02d}",
                        "age": 25 + index,
                        "hair_color_text": "dark brown",
                        "pose_text": "standing still",
                    }
                    for index in range(1, looks + 1)
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    data: dict[str, Any] = {
        "profile_type": profile_type,
        "method": method,
        "pipeline": pipeline or ["generation", "text", "assembly"],
        "count": 20,
        "width": width,
        "height": height,
        "frames": 119,
        "frames_jitter": frames_jitter,
        "fps": 24,
        "gpu": "L40S",
        "image": "ghcr.io/slaid099/video-gen-2:ltx-2.5",
        "max_cost": 1.0,
        "font": "arialbd.ttf",
        "renderer": renderer,
        "audio": audio,
        "niche": "dating",
        "language": "ru",
        "size": 0.06,
        "block1_y": 0.62,
        "gap": 0.05,
        "text_bg_color": "#FFF1DC",
        "text_color": "#3B2A20",
        "text_bg_alpha": 215,
        "recipe": recipe
        if recipe is not None
        else {
            "variants": variants
            if variants is not None
            else _default_variants(profile_type, method)
        },
        # A profile without an explicit delivery block is `none`; generator
        # fixtures keep the old generated stock semantics.
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "profile-titles-model",
                "rules": "- Describe only what is visible in the frames.",
            }
        },
    }
    if block2_y:
        data["block2_y"] = 0.78
        data["block2_bg"] = "#A9552F"
        data["block2_text"] = "#FFF8EF"
        data["block2_alpha"] = 240
    if hug_text:
        data["hug_text"] = hug_text
    if max_text_width is not None:
        data["max_text_width"] = max_text_width
    if audio_dir is not None:
        data["audio_dir"] = audio_dir
    if checks is not None:
        data["checks"] = checks
    if extra:
        _reject_legacy_kwargs(extra)
        data.update(extra)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True), encoding="utf-8"
    )
    if audio:
        folder = directory / (audio_dir or "audio")
        folder.mkdir(parents=True)
        (folder / "neutral_1.mp3").write_bytes(b"music")
    fonts = root / "_shared" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    (fonts / "arialbd.ttf").write_bytes(b"font")
    _index_when_profiles_root(root, name)
    return directory


def resolve_text_profile_id(data_dir: Path, profile_name: str) -> str:
    """Return the profile id under which the text tables are seeded."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        row = get_registry_profile(connection, profile_name)
        if row is None:
            return profile_name
        return row.canonical_id or row.profile_id
    finally:
        connection.close()


def seed_text_profile(
    data_dir: Path,
    profile_name: str = "dating/profile_2",
    *,
    cards: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (
        ("main", "Сгенерируй текст карточки."),
    ),
    checks: list[ProfileCheck] | tuple[ProfileCheck, ...] = (),
    topics: list[str] | tuple[str, ...] = (),
    settings: dict[str, Any] | None = None,
) -> str:
    """Seed prompt cards, checks, topics and settings for one profile."""
    profile_id = resolve_text_profile_id(data_dir, profile_name)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for position, (card_id, body) in enumerate(cards):
            upsert_prompt(
                connection,
                profile_id,
                "text",
                card_id,
                body,
                position=position,
            )
        for position, check in enumerate(checks):
            upsert_check(connection, profile_id, check, position=position)
        for topic in topics:
            add_topic(connection, profile_id, topic)
        if settings is not None:
            upsert_text_settings(connection, profile_id, **settings)
        return profile_id
    finally:
        connection.close()


def _index_when_profiles_root(root: Path, name: str) -> None:
    """Index a fixture profile when *root* is the runtime profiles directory.

    Generator-only fixtures pass an arbitrary root that is not the runtime
    layout; indexing those would make the helper reach outside its sandbox.
    """
    if root.name != PROFILES_DIR:
        return
    with suppress(ProfileError):
        index_profile(root.parent, name)


def fixture_profile(root: Path, **kwargs: Any) -> _Profile:
    """Create and load a fixture profile."""
    name = kwargs.pop("name", "dating/profile_2")
    make_profile(root, name, **kwargs)
    return load_profile(name, root)


def make_typed_profile(
    root: Path,
    name: str = "dating/profile_2",
    *,
    profile_type: str = "shorts",
    method: str = "generation",
    pipeline: list[str] | None = None,
    **kwargs: Any,
) -> Path:
    """Create a profile with an explicit type, method, pipeline and recipe."""
    return make_profile(
        root,
        name,
        profile_type=profile_type,
        method=method,
        pipeline=pipeline,
        **kwargs,
    )


def make_uniq_profile(
    root: Path,
    name: str = "uniq/shorts_ru",
    *,
    pipeline: list[str] | None = None,
    text: bool = False,
    checks: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Create a minimal uniqueization profile and its optional text asset."""
    directory = root / name
    directory.mkdir(parents=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": pipeline
        or (["generation", "text", "assembly"] if text else ["generation", "assembly"]),
        "language": "ru",
        "niche": "dating",
        "recipe": {"variants": _default_variants("shorts", "uniqueization")},
    }
    if text:
        (directory / "text_prompt.txt").write_text("Сгенерируй текст карточки.", encoding="utf-8")
        data["font"] = "arialbd.ttf"
        fonts = root / "_shared" / "fonts"
        fonts.mkdir(parents=True, exist_ok=True)
        (fonts / "arialbd.ttf").write_bytes(b"font")
    if checks is not None:
        data["checks"] = checks
    if extra:
        _reject_legacy_kwargs(extra)
        data.update(extra)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    _index_when_profiles_root(root, name)
    return directory


def make_programmatic_profile(
    root: Path,
    name: str = "script/shorts_ru",
    *,
    profile_type: str = "shorts",
    pipeline: list[str] | None = None,
    **kwargs: Any,
) -> Path:
    """Create a programmatic profile with its recipe plan."""
    if profile_type == "posts":
        default_pipeline = ["generation", "text", "assembly"]
    else:
        default_pipeline = ["generation", "assembly"]
    return make_profile(
        root,
        name,
        profile_type=profile_type,
        method="programmatic",
        pipeline=pipeline or default_pipeline,
        **kwargs,
    )


class FakeSession:
    """Server session that records open and destroy calls."""

    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.opened = 0
        self.destroyed = 0
        self.connection = ServerConnection(
            contract_id="42",
            ip="127.0.0.1",
            port=8188,
            gpu="L40S",
            image="image",
        )

    def open(self) -> ServerInfo:
        """Record the rent and return a ready server."""
        self.events.append("open")
        self.opened += 1
        return ServerInfo(connection=self.connection, cost_per_hour=0.5)

    def destroy(self) -> None:
        """Record the verified teardown."""
        self.events.append("destroy")
        self.destroyed += 1
