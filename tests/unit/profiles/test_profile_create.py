"""Profile creation: recipe-only contract, validation and atomic staging."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from tests.unit.common.profile_helpers import seed_catalog

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.exceptions.errors import (
    DatabaseError,
    ProfileExistsError,
    ProfileStorageError,
    ProfileValidationError,
)
from content_factory.schemas.profiles.api import ProfileCreateRequest
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.registry import ProfileType
from content_factory.services.generator.profiles import load_profile
from content_factory.services.profiles import create as create_module
from content_factory.services.profiles.create import create_profile

_PROFILES = "profiles"
_PROFILE_ID = "psychology/profile_new"


@pytest.fixture(autouse=True)
def catalogs(tmp_path: Path) -> None:
    """Seed the themes and languages the creation tests refer to."""
    seed_catalog(
        tmp_path,
        themes=("posts", "psychology", "script", "uniq"),
        languages=("ru",),
    )


def _video_recipe(*, cube: str = "llm") -> dict[str, Any]:
    """Return a minimal valid video recipe."""
    return {
        "variants": {
            "main": {
                "type": "video",
                "steps": [{"id": "llm_step", "cube": cube}],
            }
        }
    }


def _photo_recipe() -> dict[str, Any]:
    """Return a minimal valid photo recipe."""
    return {
        "variants": {
            "main": {
                "type": "photo",
                "steps": [{"id": "llm_step", "cube": "llm"}],
            }
        }
    }


def _payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid recipe-only shorts request."""
    payload: dict[str, Any] = {
        "profile_id": _PROFILE_ID,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": _video_recipe(),
        "text_prompt": "Сгенерируй текст карточки.",
        "audio": False,
    }
    payload.update(overrides)
    return payload


def _request(payload: dict[str, Any]) -> ProfileCreateRequest:
    """Validate a raw request mapping."""
    return ProfileCreateRequest.model_validate(payload)


def _profile_data(data_dir: Path, profile_id: str) -> dict[str, Any]:
    """Read the stored ``profile.yaml`` of a profile."""
    category, name = profile_id.split("/", 1)
    path = data_dir / _PROFILES / category / name / "profile.yaml"
    payload: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return payload


def _staging_directories(data_dir: Path) -> list[Path]:
    """Return staging leftovers under the profiles root."""
    root = data_dir / _PROFILES
    if not root.exists():
        return []
    return [path for path in root.iterdir() if path.name.startswith(".staging-")]


def _registry_rows(data_dir: Path) -> tuple[set[str], set[str], set[str]]:
    """Return the theme, language and profile codes stored in the database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        themes = {
            str(row["code"]) for row in connection.execute("SELECT code FROM themes").fetchall()
        }
        languages = {
            str(row["code"]) for row in connection.execute("SELECT code FROM languages").fetchall()
        }
        profiles = {
            str(row["profile_id"])
            for row in connection.execute("SELECT profile_id FROM profiles").fetchall()
        }
    finally:
        connection.close()
    return themes, languages, profiles


def test_creates_recipe_profile_with_theme_and_variants(tmp_path: Path) -> None:
    info = create_profile(tmp_path, _request(_payload()))

    assert info.id == _PROFILE_ID
    assert info.niche == "psychology"
    assert info.delivery.title.mode is TitleMode.NONE
    assert info.recipe_outputs == ("video",)
    data = _profile_data(tmp_path, _PROFILE_ID)
    assert data["niche"] == "psychology"
    assert "theme" not in data
    assert data["pipeline"] == ["generation", "text", "assembly"]
    assert data["recipe"]["variants"]["main"]["type"] == "video"
    assert "production" not in data
    assert "generator" not in data
    assert "engine_profile" not in data
    assert "content_id" not in data
    assert data["audio"] is False

    loaded = load_profile(_PROFILE_ID, tmp_path / _PROFILES)
    assert [variant.id for variant in loaded.recipe_variants] == ["main"]
    assert loaded.recipe_variants[0].type.value == "video"


def test_creates_posts_photo_recipe_profile(tmp_path: Path) -> None:
    info = create_profile(
        tmp_path,
        _request(
            _payload(
                profile_id="posts/profile_new",
                profile_type="posts",
                method="programmatic",
                pipeline=["generation", "text", "assembly"],
                theme="posts",
                recipe=_photo_recipe(),
            )
        ),
    )

    assert info.profile_type is ProfileType.POSTS
    assert info.recipe_outputs == ("photo",)
    data = _profile_data(tmp_path, "posts/profile_new")
    assert data["recipe"]["variants"]["main"]["type"] == "photo"


def test_creates_profile_with_separate_category_and_name(tmp_path: Path) -> None:
    payload = _payload()
    payload.pop("profile_id")
    payload["category"] = "psychology"
    payload["name"] = "profile_new"

    info = create_profile(tmp_path, _request(payload))

    assert info.id == _PROFILE_ID


def test_rejects_missing_or_empty_recipe(tmp_path: Path) -> None:
    payload = _payload()
    payload.pop("recipe")
    with pytest.raises(ProfileValidationError, match="recipe.variants"):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


@pytest.mark.parametrize("recipe", [{"variants": {}}, {"variants": []}])
def test_rejects_recipe_without_variants(tmp_path: Path, recipe: dict[str, Any]) -> None:
    with pytest.raises(ProfileValidationError, match="recipe.variants"):
        create_profile(tmp_path, _request(_payload(recipe=recipe)))


def test_rejects_legacy_uniqueization_method(tmp_path: Path) -> None:
    payload = _payload(
        method="uniqueization",
        pipeline=["uniq", "qc", "assembly"],
        engine_profile="uniq/segment-speed-v1",
        content_id={"max_similarity": 0.4, "max_copy_similarity": 0.3},
    )

    with pytest.raises(ProfileValidationError, match="uniqueization"):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.4}),
        ("count", 5),
        ("frames", 120),
        ("frames_jitter", 4),
        ("fps", 24),
        ("image", "ghcr.io/slaid099/video-gen-2:ltx-2.5"),
        ("gpu", "L40S"),
        ("max_cost", 1.0),
    ],
)
def test_rejects_legacy_generator_fields(
    tmp_path: Path,
    field: str,
    value: Any,
) -> None:
    _request(_payload(**{field: value}))
    with pytest.raises(ProfileValidationError, match="legacy"):
        create_profile(tmp_path, _request(_payload(**{field: value})))


@pytest.mark.parametrize("field", ["production", "generator"])
def test_rejects_legacy_blocks_at_request_validation(tmp_path: Path, field: str) -> None:
    payload = _payload()
    payload[field] = [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]

    with pytest.raises(ValidationError):
        _request(payload)


@pytest.mark.parametrize("field", ["params", "producer", "recipe_version", "seed"])
def test_rejects_unknown_and_engine_recipe_fields(tmp_path: Path, field: str) -> None:
    with pytest.raises(ValidationError):
        _request(_payload(**{field: "value"}))


@pytest.mark.parametrize("flag", [None, False, True])
def test_creates_profile_with_multi_channel_flag_only_in_registry(
    tmp_path: Path,
    flag: bool | None,
) -> None:
    overrides = {} if flag is None else {"multi_channel": flag}

    info = create_profile(tmp_path, _request(_payload(**overrides)))

    expected = False if flag is None else flag
    assert info.multi_channel is expected
    assert "multi_channel" not in _profile_data(tmp_path, _PROFILE_ID)


@pytest.mark.parametrize("value", [None, [], {}])
def test_rejects_multi_channel_of_wrong_type(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ValidationError, match="multi_channel"):
        _request(_payload(multi_channel=value))


def test_rejects_an_occupied_profile_id(tmp_path: Path) -> None:
    directory = tmp_path / _PROFILES / "psychology" / "profile_new"
    directory.mkdir(parents=True)

    with pytest.raises(ProfileExistsError, match="уже существует"):
        create_profile(tmp_path, _request(_payload()))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_payload(theme="fashion"), "тема 'fashion' не добавлена"),
        (_payload(language="de"), "язык 'de' не добавлен"),
    ],
)
def test_rejects_a_theme_or_language_outside_the_catalogs(
    tmp_path: Path,
    payload: dict[str, Any],
    message: str,
) -> None:
    before = _registry_rows(tmp_path)

    with pytest.raises(ProfileValidationError, match=message):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []
    assert _registry_rows(tmp_path) == before


def test_registry_failure_removes_the_created_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def _fail_registry(_data_dir: Path, _profile_id: str, **_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        raise DatabaseError("registry unavailable")

    monkeypatch.setattr(create_module, "index_profile", _fail_registry)

    with pytest.raises(ProfileStorageError, match="реестр"):
        create_profile(tmp_path, _request(_payload()))

    assert calls == 1
    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []
    assert _PROFILE_ID not in _registry_rows(tmp_path)[2]

    monkeypatch.undo()
    created = create_profile(tmp_path, _request(_payload()))

    assert created.id == _PROFILE_ID
    assert (tmp_path / _PROFILES / "psychology" / "profile_new").is_dir()
    assert _PROFILE_ID in _registry_rows(tmp_path)[2]


@pytest.mark.parametrize(
    "profile_id",
    [
        "../dating/profile_new",
        "/etc/passwd",
        "dating\\profile_new",
        "dating/profile_new/extra",
        "dating/../profile_new",
        "_shared/fonts",
        "dating/_shared",
    ],
)
def test_rejects_unsafe_or_reserved_ids(tmp_path: Path, profile_id: str) -> None:
    with pytest.raises(ProfileValidationError, match="небезопасный|зарезервирован"):
        create_profile(tmp_path, _request(_payload(profile_id=profile_id)))


def test_removes_staging_when_the_loader_rejects_the_recipe(tmp_path: Path) -> None:
    payload = _payload(recipe=_video_recipe(cube="missing_cube"))

    with pytest.raises(ProfileValidationError):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


def test_rejects_a_forward_step_reference(tmp_path: Path) -> None:
    recipe = {
        "variants": {
            "main": {
                "type": "video",
                "steps": [
                    {
                        "id": "first",
                        "cube": "llm",
                        "inputs": {"media": {"$step": "second", "output": "media"}},
                    },
                    {"id": "second", "cube": "llm"},
                ],
            }
        }
    }

    with pytest.raises(ProfileValidationError, match="\\$step"):
        create_profile(tmp_path, _request(_payload(recipe=recipe)))

    assert _staging_directories(tmp_path) == []


@pytest.mark.parametrize(
    "font",
    ["../arialbd.ttf", "fonts/arialbd.ttf", "fonts\\arialbd.ttf", "..\\arialbd.ttf"],
)
def test_rejects_a_font_path(tmp_path: Path, font: str) -> None:
    with pytest.raises(ProfileValidationError, match="именем файла"):
        create_profile(tmp_path, _request(_payload(font=font)))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()


@pytest.mark.parametrize(
    "delivery",
    [
        {"title": {"mode": "fixed"}},
        {"title": {"mode": "generated", "rules": "Правила"}},
        {"title": {"mode": "generated", "model": "model"}},
        {"title": {"mode": "none", "value": "Название"}},
    ],
)
def test_rejects_invalid_delivery_policy(tmp_path: Path, delivery: dict[str, Any]) -> None:
    with pytest.raises(ProfileValidationError, match="назван"):
        create_profile(tmp_path, _request(_payload(delivery=delivery)))


def test_writes_prompt_and_card_assets(tmp_path: Path) -> None:
    info = create_profile(
        tmp_path,
        _request(
            _payload(
                looks=[{"id": "c01", "age": 30, "hair_color_text": "dark"}],
                look_overrides={"c01": "Override prompt"},
                prompt_template="A {age}-year-old woman",
                text_prompt="Текст",
                negative_prompt="Негатив",
                workflow={"1": {"class_type": "CheckpointLoaderSimple"}},
            )
        ),
    )

    directory = tmp_path / _PROFILES / "psychology" / "profile_new"
    assert info.id == _PROFILE_ID
    assert (directory / "looks.yaml").is_file()
    assert (directory / "look_overrides.yaml").is_file()
    assert (directory / "prompt_template.txt").read_text(encoding="utf-8") == (
        "A {age}-year-old woman"
    )
    assert (directory / "text_prompt.txt").read_text(encoding="utf-8") == "Текст"
    assert (directory / "negative_prompt.txt").read_text(encoding="utf-8") == "Негатив"
    assert (directory / "workflow.json").is_file()
