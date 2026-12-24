"""Profile creation: recipe-only contract and atomic staging."""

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
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.api import ProfileCreateRequest
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.services.generator.profiles import load_profile
from content_factory.services.profiles import create as create_module
from content_factory.services.profiles.create import create_profile

_PROFILES = "profiles"
_GENERATION_ID = "psychology/profile_new"


@pytest.fixture(autouse=True)
def catalogs(tmp_path: Path) -> None:
    """Seed the themes and languages the creation matrix refers to."""
    seed_catalog(
        tmp_path,
        themes=("posts", "psychology", "script", "uniq"),
        languages=("ru",),
    )


def _recipe_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid shorts/generation recipe-only request."""
    payload: dict[str, Any] = {
        "profile_id": _GENERATION_ID,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "writer", "cube": "llm"},
                        {"id": "cards", "cube": "prompts"},
                    ],
                }
            }
        },
    }
    payload.update(overrides)
    return payload


def _posts_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid posts/programmatic recipe-only request."""
    payload: dict[str, Any] = {
        "profile_id": "posts/profile_new",
        "profile_type": "posts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "posts",
        "recipe": {
            "variants": {
                "cards": {
                    "type": "photo",
                    "steps": [{"id": "draw", "cube": "background"}],
                }
            }
        },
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


def test_creates_recipe_only_profile_with_theme(tmp_path: Path) -> None:
    info = create_profile(tmp_path, _request(_recipe_payload()))

    assert info.id == _GENERATION_ID
    assert info.niche == "psychology"
    assert info.delivery.title.mode is TitleMode.NONE
    data = _profile_data(tmp_path, _GENERATION_ID)
    assert data["niche"] == "psychology"
    assert "theme" not in data
    assert data["pipeline"] == ["generation", "text", "assembly"]
    assert data["recipe"]["variants"]["main"]["type"] == "video"
    for legacy_key in ("production", "generator", "engine_profile", "content_id"):
        assert legacy_key not in data
    loaded = load_profile(_GENERATION_ID, tmp_path / _PROFILES)
    assert loaded.niche == "psychology"
    assert [variant.id for variant in loaded.recipe_variants] == ["main"]
    assert [step.cube for step in loaded.recipe_variants[0].steps] == ["llm", "prompts"]
    assert _GENERATION_ID in _registry_rows(tmp_path)[2]


def test_creates_posts_recipe_profile_with_photo_variant(tmp_path: Path) -> None:
    info = create_profile(tmp_path, _request(_posts_payload()))

    assert info.profile_type.value == "posts"
    assert info.recipe_outputs == (ContentType.PHOTO,)
    data = _profile_data(tmp_path, "posts/profile_new")
    assert data["recipe"]["variants"]["cards"]["steps"] == [{"id": "draw", "cube": "background"}]
    assert "production" not in data


def test_creates_recipe_profile_with_title_and_delivery(tmp_path: Path) -> None:
    payload = _recipe_payload(
        title="Психология общения",
        summary="Короткие ролики о том, как устроено общение между людьми.",
        delivery={
            "title": {"mode": "fixed", "value": "Заголовок поста"},
            "hashtags": ["#общение", "#психология"],
        },
    )

    info = create_profile(tmp_path, _request(payload))

    assert info.title == "Психология общения"
    assert info.delivery.title.mode is TitleMode.FIXED
    assert info.delivery.hashtags == ("#общение", "#психология")


@pytest.mark.parametrize(
    "recipe",
    [None, {}, {"variants": {}}],
    ids=["missing", "empty", "no-variants"],
)
def test_recipe_without_variants_is_rejected(tmp_path: Path, recipe: Any) -> None:
    payload = _recipe_payload()
    if recipe is None:
        payload.pop("recipe")
    else:
        payload["recipe"] = recipe

    with pytest.raises(ValidationError, match="recipe"):
        _request(payload)

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("production", [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]),
        ("generator", {"count": 5}),
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.5}),
        ("count", 5),
        ("width", 512),
        ("height", 896),
        ("frames", 119),
        ("fps", 24),
        ("image", "ghcr.io/slaid099/video-gen-2:ltx-2.5"),
        ("gpu", "L40S"),
        ("max_cost", 1.0),
        ("audio", False),
        ("font", "arialbd.ttf"),
        ("prompt_template", "A {age}-year-old woman."),
        ("text_prompt", "Сгенерируй текст."),
        ("negative_prompt", "blur"),
        ("looks", [{"id": "c01"}]),
        ("workflow", {"1": {"class_type": "x"}}),
    ],
)
def test_rejects_legacy_creation_fields(
    tmp_path: Path,
    field: str,
    value: Any,
) -> None:
    payload = _recipe_payload(**{field: value})

    with pytest.raises(ValidationError, match=field):
        _request(payload)

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()


def test_rejects_uniqueization_creation(tmp_path: Path) -> None:
    payload = _recipe_payload(
        profile_id="uniq/profile_new",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        theme="uniq",
    )
    before = _registry_rows(tmp_path)

    with pytest.raises(ProfileValidationError, match="uniqueization"):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "uniq" / "profile_new").exists()
    assert _registry_rows(tmp_path) == before


def test_rejects_unsupported_posts_generation(tmp_path: Path) -> None:
    payload = _posts_payload(method="generation", pipeline=["generation", "assembly"])

    with pytest.raises(ProfileValidationError, match="не поддержано"):
        create_profile(tmp_path, _request(payload))


def test_rejects_an_arbitrary_pipeline(tmp_path: Path) -> None:
    payload = _recipe_payload(pipeline=["generation", "assembly", "text"])

    with pytest.raises(ProfileValidationError, match="недопустимый pipeline"):
        create_profile(tmp_path, _request(payload))


@pytest.mark.parametrize("flag", [None, False, True])
def test_creates_profile_with_multi_channel_flag_only_in_registry(
    tmp_path: Path,
    flag: bool | None,
) -> None:
    overrides = {} if flag is None else {"multi_channel": flag}

    info = create_profile(tmp_path, _request(_recipe_payload(**overrides)))

    expected = False if flag is None else flag
    assert info.multi_channel is expected
    assert "multi_channel" not in _profile_data(tmp_path, _GENERATION_ID)


@pytest.mark.parametrize("value", [None, [], {}])
def test_rejects_multi_channel_of_wrong_type(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ValidationError, match="multi_channel"):
        _request(_recipe_payload(multi_channel=value))


def test_rejects_an_occupied_profile_id(tmp_path: Path) -> None:
    directory = tmp_path / _PROFILES / "psychology" / "profile_new"
    directory.mkdir(parents=True)

    with pytest.raises(ProfileExistsError, match="уже существует"):
        create_profile(tmp_path, _request(_recipe_payload()))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_recipe_payload(theme="fashion"), "тема 'fashion' не добавлена"),
        (_recipe_payload(language="de"), "язык 'de' не добавлен"),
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
        create_profile(tmp_path, _request(_recipe_payload()))

    assert calls == 1
    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []
    assert _GENERATION_ID not in _registry_rows(tmp_path)[2]

    monkeypatch.undo()
    created = create_profile(tmp_path, _request(_recipe_payload()))

    assert created.id == _GENERATION_ID
    assert (tmp_path / _PROFILES / "psychology" / "profile_new").is_dir()
    assert _GENERATION_ID in _registry_rows(tmp_path)[2]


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
        create_profile(tmp_path, _request(_recipe_payload(profile_id=profile_id)))


def test_removes_staging_when_the_loader_rejects_an_unknown_cube(tmp_path: Path) -> None:
    recipe = {
        "variants": {
            "main": {
                "type": "video",
                "steps": [{"id": "gen", "cube": "unknown_cube"}],
            }
        }
    }

    with pytest.raises(ProfileValidationError, match="неизвестный кубик"):
        create_profile(tmp_path, _request(_recipe_payload(recipe=recipe)))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


def test_removes_staging_when_a_step_marker_points_to_an_unknown_step(tmp_path: Path) -> None:
    recipe = {
        "variants": {
            "main": {
                "type": "video",
                "steps": [
                    {
                        "id": "writer",
                        "cube": "llm",
                        "inputs": {"media": {"$step": "missing", "output": "media"}},
                    }
                ],
            }
        }
    }

    with pytest.raises(ProfileValidationError, match="неизвестный шаг"):
        create_profile(tmp_path, _request(_recipe_payload(recipe=recipe)))

    assert _staging_directories(tmp_path) == []


def test_removes_staging_without_leaking_it_when_a_recipe_file_is_missing(
    tmp_path: Path,
) -> None:
    recipe = {
        "variants": {
            "main": {
                "type": "video",
                "steps": [{"id": "writer", "cube": "llm", "config": {"$file": "missing.json"}}],
            }
        }
    }

    with pytest.raises(ProfileValidationError, match=r"\$file") as caught:
        create_profile(tmp_path, _request(_recipe_payload(recipe=recipe)))

    assert ".staging-" not in str(caught.value)
    assert _staging_directories(tmp_path) == []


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
        create_profile(tmp_path, _request(_recipe_payload(delivery=delivery)))


def test_creates_recipe_profile_with_declared_checks(tmp_path: Path) -> None:
    checks = [
        {
            "id": "clef_profile",
            "kind": "clef",
            "stage": "qc",
            "questions": {"glitch": "видны артефакты"},
            "thresholds": {"glitch": 0.4},
        }
    ]

    create_profile(tmp_path, _request(_recipe_payload(checks=checks)))

    data = _profile_data(tmp_path, _GENERATION_ID)
    assert data["checks"] == checks


@pytest.mark.parametrize(
    "checks",
    [
        [{"id": "clef_profile", "kind": "clef", "stage": "qc", "params": {"seed": 42}}],
        [{"id": "clef_profile", "kind": "clef", "stage": "unknown"}],
        [{"id": "clef_profile", "kind": "unknown", "stage": "qc"}],
    ],
    ids=["engine-key", "unknown-stage", "unknown-kind"],
)
def test_rejects_invalid_declared_checks(tmp_path: Path, checks: list[dict[str, Any]]) -> None:
    with pytest.raises(ProfileValidationError):
        create_profile(tmp_path, _request(_recipe_payload(checks=checks)))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()


def test_does_not_echo_a_secret_of_a_rejected_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-api-param-secret"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    checks = [{"id": "clef_profile", "kind": "clef", "stage": "qc", "params": {"token": secret}}]

    with pytest.raises(ProfileValidationError) as caught:
        create_profile(tmp_path, _request(_recipe_payload(checks=checks)))

    assert secret not in str(caught.value)
