"""Profile creation: method matrix, derived recipe and atomic staging."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from tests.unit.common.profile_helpers import make_uniq_profile, seed_catalog
from tests.unit.generator.helpers import SHARED_WORKFLOW

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.exceptions.errors import (
    DatabaseError,
    ProfileExistsError,
    ProfileStorageError,
    ProfileValidationError,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.api import ProfileCreateRequest
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.registry import ProfileType
from content_factory.services.generator.profiles import load_profile, load_uniq_profile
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


def _shared_assets(data_dir: Path) -> None:
    """Create the shared font and workflow the loaders resolve."""
    fonts = data_dir / _PROFILES / "_shared" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    (fonts / "arialbd.ttf").write_bytes(b"font")
    workflows = data_dir / _PROFILES / "_shared" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "video_gen_workflow.json").write_text(
        json.dumps(SHARED_WORKFLOW),
        encoding="utf-8",
    )


def _generation_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid shorts/generation request."""
    payload: dict[str, Any] = {
        "profile_id": _GENERATION_ID,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "count": 5,
        "width": 512,
        "height": 896,
        "frames": 119,
        "fps": 24,
        "image": "ghcr.io/slaid099/video-gen-2:ltx-2.5",
        "gpu": "L40S",
        "max_cost": 1.0,
        "looks": [
            {
                "id": "c01",
                "age": 30,
                "hair_color_text": "dark brown",
                "pose_text": "standing still",
            }
        ],
        "prompt_template": "A {age}-year-old woman, {hair_color_text}, {pose_text}.",
        "font": "arialbd.ttf",
        "text_prompt": "Сгенерируй текст карточки.",
        "audio": False,
    }
    payload.update(overrides)
    return payload


def _script_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid shorts/programmatic request."""
    payload: dict[str, Any] = {
        "profile_id": "script/profile_new",
        "profile_type": "shorts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "script",
        "width": 512,
        "height": 896,
        "frames": 60,
        "fps": 24,
        "looks": [{"id": "velvet", "age": 30, "hair_color_text": "dark brown"}],
        "font": "arialbd.ttf",
        "text_prompt": "Сгенерируй текст карточки.",
        "audio": False,
    }
    payload.update(overrides)
    return payload


def _posts_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid posts/programmatic request."""
    payload: dict[str, Any] = {
        "profile_id": "posts/profile_new",
        "profile_type": "posts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "posts",
        "width": 1080,
        "height": 1350,
        "font": "arialbd.ttf",
        "text_prompt": "Сгенерируй текст поста.",
    }
    payload.update(overrides)
    return payload


def _uniq_payload(name: str = "profile_new", **overrides: Any) -> dict[str, Any]:
    """Return a valid shorts/uniqueization request."""
    payload: dict[str, Any] = {
        "profile_id": f"uniq/{name}",
        "profile_type": "shorts",
        "method": "uniqueization",
        "pipeline": ["uniq", "qc", "assembly"],
        "language": "ru",
        "theme": "uniq",
        "engine_profile": "uniq/segment-speed-v1",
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


def test_creates_generation_profile_with_theme_and_server_recipe(tmp_path: Path) -> None:
    _shared_assets(tmp_path)

    info = create_profile(tmp_path, _request(_generation_payload()))

    assert info.id == _GENERATION_ID
    assert info.niche == "psychology"
    assert info.delivery.title.mode is TitleMode.NONE
    data = _profile_data(tmp_path, _GENERATION_ID)
    assert data["niche"] == "psychology"
    assert "theme" not in data
    assert data["pipeline"] == ["generation", "text", "assembly"]
    assert data["production"] == [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]
    assert data["audio"] is False
    loaded = load_profile(_GENERATION_ID, tmp_path / _PROFILES)
    assert loaded.niche == "psychology"
    assert [layer.producer for layer in loaded.production] == ["vast"]


def test_creates_programmatic_video_with_script_recipe(tmp_path: Path) -> None:
    _shared_assets(tmp_path)

    info = create_profile(tmp_path, _request(_script_payload()))

    assert info.profile_type is ProfileType.SHORTS
    data = _profile_data(tmp_path, "script/profile_new")
    assert data["production"] == [{"producer": "script", "type": "video", "qa": ["mp4"]}]
    loaded = load_profile("script/profile_new", tmp_path / _PROFILES)
    assert [layer.producer for layer in loaded.production] == ["script"]
    assert loaded.looks[0].id == "velvet"


def test_creates_posts_profile_with_card_recipe(tmp_path: Path) -> None:
    _shared_assets(tmp_path)

    info = create_profile(tmp_path, _request(_posts_payload()))

    assert info.profile_type is ProfileType.POSTS
    data = _profile_data(tmp_path, "posts/profile_new")
    assert data["production"] == [{"producer": "card", "type": "photo", "qa": ["image"]}]
    loaded = load_profile("posts/profile_new", tmp_path / _PROFILES)
    assert [layer.producer for layer in loaded.production] == ["card"]


def test_creates_several_uniq_profiles_with_one_engine_profile(tmp_path: Path) -> None:
    first = create_profile(tmp_path, _request(_uniq_payload("first")))
    second = create_profile(tmp_path, _request(_uniq_payload("second")))

    assert first.engine_profile == second.engine_profile == "uniq/segment-speed-v1"
    first_data = _profile_data(tmp_path, "uniq/first")
    assert "production" not in first_data
    assert first_data["niche"] == "uniq"
    assert load_uniq_profile("uniq/first", tmp_path / _PROFILES).engine_profile == (
        "uniq/segment-speed-v1"
    )
    assert load_uniq_profile("uniq/second", tmp_path / _PROFILES).engine_profile == (
        "uniq/segment-speed-v1"
    )


@pytest.mark.parametrize(
    "payload",
    [
        _posts_payload(method="generation", pipeline=["generation", "assembly"]),
        _posts_payload(method="uniqueization", pipeline=["uniq", "qc", "assembly"]),
    ],
)
def test_rejects_unsupported_posts_combinations(
    tmp_path: Path,
    payload: dict[str, Any],
) -> None:
    with pytest.raises(ProfileValidationError, match="не поддержано"):
        create_profile(tmp_path, _request(payload))


def test_rejects_an_arbitrary_pipeline(tmp_path: Path) -> None:
    payload = _generation_payload(pipeline=["generation", "uniq", "assembly"])

    with pytest.raises(ProfileValidationError, match="недопустимый pipeline"):
        create_profile(tmp_path, _request(payload))


@pytest.mark.parametrize(
    "field",
    [
        "production",
        "producer",
        "effects",
        "filter_graph",
        "opacity",
        "params",
        "ranges",
        "recipe_version",
        "seed",
        "runtime",
        "legacy",
        "mixed",
        "delivery_target",
        "text_enabled",
    ],
)
def test_rejects_unknown_and_recipe_fields(tmp_path: Path, field: str) -> None:
    payload = _generation_payload(**{field: {"value": 1}})

    with pytest.raises(ValidationError, match=field):
        _request(payload)


@pytest.mark.parametrize("flag", [None, False, True])
def test_creates_profile_with_multi_channel_flag_only_in_registry(
    tmp_path: Path,
    flag: bool | None,
) -> None:
    _shared_assets(tmp_path)
    overrides = {} if flag is None else {"multi_channel": flag}

    info = create_profile(tmp_path, _request(_generation_payload(**overrides)))

    expected = False if flag is None else flag
    assert info.multi_channel is expected
    assert "multi_channel" not in _profile_data(tmp_path, _GENERATION_ID)


@pytest.mark.parametrize("value", [None, [], {}])
def test_rejects_multi_channel_of_wrong_type(tmp_path: Path, value: Any) -> None:
    payload = _generation_payload(multi_channel=value)

    with pytest.raises(ValidationError, match="multi_channel"):
        _request(payload)


def test_rejects_an_occupied_profile_id(tmp_path: Path) -> None:
    directory = tmp_path / _PROFILES / "psychology" / "profile_new"
    directory.mkdir(parents=True)

    with pytest.raises(ProfileExistsError, match="уже существует"):
        create_profile(tmp_path, _request(_generation_payload()))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_generation_payload(theme="fashion"), "тема 'fashion' не добавлена"),
        (_generation_payload(language="de"), "язык 'de' не добавлен"),
    ],
)
def test_rejects_a_theme_or_language_outside_the_catalogs(
    tmp_path: Path,
    payload: dict[str, Any],
    message: str,
) -> None:
    _shared_assets(tmp_path)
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
    _shared_assets(tmp_path)
    calls = 0

    def _fail_registry(_data_dir: Path, _profile_id: str, **_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        raise DatabaseError("registry unavailable")

    monkeypatch.setattr(create_module, "index_profile", _fail_registry)

    with pytest.raises(ProfileStorageError, match="реестр"):
        create_profile(tmp_path, _request(_generation_payload()))

    assert calls == 1
    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []
    assert _GENERATION_ID not in _registry_rows(tmp_path)[2]

    monkeypatch.undo()
    created = create_profile(tmp_path, _request(_generation_payload()))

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
        create_profile(tmp_path, _request(_generation_payload(profile_id=profile_id)))


def test_removes_staging_when_the_loader_rejects_the_profile(tmp_path: Path) -> None:
    _shared_assets(tmp_path)
    payload = _generation_payload(font="missing.ttf")

    with pytest.raises(ProfileValidationError, match="шрифт"):
        create_profile(tmp_path, _request(payload))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


def test_rejects_audio_without_available_tracks(tmp_path: Path) -> None:
    _shared_assets(tmp_path)

    with pytest.raises(ProfileValidationError, match="audio"):
        create_profile(tmp_path, _request(_generation_payload(audio=True)))

    assert not (tmp_path / _PROFILES / "psychology" / "profile_new").exists()
    assert _staging_directories(tmp_path) == []


@pytest.mark.parametrize(
    "font",
    ["../arialbd.ttf", "fonts/arialbd.ttf", "fonts\\arialbd.ttf", "..\\arialbd.ttf"],
)
def test_rejects_a_font_path(tmp_path: Path, font: str) -> None:
    _shared_assets(tmp_path)

    with pytest.raises(ProfileValidationError, match="именем файла"):
        create_profile(tmp_path, _request(_generation_payload(font=font)))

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
        create_profile(tmp_path, _request(_generation_payload(delivery=delivery)))


@pytest.mark.parametrize(
    "field",
    [
        "count",
        "width",
        "height",
        "frames",
        "fps",
        "image",
        "gpu",
        "max_cost",
        "looks",
        "prompt_template",
    ],
)
def test_generation_requires_its_method_fields(tmp_path: Path, field: str) -> None:
    _shared_assets(tmp_path)
    payload = _generation_payload()
    payload.pop(field)

    with pytest.raises(ProfileValidationError):
        create_profile(tmp_path, _request(payload))

    assert _staging_directories(tmp_path) == []


def test_creates_uniq_profile_with_content_id_thresholds(tmp_path: Path) -> None:
    info = create_profile(
        tmp_path,
        _request(
            _uniq_payload(
                content_id={"max_similarity": 0.4, "max_copy_similarity": 0.3},
            )
        ),
    )

    assert info.content_id.max_similarity == 0.4
    assert info.content_id.max_copy_similarity == 0.3
    data = _profile_data(tmp_path, "uniq/profile_new")
    assert data["content_id"] == {
        "max_similarity": 0.4,
        "max_copy_similarity": 0.3,
    }
    loaded = load_uniq_profile("uniq/profile_new", tmp_path / _PROFILES)
    assert loaded.content_id.max_similarity == 0.4
    assert loaded.content_id.max_copy_similarity == 0.3


def test_uniq_profile_without_content_id_block_is_fail_closed(tmp_path: Path) -> None:
    payload = _uniq_payload()
    payload.pop("content_id", None)
    create_profile(tmp_path, _request(payload))

    loaded = load_uniq_profile("uniq/profile_new", tmp_path / _PROFILES)
    assert loaded.content_id.max_similarity is None
    assert loaded.content_id.max_copy_similarity is None
    assert loaded.content_id.configured is False


def test_profile_create_content_id_rejects_unknown_nested_key() -> None:
    with pytest.raises(ValidationError, match="unknown_key"):
        _request(_uniq_payload(content_id={"max_similarity": 0.4, "unknown_key": 1}))


@pytest.mark.parametrize(
    "content_id",
    [
        {"max_similarity": -0.1},
        {"max_similarity": 1.1},
        {"max_copy_similarity": -1},
        {"max_copy_similarity": 2},
    ],
)
def test_profile_create_content_id_rejects_out_of_range_thresholds(
    content_id: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        _request(_uniq_payload(content_id=content_id))


@pytest.mark.parametrize(
    "content_id",
    [
        {"max_similarity": True},
        {"max_similarity": False},
        {"max_copy_similarity": True},
        {"max_copy_similarity": False},
    ],
)
def test_profile_create_content_id_rejects_bool_thresholds(
    content_id: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="порог content_id"):
        _request(_uniq_payload(content_id=content_id))


def test_profile_create_rejects_content_id_for_non_uniq_profile(
    tmp_path: Path,
) -> None:
    _shared_assets(tmp_path)

    with pytest.raises(ProfileValidationError, match="content_id допустим только"):
        create_profile(
            tmp_path,
            _request(
                _generation_payload(content_id={"max_similarity": 0.4, "max_copy_similarity": 0.3})
            ),
        )


def test_uniq_profile_ignores_unknown_yaml_keys(tmp_path: Path) -> None:
    make_uniq_profile(
        tmp_path,
        "uniq",
        "extra_keys",
        content_id={
            "max_similarity": 0.5,
            "max_copy_similarity": 0.5,
            "future_threshold": 0.7,
        },
        future_profile_key={"anything": True},
    )

    loaded = load_uniq_profile("uniq/extra_keys", tmp_path / _PROFILES)
    assert loaded.content_id.max_similarity == 0.5
    assert loaded.content_id.max_copy_similarity == 0.5


@pytest.mark.parametrize(
    "content_id",
    [
        "bad",
        [],
        0.5,
        {"max_similarity": "0.5"},
        {"max_similarity": True},
        {"max_similarity": -0.01},
        {"max_similarity": 1.01},
        {"max_similarity": float("nan")},
        {"max_similarity": float("inf")},
        {"max_copy_similarity": "0.5"},
        {"max_copy_similarity": False},
        {"max_copy_similarity": -1},
        {"max_copy_similarity": 1.5},
        {"max_copy_similarity": float("inf")},
    ],
)
def test_uniq_profile_rejects_invalid_content_id_thresholds(
    tmp_path: Path,
    content_id: Any,
) -> None:
    make_uniq_profile(tmp_path, "uniq", "bad_cid", content_id=content_id)

    with pytest.raises(ProfileError, match="content_id"):
        load_uniq_profile("uniq/bad_cid", tmp_path / _PROFILES)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("width", 512, "запрещены генераторные ключи"),
        ("seed", 7, "ключи движка uniq"),
        ("effects", [], "ключи движка uniq"),
        ("production", [], "production"),
    ],
)
def test_uniq_profile_rejects_banned_generator_and_engine_keys(
    tmp_path: Path,
    key: str,
    value: Any,
    message: str,
) -> None:
    make_uniq_profile(tmp_path, "uniq", "banned", **{key: value})

    with pytest.raises(ProfileError, match=message):
        load_uniq_profile("uniq/banned", tmp_path / _PROFILES)
