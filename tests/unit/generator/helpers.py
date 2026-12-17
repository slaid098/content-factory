"""Fixture profiles and fake ports for generator tests."""

from __future__ import annotations

import json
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

SHARED_WORKFLOW: dict[str, Any] = {
    "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "ltx.safetensors"}},
    "5": {
        "class_type": "EmptyLTXVLatentVideo",
        "inputs": {"width": 1, "height": 1, "length": 1, "batch_size": 1},
    },
    "6": {
        "class_type": "LTXVEmptyLatentAudio",
        "inputs": {"frames_number": 1, "frame_rate": 1, "batch_size": 1},
    },
    "8": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "9": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "10": {
        "class_type": "LTXVConditioning",
        "inputs": {"frame_rate": 1, "positive": ["8", 0], "negative": ["9", 0]},
    },
    "11": {
        "class_type": "KSampler",
        "inputs": {"seed": 0, "steps": 6, "cfg": 1, "sampler_name": "euler"},
    },
    "15": {
        "class_type": "VHS_VideoCombine",
        "inputs": {"frame_rate": 1, "filename_prefix": "speech", "save_metadata": True},
    },
}


def make_profile(
    root: Path,
    name: str = "dating/profile_2",
    *,
    profile_type: str = "shorts",
    method: str = "generation",
    pipeline: list[str] | None = None,
    production: list[dict[str, Any]] | None = None,
    looks: int = 3,
    width: int = 512,
    height: int = 896,
    renderer: str = "default",
    audio: bool = True,
    audio_dir: str | None = None,
    workflow: bool = False,
    block2_y: bool = True,
    frames_jitter: int = 11,
    hug_text: bool | str = False,
    max_text_width: float | str | None = None,
    checks: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Create a small generation profile under *root* and return its directory."""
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
        "production": production
        if production is not None
        else [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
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
    if workflow:
        (directory / "workflow.json").write_text(json.dumps(SHARED_WORKFLOW), encoding="utf-8")
    else:
        shared = root / "_shared" / "workflows"
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "video_gen_workflow.json").write_text(
            json.dumps(SHARED_WORKFLOW), encoding="utf-8"
        )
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
    production: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> Path:
    """Create a profile with an explicit type, method, pipeline and recipe."""
    return make_profile(
        root,
        name,
        profile_type=profile_type,
        method=method,
        pipeline=pipeline,
        production=production,
        **kwargs,
    )


def make_uniq_profile(
    root: Path,
    name: str = "uniq/shorts_ru",
    *,
    pipeline: list[str] | None = None,
    text: bool = False,
    engine_profile: str = "uniq/segment-speed-v1",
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
        or (["uniq", "qc", "text", "assembly"] if text else ["uniq", "qc", "assembly"]),
        "language": "ru",
        "niche": "dating",
        "engine_profile": engine_profile,
        "content_id": {"max_similarity": 0.5, "max_copy_similarity": 0.5},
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
    production: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> Path:
    """Create a programmatic profile with its producer recipe."""
    if profile_type == "posts":
        default_pipeline = ["generation", "text", "assembly"]
        default_production = [{"producer": "card", "type": "photo", "qa": ["image"]}]
    else:
        default_pipeline = ["generation", "assembly"]
        default_production = [{"producer": "script", "type": "video", "qa": ["mp4"]}]
    return make_profile(
        root,
        name,
        profile_type=profile_type,
        method="programmatic",
        pipeline=pipeline or default_pipeline,
        production=production or default_production,
        **kwargs,
    )


OVERLAY_GRAPH: dict[str, Any] = {
    "5": {
        "class_type": "EmptyLTXVLatentVideo",
        "inputs": {"width": 1, "height": 1, "length": 1, "batch_size": 1},
    },
    "8": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "9": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "10": {
        "class_type": "LTXVConditioning",
        "inputs": {"frame_rate": 1, "positive": ["8", 0], "negative": ["9", 0]},
    },
    "11": {
        "class_type": "KSampler",
        "inputs": {"seed": 0, "steps": 6, "cfg": 1, "sampler_name": "euler"},
    },
    "15": {
        "class_type": "VHS_VideoCombine",
        "inputs": {"frame_rate": 1, "filename_prefix": "overlay", "save_metadata": True},
    },
}


def overlay_prompts(count: int = 10) -> list[str]:
    """Return valid, distinct overlay prompts for fixtures."""
    return [
        f"Dense unique particle field number {index:02d} covering the frame "
        "on pure black background, slow motion, no camera movement, no people, no text"
        for index in range(1, count + 1)
    ]


def make_overlay_profile(
    root: Path,
    name: str = "overlay/profile_1",
    *,
    count: int = 10,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Create a minimal overlay profile and the shared overlay graph."""
    directory = root / name
    directory.mkdir(parents=True)
    prompts = overlay_prompts(count)
    (directory / "backgrounds.txt").write_text("\n".join(prompts) + "\n", encoding="utf-8")
    (directory / "video_prompt.txt").write_text("{background}\n", encoding="utf-8")
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "production": [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        "count": count,
        "width": 384,
        "height": 672,
        "frames": 89,
        "frames_jitter": 0,
        "fps": 18,
        "gpu": "L40S",
        "image": "ghcr.io/slaid099/video-gen-2:ltx-2.5",
        "max_cost": 1.0,
    }
    if extra:
        data.update(extra)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    shared = root / "_shared" / "workflows"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "workflow-overlay.json").write_text(
        json.dumps(OVERLAY_GRAPH),
        encoding="utf-8",
    )
    return directory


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
