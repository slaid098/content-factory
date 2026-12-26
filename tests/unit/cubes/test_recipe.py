"""Cube recipe variants: loading, markers, validation and dry-run plan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import make_profile

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import CubePassport, WorkType
from content_factory.schemas.cubes.recipe import PlannedStep, RecipePlan, RecipeStep, RecipeVariant
from content_factory.services.cubes import CubeRegistry, register
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.generator.profiles import load_profile


class _FakeCube:
    """Cube whose run always fails so dry-run tests prove it is never called."""

    def __init__(self, name: str, work_type: WorkType = WorkType.LOCAL) -> None:
        self._passport = CubePassport(name=name, work_type=work_type, description="fake")
        self.run_calls = 0

    @property
    def passport(self) -> CubePassport:
        """Return the fake passport."""
        return self._passport

    def run(self, items: Any, config: Any, *, context: Any) -> Any:
        """Record an unexpected execution and stop."""
        self.run_calls += 1
        raise AssertionError("Cube.run must not be called by recipe loading or dry run")


def _registry(**work_types: str) -> CubeRegistry:
    """Build a local registry with cubes named after the keyword arguments."""
    return CubeRegistry(
        {
            name: (lambda name=name, kind=kind: _FakeCube(name, WorkType(kind)))
            for name, kind in work_types.items()
        }
    )


def _data(
    steps: list[dict[str, Any]] | None = None,
    *,
    variant_type: str = "video",
) -> dict[str, Any]:
    """Return a profile mapping with one recipe variant."""
    return {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "language": "ru",
        "niche": "dating",
        "recipe": {
            "variants": {
                "main": {
                    "type": variant_type,
                    "steps": steps if steps is not None else [{"id": "first", "cube": "llm"}],
                }
            }
        },
    }


def test_read_variants_returns_empty_without_recipe() -> None:
    assert read_variants({}, Path("/tmp")) == ()
    assert read_variants({"recipe": {}}, Path("/tmp")) == ()


def test_read_variants_keeps_variant_and_step_order_and_defaults(tmp_path: Path) -> None:
    data = {
        "recipe": {
            "variants": {
                "second": {
                    "type": "video",
                    "steps": [
                        {"id": "gen", "cube": "generate"},
                        {"id": "post", "cube": "local"},
                    ],
                },
                "first": {
                    "type": "photo",
                    "steps": [{"id": "gen", "cube": "generate"}],
                },
            }
        }
    }

    variants = read_variants(data, tmp_path, cubes=_registry(generate="generate", local="local"))

    assert variants == (
        RecipeVariant(
            id="second",
            type=ContentType.VIDEO,
            steps=(
                RecipeStep(id="gen", cube="generate", inputs={}, config={}),
                RecipeStep(id="post", cube="local", inputs={}, config={}),
            ),
        ),
        RecipeVariant(
            id="first",
            type=ContentType.PHOTO,
            steps=(RecipeStep(id="gen", cube="generate", inputs={}, config={}),),
        ),
    )


@pytest.mark.parametrize(
    "recipe",
    [None, "video", [], {"variants": {}}, {"variants": []}, {"variants": "x"}],
)
def test_read_variants_rejects_broken_recipe_or_variants(tmp_path: Path, recipe: object) -> None:
    with pytest.raises(ProfileError, match="recipe|variants"):
        read_variants({"recipe": recipe}, tmp_path, cubes=_registry(llm="local"))


@pytest.mark.parametrize(
    "variant",
    [
        None,
        [],
        {},
        {"type": "video"},
        {"type": "video", "steps": []},
        {"type": "video", "steps": "gen"},
        {"type": "video", "steps": [None]},
        {"type": "audio", "steps": [{"id": "gen", "cube": "llm"}]},
        {"type": "Video", "steps": [{"id": "gen", "cube": "llm"}]},
        {"type": "video", "steps": [{"id": "gen", "cube": "llm"}], "extra": 1},
        {"type": "video", "steps": [{"id": "gen", "cube": "llm", "extra": 1}]},
        {"type": "video", "steps": [{"id": "", "cube": "llm"}]},
        {"type": "video", "steps": [{"id": "bad/id", "cube": "llm"}]},
        {"type": "video", "steps": [{"id": "gen", "cube": "bad cube"}]},
        {
            "type": "video",
            "steps": [
                {"id": "gen", "cube": "llm"},
                {"id": "gen", "cube": "llm"},
            ],
        },
        {"type": "video", "steps": [{"id": "gen", "cube": "llm", "inputs": []}]},
        {"type": "video", "steps": [{"id": "gen", "cube": "llm", "config": []}]},
    ],
)
def test_read_variants_rejects_broken_variant_or_step(
    tmp_path: Path,
    variant: object,
) -> None:
    data = {"recipe": {"variants": {"main": variant}}}

    with pytest.raises(ProfileError, match="вариант|шаг"):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))


@pytest.mark.parametrize("variant_id", ["", "Bad", "a/b", "a.b", "..", "a b", "-bad"])
def test_read_variants_rejects_unsafe_variant_id(tmp_path: Path, variant_id: str) -> None:
    data = {
        "recipe": {
            "variants": {variant_id: {"type": "video", "steps": [{"id": "gen", "cube": "llm"}]}}
        }
    }

    with pytest.raises(ProfileError, match="id"):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))


def test_read_variants_rejects_unknown_cube_and_production_mix(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="кубик"):
        read_variants(_data(), tmp_path, cubes=_registry(other="local"))

    data = _data()
    data["production"] = [{"producer": "vast"}]
    with pytest.raises(ProfileError, match="production"):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))


def test_read_variants_rejects_work_type_conflict_between_variants(tmp_path: Path) -> None:
    data = {
        "recipe": {
            "variants": {
                "one": {"type": "video", "steps": [{"id": "gen", "cube": "generate"}]},
                "two": {"type": "photo", "steps": [{"id": "gen", "cube": "local"}]},
            }
        }
    }

    with pytest.raises(ProfileError, match="work_type"):
        read_variants(data, tmp_path, cubes=_registry(generate="generate", local="local"))


def test_read_variants_resolves_file_markers_recursively(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "base.json").write_text(
        json.dumps(
            {"prompt": {"$file": "config/prompt.json"}, "items": [{"$file": "scalar.json"}]}
        ),
        encoding="utf-8",
    )
    (tmp_path / "config" / "prompt.json").write_text(json.dumps("hello"), encoding="utf-8")
    (tmp_path / "scalar.json").write_text(json.dumps([1, 2]), encoding="utf-8")
    data = _data(
        [
            {
                "id": "gen",
                "cube": "llm",
                "inputs": {"nested": [{"$file": "config/base.json"}]},
                "config": {"$other": "kept"},
            }
        ]
    )

    variants = read_variants(data, tmp_path, cubes=_registry(llm="local"))

    step = variants[0].steps[0]
    assert step.inputs == {"nested": [{"prompt": "hello", "items": [[1, 2]]}]}
    assert step.config == {"$other": "kept"}


@pytest.mark.parametrize(
    ("prepare", "message"),
    [
        (lambda root: {"$file": "/etc/passwd"}, "абсолютн"),
        (lambda root: {"$file": "../outside.json"}, r"\.\."),
        (lambda root: {"$file": "missing.json"}, "не найден"),
        (lambda root: {"$file": "folder"}, "каталог"),
        (lambda root: {"$file": "broken.json"}, "JSON"),
        (lambda root: {"$file": ""}, "пуст"),
        (lambda root: {"$file": "cycle_a.json"}, "цикл"),
        (lambda root: {"$file": "bad.json", "extra": 1}, "ровно один"),
    ],
)
def test_read_variants_rejects_unsafe_file_markers(
    tmp_path: Path,
    prepare: Any,
    message: str,
) -> None:
    (tmp_path / "folder").mkdir()
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "cycle_a.json").write_text(
        json.dumps({"next": {"$file": "cycle_b.json"}}),
        encoding="utf-8",
    )
    (tmp_path / "cycle_b.json").write_text(
        json.dumps({"next": {"$file": "cycle_a.json"}}),
        encoding="utf-8",
    )
    (tmp_path / "bad.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    data = _data([{"id": "gen", "cube": "llm", "inputs": prepare(tmp_path)}])

    with pytest.raises(ProfileError, match=message):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))


def test_read_variants_rejects_non_utf8_file_and_symlink_escape(tmp_path: Path) -> None:
    (tmp_path / "raw.json").write_bytes(b"\xff\xfe")
    data = _data([{"id": "gen", "cube": "llm", "inputs": {"x": {"$file": "raw.json"}}}])
    with pytest.raises(ProfileError, match="UTF-8"):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))

    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"secret": True}), encoding="utf-8")
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / "link.json").symlink_to(outside)
    data = _data([{"id": "gen", "cube": "llm", "inputs": {"x": {"$file": "link.json"}}}])
    with pytest.raises(ProfileError, match="выходит"):
        read_variants(data, profile_dir, cubes=_registry(llm="local"))


def test_read_variants_validates_step_references(tmp_path: Path) -> None:
    steps = [
        {"id": "source", "cube": "source"},
        {
            "id": "render",
            "cube": "render",
            "inputs": {
                "video": {"$step": "source", "output": "clip"},
                "nested": [{"$step": "source"}],
            },
        },
    ]
    variants = read_variants(
        _data(steps), tmp_path, cubes=_registry(source="local", render="local")
    )

    assert variants[0].steps[1].inputs == {
        "video": {"$step": "source", "output": "clip"},
        "nested": [{"$step": "source"}],
    }


@pytest.mark.parametrize(
    "steps",
    [
        [{"id": "a", "cube": "llm", "inputs": {"x": {"$step": "a"}}}],
        [
            {"id": "a", "cube": "llm", "inputs": {"x": {"$step": "b"}}},
            {"id": "b", "cube": "llm"},
        ],
        [{"id": "a", "cube": "llm", "inputs": {"x": {"$step": "missing"}}}],
        [
            {"id": "a", "cube": "llm"},
            {"id": "b", "cube": "llm", "inputs": {"x": {"$step": "a", "output": ""}}},
        ],
        [
            {"id": "a", "cube": "llm"},
            {"id": "b", "cube": "llm", "config": {"x": {"$step": "a"}}},
        ],
        [
            {"id": "a", "cube": "llm"},
            {"id": "b", "cube": "llm", "inputs": {"x": {"$step": "a", "extra": 1}}},
        ],
    ],
)
def test_read_variants_rejects_invalid_step_references(
    tmp_path: Path,
    steps: list[dict[str, Any]],
) -> None:
    with pytest.raises(ProfileError, match=r"\$step|inputs|config"):
        read_variants(_data(steps), tmp_path, cubes=_registry(llm="local"))


def test_read_variants_rejects_step_of_another_variant(tmp_path: Path) -> None:
    data = {
        "recipe": {
            "variants": {
                "one": {
                    "type": "video",
                    "steps": [
                        {"id": "a", "cube": "llm"},
                        {"id": "b", "cube": "llm", "inputs": {"x": {"$step": "a"}}},
                    ],
                },
                "two": {
                    "type": "video",
                    "steps": [
                        {"id": "b", "cube": "llm", "inputs": {"x": {"$step": "a"}}},
                    ],
                },
            }
        }
    }

    with pytest.raises(ProfileError, match="другого варианта"):
        read_variants(data, tmp_path, cubes=_registry(llm="local"))


def test_plan_variants_builds_work_types_without_running_cubes(tmp_path: Path) -> None:
    data = _data(
        [
            {"id": "gen", "cube": "generate", "inputs": {"x": 1}, "config": {"n": 2}},
            {
                "id": "post",
                "cube": "local",
                "inputs": {"input": {"$step": "gen"}},
            },
        ]
    )
    registry = _registry(generate="generate", local="local")
    variants = read_variants(data, tmp_path, cubes=registry)

    plans = plan_variants(variants, cubes=registry)

    assert plans == (
        RecipePlan(
            variant_id="main",
            type=ContentType.VIDEO,
            steps=(
                PlannedStep(
                    id="gen",
                    cube="generate",
                    work_type=WorkType.GENERATE,
                    inputs={"x": 1},
                    config={"n": 2},
                ),
                PlannedStep(
                    id="post",
                    cube="local",
                    work_type=WorkType.LOCAL,
                    inputs={"input": {"$step": "gen"}},
                    config={},
                ),
            ),
        ),
    )
    assert all(
        cube.run_calls == 0 for cube in (registry.resolve("generate"), registry.resolve("local"))
    )


def test_plan_variants_rejects_unknown_cube() -> None:
    variant = RecipeVariant(
        id="main",
        type=ContentType.VIDEO,
        steps=(RecipeStep(id="gen", cube="missing"),),
    )

    with pytest.raises(ProfileError, match="кубик"):
        plan_variants((variant,), cubes=_registry(llm="local"))


def test_load_profile_reads_recipe_only_profile_without_legacy_assets(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    directory = root / "dating" / "profile_2"
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_type": "shorts",
                "method": "generation",
                "pipeline": ["generation", "assembly"],
                "language": "ru",
                "niche": "dating",
                "recipe": {
                    "variants": {
                        "clip": {
                            "type": "video",
                            "steps": [{"id": "gen", "cube": "prompts"}],
                        }
                    }
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    for name in (
        "prompt_template.txt",
        "text_prompt.txt",
        "negative_prompt.txt",
        "looks.yaml",
    ):
        (directory / name).unlink()
    (directory / "audio" / "neutral_1.mp3").unlink()
    register("prompts", lambda: _FakeCube("prompts", WorkType.LLM))

    profile = load_profile("dating/profile_2", root)

    assert profile.variants == (
        RecipeVariant(
            id="clip",
            type=ContentType.VIDEO,
            steps=(RecipeStep(id="gen", cube="prompts"),),
        ),
    )
    assert profile.recipe_variants == profile.variants
    assert profile.font is None
    assert profile.looks == ()
    assert profile.audio_tracks == ()
    assert profile.workflow == {}


def test_load_profile_rejects_production_and_variants_together(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    directory = make_profile(root)
    path = directory / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["production"] = [{"producer": "vast", "type": "video"}]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ProfileError, match="production"):
        load_profile("dating/profile_2", root)


def test_overlay_audio_music_mode_resolves_audio_dir_and_input_path(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    audio_dir = profile_dir / "audio"
    audio_dir.mkdir(parents=True)
    track = audio_dir / "track.mp3"
    track.write_bytes(b"mp3")
    data = _data(
        steps=[
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                },
            }
        ]
    )
    variants = read_variants(data, profile_dir)
    assert [variant.id for variant in variants] == ["main"]

    track.unlink()
    with pytest.raises(ProfileError, match="аудиодорожк"):
        read_variants(data, profile_dir)

    track.write_bytes(b"mp3")
    data_input = _data(
        steps=[
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4", "audio": "audio/track.mp3"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio_input": "audio",
                    "audio": {"mode": "music"},
                },
            }
        ]
    )
    variant = read_variants(data_input, profile_dir)[0]
    assert variant.steps[0].inputs["audio"] == str(track.resolve())


def _audio_track_profile(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a profile with one recipe variant carrying the given steps."""
    return _data(steps=steps)


def test_overlay_audio_tracks_resolve_from_the_audio_directory(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    audio_dir = profile_dir / "audio"
    audio_dir.mkdir(parents=True)
    names = [f"track_{index:02d}.mp3" for index in range(1, 10)]
    for name in names:
        (audio_dir / name).write_bytes(b"mp3")
    data = _audio_track_profile(
        [
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                    "audio_tracks": names,
                },
            }
        ]
    )

    variant = read_variants(data, profile_dir)[0]

    assert variant.steps[0].config["audio_tracks"] == [
        str((audio_dir / name).resolve()) for name in names
    ]


def test_overlay_audio_tracks_accept_profile_relative_wav_paths(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    audio_dir = profile_dir / "audio"
    audio_dir.mkdir(parents=True)
    track = audio_dir / "track.wav"
    track.write_bytes(b"wav")
    data = _audio_track_profile(
        [
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                    "audio_tracks": ["audio/track.wav"],
                },
            }
        ]
    )

    variant = read_variants(data, profile_dir)[0]

    assert variant.steps[0].config["audio_tracks"] == [str(track.resolve())]


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("missing.mp3", "нет аудиодорожки"),
        ("track.m4a", "нет аудиодорожки"),
    ],
)
def test_overlay_audio_tracks_reject_a_missing_or_foreign_track(
    tmp_path: Path,
    name: str,
    message: str,
) -> None:
    profile_dir = tmp_path / "profile"
    audio_dir = profile_dir / "audio"
    audio_dir.mkdir(parents=True)
    (audio_dir / "track.m4a").write_bytes(b"m4a")
    data = _audio_track_profile(
        [
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                    "audio_tracks": [name],
                },
            }
        ]
    )

    with pytest.raises(ProfileError, match=message):
        read_variants(data, profile_dir)


def test_overlay_audio_tracks_reject_an_empty_list(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    (profile_dir / "audio").mkdir(parents=True)
    data = _audio_track_profile(
        [
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                    "audio_tracks": [],
                },
            }
        ]
    )

    with pytest.raises(ProfileError, match="audio_tracks"):
        read_variants(data, profile_dir)


def test_overlay_audio_tracks_and_audio_input_are_mutually_exclusive(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    audio_dir = profile_dir / "audio"
    audio_dir.mkdir(parents=True)
    (audio_dir / "track.mp3").write_bytes(b"mp3")
    data = _audio_track_profile(
        [
            {
                "id": "mix",
                "cube": "overlay",
                "inputs": {"media": "video.mp4", "audio": "audio/track.mp3"},
                "config": {
                    "output": "out.mp4",
                    "style": {},
                    "audio": {"mode": "music"},
                    "audio_input": "audio",
                    "audio_tracks": ["track.mp3"],
                },
            }
        ]
    )

    with pytest.raises(ProfileError, match="audio_tracks"):
        read_variants(data, profile_dir)
