"""Integration tests of the explicit production profile split.

The fixtures emulate a production data directory after a freeze: three old
working profiles without CF0 identity, several unused profiles and an
optional combined video+photo profile with its stock and photo goal.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.profiles import list_registry_profiles
from content_factory.db.steps import get_settings
from content_factory.exceptions import ProfileSplitError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType
from content_factory.schemas.profiles.split import DEFAULT_PRODUCTION, POSTS_PRODUCTION
from content_factory.schemas.steps.settings import StepMode, StepName
from content_factory.services.profile_split import apply as apply_module
from content_factory.services.profile_split import apply_plan, build_plan, load_mapping
from content_factory.services.profiles import index_profile, list_profiles
from content_factory.services.stock import photo_text, stock_files
from content_factory.services.stock.service import count_general_stock

_ROOT = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_STAMP = "2026-12-14T12:00:00+00:00"
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_ACTIVE = ("dating/profile_1", "dating/profile_2", "psychology/profile_9")
_UNUSED = ("dating/old_profile", "psychology/old_profile")
_FONT = "arialbd.ttf"


def _write_profile(root: Path, profile_id: str, data: dict[str, Any]) -> Path:
    """Write one profile YAML under the fixture data directory."""
    directory = root / "profiles" / profile_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return directory


def _active_data(niche: str, production: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return an old working profile without CF0 identity."""
    data: dict[str, Any] = {
        "language": "ru",
        "niche": niche,
        "width": 512,
        "height": 896,
        "count": 20,
        "frames": 119,
        "fps": 24,
        "image": "ghcr.io/slaid099/video-gen-2:ltx-2.5",
        "gpu": "L40S",
        "max_cost": 1.0,
        "font": _FONT,
        "text_bg_color": "#FFF1DC",
        "text_color": "#3B2A20",
        "delivery": {
            "title": {"mode": "fixed", "value": "Рабочий заголовок"},
            "hashtags": ["dating"],
        },
    }
    if production is not None:
        data["production"] = production
    return data


def _set_theme(
    root: Path,
    profile_id: str,
    *,
    theme: str | None = None,
    niche: str | None = None,
) -> None:
    """Replace the theme keys of one fixture profile."""
    path = root / "profiles" / profile_id / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.pop("theme", None)
    data.pop("niche", None)
    if theme is not None:
        data["theme"] = theme
    if niche is not None:
        data["niche"] = niche
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _fixture(tmp_path: Path) -> Path:
    """Create three active and two unused profiles plus shared assets."""
    data_dir = tmp_path / "app_data"
    fonts = data_dir / "profiles" / "_shared" / "fonts"
    fonts.mkdir(parents=True)
    (fonts / _FONT).write_bytes(b"font")
    for profile_id, niche, production in (
        ("dating/profile_1", "dating", None),
        (
            "dating/profile_2",
            "dating",
            [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        ),
        (
            "psychology/profile_9",
            "psychology",
            [{"producer": "script", "type": "video", "qa": ["mp4"]}],
        ),
    ):
        directory = _write_profile(data_dir, profile_id, _active_data(niche, production))
        (directory / "text_prompt.txt").write_text(f"Промпт профиля {profile_id}", encoding="utf-8")
    for profile_id, niche in (
        ("dating/old_profile", "dating"),
        ("psychology/old_profile", "psychology"),
    ):
        directory = _write_profile(
            data_dir,
            profile_id,
            {"language": "ru", "niche": niche, "width": 512, "height": 896},
        )
        (directory / "unique_asset.txt").write_text(f"asset of {profile_id}", encoding="utf-8")
    return data_dir


def _mapping(
    tmp_path: Path,
    *,
    split_target: str | None = None,
    psychology_method: str = "programmatic",
) -> Path:
    """Write a minimal explicit mapping for the fixture profiles."""
    profiles: list[dict[str, Any]] = []
    for profile_id in _ACTIVE:
        item: dict[str, Any] = {
            "profile_id": profile_id,
            "profile_type": "shorts",
            "method": (psychology_method if profile_id == "psychology/profile_9" else "generation"),
            "pipeline": ["generation", "text", "assembly"],
        }
        if split_target is not None and profile_id == "dating/profile_1":
            item["split"] = {
                "profile_id": split_target,
                "profile_type": "posts",
                "method": "programmatic",
                "pipeline": ["generation", "text", "assembly"],
            }
        profiles.append(item)
    payload = {
        "profiles": profiles,
        "uniq": [
            {
                "profile_id": "uniq/shorts_ru",
                "profile_type": "shorts",
                "method": "uniqueization",
                "language": "ru",
                "engine_profile": "uniq/segment-speed-v1",
                "pipeline": ["uniq", "qc", "assembly"],
            }
        ],
    }
    path = tmp_path / "mapping.yaml"
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return path


def test_committed_mapping_is_explicit() -> None:
    mapping = load_mapping(_ROOT / "scripts" / "profile_split.yaml")

    assert [item.profile_id for item in mapping.profiles] == list(_ACTIVE)
    by_id = {item.profile_id: item for item in mapping.profiles}
    for dating_id in ("dating/profile_1", "dating/profile_2"):
        dating = by_id[dating_id]
        assert dating.profile_type is ProfileType.SHORTS
        assert dating.method is ProductionMethod.GENERATION
        assert dating.pipeline == (
            PipelineBlock.GENERATION,
            PipelineBlock.TEXT,
            PipelineBlock.ASSEMBLY,
        )
    psychology = by_id["psychology/profile_9"]
    assert psychology.profile_type is ProfileType.SHORTS
    assert psychology.method is ProductionMethod.PROGRAMMATIC
    assert psychology.pipeline == (
        PipelineBlock.GENERATION,
        PipelineBlock.TEXT,
        PipelineBlock.ASSEMBLY,
    )
    assert [item.profile_id for item in mapping.uniq] == ["uniq/shorts_ru"]
    uniq = mapping.uniq[0]
    assert uniq.profile_type is ProfileType.SHORTS
    assert uniq.method is ProductionMethod.UNIQUEIZATION
    assert uniq.pipeline == (
        PipelineBlock.UNIQ,
        PipelineBlock.QC,
        PipelineBlock.ASSEMBLY,
    )
    assert uniq.engine_profile == "uniq/segment-speed-v1"
    assert uniq.language == "ru"


@pytest.mark.parametrize("target", ["profile", "uniq", "split"])
def test_flat_canonical_profile_id_in_mapping_is_rejected(
    tmp_path: Path,
    target: str,
) -> None:
    path = _mapping(tmp_path, split_target="dating/profile_1_posts")
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if target == "profile":
        payload["profiles"][0]["profile_id"] = "profile_1"
    elif target == "uniq":
        payload["uniq"][0]["profile_id"] = "profile_1"
    else:
        payload["profiles"][0]["split"]["profile_id"] = "profile_1"
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ProfileSplitError, match="недопустимый profile_id"):
        load_mapping(path)


def test_committed_mapping_plans_script_psychology_without_blockers(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_ROOT / "scripts" / "profile_split.yaml")

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert plan.blockers == []
    psychology = next(
        action for action in plan.active if action.profile_id == "psychology/profile_9"
    )
    assert psychology.status == "update"
    assert psychology.data is not None
    assert psychology.data["profile_type"] == "shorts"
    assert psychology.data["method"] == "programmatic"
    assert psychology.data["pipeline"] == ["generation", "text", "assembly"]
    assert psychology.data["production"] == [{"producer": "script", "type": "video", "qa": ["mp4"]}]


def test_script_recipe_is_rejected_for_shorts_generation(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, psychology_method="generation"))

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    psychology = next(
        action for action in plan.active if action.profile_id == "psychology/profile_9"
    )
    assert psychology.status == "blocked"
    assert any(
        "неизвестный producer 'script'" in blocker
        and "psychology/profile_9" in blocker
        and "shorts/generation" in blocker
        for blocker in plan.blockers
    )
    with pytest.raises(ProfileSplitError):
        apply_plan(plan, None, _NOW)


def test_dry_run_plans_types_and_archive_without_writing(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    before = {path: path.read_bytes() for path in (data_dir / "profiles").rglob("profile.yaml")}

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert plan.blockers == []
    assert [action.profile_id for action in plan.active] == list(_ACTIVE)
    assert [action.status for action in plan.active] == ["update", "update", "update"]
    assert {entry.profile_id for entry in plan.archive} == set(_UNUSED)
    assert plan.uniq[0].status == "create"
    assert plan.has_changes is True
    assert not (data_dir / "db").exists()
    assert not (data_dir / "archive").exists()
    assert {
        path: path.read_bytes() for path in (data_dir / "profiles").rglob("profile.yaml")
    } == before


def test_apply_types_active_profiles_and_archives_unused(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        video = data_dir / "content" / "dating" / "ru" / "dating_profile_1_001.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
        video_rel = video.relative_to(data_dir).as_posix()
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, profile_id, size, created_at
            ) VALUES (?, 'ru', 'dating', 'video', 'dating/profile_1', 5, ?)
            """,
            (video_rel, _STAMP),
        )
        connection.commit()

        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert plan.blockers == []

        result = apply_plan(plan, connection, _NOW)

        profiles = {profile.id: profile for profile in list_profiles(data_dir)}
        assert set(profiles) == {*_ACTIVE, "uniq/shorts_ru"}
        methods = {
            "dating/profile_1": ProductionMethod.GENERATION,
            "dating/profile_2": ProductionMethod.GENERATION,
            "psychology/profile_9": ProductionMethod.PROGRAMMATIC,
        }
        for profile_id in _ACTIVE:
            info = profiles[profile_id]
            assert info.profile_type is ProfileType.SHORTS
            assert info.method is methods[profile_id]
            assert info.pipeline == (
                PipelineBlock.GENERATION,
                PipelineBlock.TEXT,
                PipelineBlock.ASSEMBLY,
            )
            assert info.language == "ru"
        first = yaml.safe_load(
            (data_dir / "profiles" / "dating/profile_1/profile.yaml").read_text(encoding="utf-8")
        )
        second = yaml.safe_load(
            (data_dir / "profiles" / "dating/profile_2/profile.yaml").read_text(encoding="utf-8")
        )
        psychology = yaml.safe_load(
            (data_dir / "profiles" / "psychology/profile_9/profile.yaml").read_text(
                encoding="utf-8"
            )
        )
        assert first["production"] == DEFAULT_PRODUCTION
        assert second["production"] == [
            {"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}
        ]
        assert psychology["method"] == "programmatic"
        assert psychology["production"] == [{"producer": "script", "type": "video", "qa": ["mp4"]}]
        assert first["language"] == "ru"
        assert first["delivery"] == {
            "title": {"mode": "fixed", "value": "Рабочий заголовок"},
            "hashtags": ["dating"],
        }
        stock = connection.execute(
            "SELECT path, profile_id FROM stock_items WHERE content_type = 'video'"
        ).fetchone()
        assert (stock[0], stock[1]) == (video_rel, "dating/profile_1")
        assert (data_dir / "profiles" / "dating/profile_1/text_prompt.txt").is_file()
        assert profiles["uniq/shorts_ru"].engine_profile == "uniq/segment-speed-v1"
        uniq_yaml = yaml.safe_load(
            (data_dir / "profiles" / "uniq/shorts_ru/profile.yaml").read_text(encoding="utf-8")
        )
        assert "production" not in uniq_yaml
        assert "font" not in uniq_yaml
        assert not (data_dir / "profiles" / "uniq/shorts_ru/text_prompt.txt").exists()
        assert result.created == ["uniq/shorts_ru"]

        archived = sorted((data_dir / "archive" / "profiles").glob("*/dating/old_profile"))
        assert len(archived) == 1
        assert (archived[0] / "unique_asset.txt").read_text(encoding="utf-8") == (
            "asset of dating/old_profile"
        )
        assert not (data_dir / "profiles" / "dating/old_profile").exists()

        again = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert again.blockers == []
        assert again.has_changes is False
        repeated = apply_plan(again, connection, _NOW)
        assert repeated.changed is False
    finally:
        connection.close()


def test_existing_uniq_requires_force(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    _write_profile(
        data_dir,
        "uniq/shorts_ru",
        {
            "profile_type": "shorts",
            "method": "uniqueization",
            "pipeline": ["uniq", "qc", "assembly"],
            "language": "en",
            "engine_profile": "uniq/segment-speed-v1",
        },
    )

    blocked = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert blocked.uniq[0].status == "blocked"
    assert any("--force" in blocker for blocker in blocked.blockers)
    with pytest.raises(ProfileSplitError):
        apply_plan(blocked, None, _NOW)

    forced = build_plan(mapping, data_dir, None, force=True, now=_NOW)
    assert forced.uniq[0].status == "update"
    apply_plan(forced, None, _NOW)
    data = yaml.safe_load(
        (data_dir / "profiles" / "uniq/shorts_ru/profile.yaml").read_text(encoding="utf-8")
    )
    assert data["language"] == "ru"
    assert data["pipeline"] == ["uniq", "qc", "assembly"]


def test_combined_split_moves_photo_stock_and_goal(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    content = data_dir / "content" / "dating" / "ru"
    content.mkdir(parents=True)
    photo = content / "dating_profile_1_001.jpg"
    photo.write_bytes(b"photo")
    sidecar = photo.with_suffix(".json")
    sidecar.write_text('{"text": "Подпись фото"}', encoding="utf-8")
    video = content / "dating_profile_1_001.mp4"
    video.write_bytes(b"video")
    photo_rel = photo.relative_to(data_dir).as_posix()
    video_rel = video.relative_to(data_dir).as_posix()
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO step_settings (
                profile_id, step, mode, target, refill_at, photo_target,
                photo_refill_at, "limit", max_errors, max_idle_ticks, updated_at
            ) VALUES (?, 'generation', 'auto', 30, 5, 4, 1, 2, 3, 6, ?)
            """,
            ("dating/profile_1", _STAMP),
        )
        connection.execute(
            """
            INSERT INTO step_state (
                profile_id, step, error_streak, idle_ticks, last_tick_at,
                last_success_at, last_progress_at, tripped_at, trip_reason, updated_at
            ) VALUES (?, 'generation', 2, 1, ?, NULL, ?, NULL, NULL, ?)
            """,
            ("dating/profile_1_posts", _STAMP, _STAMP, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, profile_id, size, created_at
            ) VALUES (?, 'ru', 'dating', 'photo', 'dating/profile_1', 5, ?)
            """,
            (photo_rel, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, profile_id, size, created_at
            ) VALUES (?, 'ru', 'dating', 'video', 'dating/profile_1', 5, ?)
            """,
            (video_rel, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO stock_uniqueization (
                path, copy_id, source_sha256, copy_index, copy_sha256,
                engine_version, recipe_version, seed, effects, qc, created_at
            ) VALUES (?, 'copy-1', 'source-sha', 1, 'copy-sha', '1.0', '1', 42, '{}', '{}', ?)
            """,
            (photo_rel, _STAMP),
        )
        connection.commit()

        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        assert len(plan.splits) == 1
        split = plan.splits[0]
        assert split.target_profile_id == "dating/profile_1_posts"
        assert split.stock.goal is not None
        assert (split.stock.goal.target, split.stock.goal.refill_at) == (4, 1)
        assert len(split.stock.files) == 2
        assert split.stock.rows == [(photo_rel, "content/dating/ru/dating_profile_1_posts_001.jpg")]

        result = apply_plan(plan, connection, _NOW)

        moved_photo = content / "dating_profile_1_posts_001.jpg"
        moved_sidecar = content / "dating_profile_1_posts_001.json"
        assert moved_photo.read_bytes() == b"photo"
        assert moved_sidecar.is_file()
        assert not photo.exists()
        assert not sidecar.exists()
        assert video.read_bytes() == b"video"
        moved_rel = moved_photo.relative_to(data_dir).as_posix()
        row = connection.execute(
            "SELECT path, profile_id FROM stock_items WHERE content_type = 'photo'"
        ).fetchone()
        assert (row[0], row[1]) == (moved_rel, "dating/profile_1_posts")
        copy_id = connection.execute("SELECT path, copy_id FROM stock_uniqueization").fetchone()
        assert (copy_id[0], copy_id[1]) == (moved_rel, "copy-1")
        video_row = connection.execute(
            "SELECT path, profile_id FROM stock_items WHERE content_type = 'video'"
        ).fetchone()
        assert (video_row[0], video_row[1]) == (video_rel, "dating/profile_1")
        source_settings = get_settings(connection, "dating/profile_1", StepName.GENERATION, _CONFIG)
        assert (source_settings.target, source_settings.refill_at) == (30, 5)
        photo_columns = connection.execute(
            """
            SELECT photo_target, photo_refill_at FROM step_settings
            WHERE profile_id = 'dating/profile_1' AND step = 'generation'
            """
        ).fetchone()
        assert (photo_columns[0], photo_columns[1]) == (0, 0)
        posts_settings = get_settings(
            connection, "dating/profile_1_posts", StepName.GENERATION, _CONFIG
        )
        assert posts_settings.target == 4
        assert posts_settings.refill_at == 1
        assert posts_settings.mode is StepMode.MANUAL
        assert (
            connection.execute(
                "SELECT 1 FROM step_state WHERE profile_id = 'dating/profile_1_posts'"
            ).fetchone()
            is None
        )
        assert result.files == 2
        assert result.rows == 1
        assert result.goals == 1
        posts = yaml.safe_load(
            (data_dir / "profiles" / "dating/profile_1_posts/profile.yaml").read_text(
                encoding="utf-8"
            )
        )
        assert posts["profile_type"] == "posts"
        assert posts["method"] == "programmatic"
        assert posts["production"] == POSTS_PRODUCTION
        assert posts["font"] == _FONT
        assert (data_dir / "profiles" / "dating/profile_1_posts/text_prompt.txt").is_file()
        assert "dating/profile_1_posts" in {profile.id for profile in list_profiles(data_dir)}

        again = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert again.blockers == []
        assert again.has_changes is False
        assert apply_plan(again, connection, _NOW).changed is False
    finally:
        connection.close()


def test_split_keeps_source_multi_channel_and_new_profile_defaults_false(
    tmp_path: Path,
) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    source = data_dir / "profiles" / "dating" / "profile_1" / "profile.yaml"
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    data.update(
        {
            "profile_type": "shorts",
            "method": "generation",
            "pipeline": ["generation", "assembly"],
            "production": [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        }
    )
    source.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    index_profile(data_dir, "dating/profile_1", multi_channel=True)
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        apply_plan(plan, connection, _NOW)

        rows = {row.profile_id: row for row in list_registry_profiles(connection)}
        assert rows["dating/profile_1"].multi_channel is True
        assert rows["dating/profile_1_posts"].multi_channel is False
    finally:
        connection.close()


def test_delivered_photo_without_file_keeps_history_through_split(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    delivered = "content/dating/ru/dating_profile_1_007.jpg"
    moved = "content/dating/ru/dating_profile_1_posts_007.jpg"
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, profile_id, size, created_at,
                delivered_at, request_id
            ) VALUES (?, 'ru', 'dating', 'photo', 'dating/profile_1', 5, ?, ?, 'request-7')
            """,
            (delivered, _STAMP, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO stock_uniqueization (
                path, copy_id, source_sha256, copy_index, copy_sha256,
                engine_version, recipe_version, seed, effects, qc, created_at
            ) VALUES (?, 'copy-7', 'source-sha', 1, 'copy-sha', '1.0', '1', 42, '{}', '{}', ?)
            """,
            (delivered, _STAMP),
        )
        connection.commit()

        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        assert len(plan.splits) == 1
        assert plan.splits[0].stock.files == []
        assert plan.splits[0].stock.rows == [(delivered, moved)]

        result = apply_plan(plan, connection, _NOW)

        assert (result.files, result.rows) == (0, 1)
        row = connection.execute(
            """
            SELECT path, profile_id, delivered_at, request_id
            FROM stock_items WHERE content_type = 'photo'
            """
        ).fetchone()
        assert tuple(row) == (moved, "dating/profile_1_posts", _STAMP, "request-7")
        copy_id = connection.execute("SELECT path, copy_id FROM stock_uniqueization").fetchone()
        assert tuple(copy_id) == (moved, "copy-7")

        again = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert again.blockers == []
        assert again.has_changes is False
        assert apply_plan(again, connection, _NOW).changed is False
        row = connection.execute(
            """
            SELECT path, profile_id, delivered_at, request_id
            FROM stock_items WHERE content_type = 'photo'
            """
        ).fetchone()
        assert tuple(row) == (moved, "dating/profile_1_posts", _STAMP, "request-7")
    finally:
        connection.close()


def test_repeated_split_finishes_a_sidecar_after_its_photo(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    content = data_dir / "content" / "dating" / "ru"
    content.mkdir(parents=True)
    photo = content / "dating_profile_1_001.jpg"
    photo.write_bytes(b"photo")
    sidecar = content / "dating_profile_1_001.json"
    sidecar.write_text('{"text": "Подпись фото"}', encoding="utf-8")
    photo_rel = photo.relative_to(data_dir).as_posix()
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, profile_id, size, created_at
            ) VALUES (?, 'ru', 'dating', 'photo', 'dating/profile_1', 5, ?)
            """,
            (photo_rel, _STAMP),
        )
        connection.commit()

        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert plan.blockers == []
        assert len(plan.splits) == 1
        assert [source.name for source, _ in plan.splits[0].stock.files] == [
            "dating_profile_1_001.json",
            "dating_profile_1_001.jpg",
        ]

        destination = content / "dating_profile_1_posts_001.jpg"
        photo.replace(destination)

        retry = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert retry.blockers == []
        assert len(retry.splits) == 1
        assert retry.splits[0].stock.files == [
            (sidecar, content / "dating_profile_1_posts_001.json"),
        ]
        apply_plan(retry, connection, _NOW)

        moved_sidecar = content / "dating_profile_1_posts_001.json"
        assert moved_sidecar.is_file()
        assert photo_text(destination) == "Подпись фото"
        assert not sidecar.exists()
        row = connection.execute(
            "SELECT path, profile_id FROM stock_items WHERE content_type = 'photo'"
        ).fetchone()
        assert (row[0], row[1]) == (
            destination.relative_to(data_dir).as_posix(),
            "dating/profile_1_posts",
        )
    finally:
        connection.close()


def test_combined_mixed_production_keeps_only_the_video_layer(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    source = data_dir / "profiles" / "dating" / "profile_1" / "profile.yaml"
    source.write_text(
        yaml.safe_dump(
            _active_data(
                "dating",
                [
                    {"producer": "vast", "type": "video", "qa": ["clef", "mp4"]},
                    {"producer": "card", "type": "photo", "qa": ["image"]},
                ],
            ),
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        assert len(plan.splits) == 1
        assert plan.splits[0].yaml.data is not None
        assert plan.splits[0].yaml.data["production"] == POSTS_PRODUCTION

        apply_plan(plan, connection, _NOW)

        source_data = yaml.safe_load(source.read_text(encoding="utf-8"))
        assert source_data["production"] == [
            {"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}
        ]
        posts_data = yaml.safe_load(
            (data_dir / "profiles" / "dating/profile_1_posts/profile.yaml").read_text(
                encoding="utf-8"
            )
        )
        assert posts_data["production"] == POSTS_PRODUCTION
    finally:
        connection.close()


def test_archive_keeps_stock_attributed_to_archived_profiles(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    _write_profile(
        data_dir,
        "dating/profile_1_extra",
        {"language": "ru", "niche": "dating", "width": 512, "height": 896},
    )
    content = data_dir / "content" / "dating" / "ru"
    content.mkdir(parents=True)
    general = data_dir / "content" / "general" / "ru" / "supplier_001.mp4"
    general.parent.mkdir(parents=True)
    general.write_bytes(b"general")
    extra_video = content / "dating_profile_1_extra_001.mp4"
    extra_video.write_bytes(b"video")
    extra_photo = content / "dating_profile_1_extra_001.jpg"
    extra_photo.write_bytes(b"photo")
    extra_photo.with_suffix(".json").write_text('{"text": "Пост"}', encoding="utf-8")
    old_video = content / "dating_old_profile_001.mp4"
    old_video.write_bytes(b"old")
    before = count_general_stock(data_dir / "content", ["ru"])

    plan = build_plan(load_mapping(_mapping(tmp_path)), data_dir, None, force=False, now=_NOW)

    assert plan.blockers == []
    assert "dating/profile_1_extra" in {entry.profile_id for entry in plan.archive}
    apply_plan(plan, None, _NOW)

    files = {
        item.path.name: item.profile_id
        for item in stock_files(data_dir / "content", content_type=None)
    }
    assert files["dating_profile_1_extra_001.mp4"] == "dating/profile_1_extra"
    assert files["dating_profile_1_extra_001.jpg"] == "dating/profile_1_extra"
    assert files["dating_old_profile_001.mp4"] == "dating/old_profile"
    assert files["supplier_001.mp4"] is None
    assert count_general_stock(data_dir / "content", ["ru"]) == before == {"ru": 1}


@pytest.mark.parametrize("archived", [False, True])
def test_posts_slug_prefix_collision_blocks_split(tmp_path: Path, archived: bool) -> None:
    data_dir = _fixture(tmp_path)
    if archived:
        directory = data_dir / "archive" / "profiles" / _STAMP / "dating" / "profile_1_posts_extra"
        directory.mkdir(parents=True)
        (directory / "profile.yaml").write_text("language: ru\n", encoding="utf-8")
    else:
        _write_profile(
            data_dir,
            "dating/profile_1_posts_extra",
            {"language": "ru", "niche": "dating", "width": 512, "height": 896},
        )
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert any(
        "posts-slug dating_profile_1_posts" in blocker and "dating/profile_1_posts_extra" in blocker
        for blocker in plan.blockers
    )
    assert plan.splits == []
    with pytest.raises(ProfileSplitError):
        apply_plan(plan, None, _NOW)


def test_active_work_blocks_apply(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO generator_runs (
                run_id, status, profiles, count, started_at, updated_at
            ) VALUES ('run-1', 'running', 'dating/profile_1', 1, ?, ?)
            """,
            (_STAMP, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO uniq_claims (
                language, profile_id, source_path, copy_index, source_sha256,
                status, item, run_id, owner, lease_until, created_at, updated_at
            ) VALUES ('ru', 'uniq/shorts_ru', 'source.mp4', 1, 'sha', 'running',
                      'item-1', 'run-2', 'owner', '2026-12-14T13:00:00+00:00', ?, ?)
            """,
            (_STAMP, _STAMP),
        )
        connection.execute(
            """
            INSERT INTO flow_runs (flow, started_at, status)
            VALUES ('profile_refill', ?, 'running')
            """,
            (_STAMP,),
        )
        connection.commit()

        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert any("generator run run-1" in blocker for blocker in plan.blockers)
        assert any("uniq claim uniq/shorts_ru" in blocker for blocker in plan.blockers)
        assert any("flow profile_refill" in blocker for blocker in plan.blockers)
        with pytest.raises(ProfileSplitError):
            apply_plan(plan, connection, _NOW)
    finally:
        connection.close()


def test_target_collision_blocks_split(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    _write_profile(
        data_dir,
        "dating/profile_1_posts",
        {
            "profile_type": "shorts",
            "method": "generation",
            "pipeline": ["generation", "text", "assembly"],
            "production": DEFAULT_PRODUCTION,
            "language": "ru",
            "niche": "dating",
            "width": 512,
            "height": 896,
            "font": _FONT,
        },
    )
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert any("занят другой идентичностью" in blocker for blocker in plan.blockers)
        assert plan.splits == []
        with pytest.raises(ProfileSplitError):
            apply_plan(plan, connection, _NOW)
    finally:
        connection.close()


def test_missing_active_profile_blocks_apply(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    (data_dir / "profiles" / "psychology/profile_9/profile.yaml").unlink()

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert any("psychology/profile_9 не найден" in blocker for blocker in plan.blockers)
    assert plan.has_changes is True


def test_split_copies_a_theme_without_niche(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    _set_theme(data_dir, "dating/profile_1", theme="dating")
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        posts = plan.splits[0].yaml.data
        assert posts is not None
        assert posts["theme"] == "dating"
        assert "niche" not in posts

        apply_plan(plan, connection, _NOW)

        row = connection.execute(
            "SELECT theme FROM profiles WHERE profile_id = ?",
            ("dating/profile_1_posts",),
        ).fetchone()
        assert row is not None
        assert row["theme"] == "dating"
        written = yaml.safe_load(
            (data_dir / "profiles" / "dating/profile_1_posts/profile.yaml").read_text(
                encoding="utf-8"
            )
        )
        assert written["theme"] == "dating"
        assert "niche" not in written
    finally:
        connection.close()


def test_split_prefers_theme_over_a_different_niche(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    _set_theme(data_dir, "dating/profile_1", theme="psychology", niche="dating")
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)

        assert plan.blockers == []
        posts = plan.splits[0].yaml.data
        assert posts is not None
        assert posts["theme"] == "psychology"
        assert "niche" not in posts

        apply_plan(plan, connection, _NOW)

        row = connection.execute(
            "SELECT theme FROM profiles WHERE profile_id = ?",
            ("dating/profile_1_posts",),
        ).fetchone()
        assert row is not None
        assert row["theme"] == "psychology"
    finally:
        connection.close()


def test_split_blocks_a_profile_without_a_theme_in_dry_run(tmp_path: Path) -> None:
    data_dir = _fixture(tmp_path)
    _set_theme(data_dir, "dating/profile_1")
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))

    plan = build_plan(mapping, data_dir, None, force=False, now=_NOW)

    assert any("нет явной темы" in blocker for blocker in plan.blockers)
    assert plan.splits == []
    assert not (data_dir / "profiles" / "dating" / "profile_1_posts").exists()
    with pytest.raises(ProfileSplitError):
        apply_plan(plan, None, _NOW)


def test_split_removes_the_yaml_when_registry_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path, split_target="dating/profile_1_posts"))
    target = data_dir / "profiles" / "dating" / "profile_1_posts"
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert plan.blockers == []
        real_index = apply_module.index_profile

        def _fail(target_data_dir: Path, profile_id: str) -> object:
            if profile_id == "dating/profile_1_posts":
                raise DatabaseError("registry is unavailable")
            return real_index(target_data_dir, profile_id)

        monkeypatch.setattr(apply_module, "index_profile", _fail)
        with pytest.raises(DatabaseError):
            apply_plan(plan, connection, _NOW)

        assert not target.exists()
        assert (
            connection.execute(
                "SELECT 1 FROM profiles WHERE profile_id = ?",
                ("dating/profile_1_posts",),
            ).fetchone()
            is None
        )

        monkeypatch.undo()
        retry = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert retry.blockers == []
        apply_plan(retry, connection, _NOW)
        assert (target / "profile.yaml").is_file()
        row = connection.execute(
            "SELECT theme FROM profiles WHERE profile_id = ?",
            ("dating/profile_1_posts",),
        ).fetchone()
        assert row is not None
        assert row["theme"] == "dating"
    finally:
        connection.close()


def test_active_update_restores_the_yaml_when_registry_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = _fixture(tmp_path)
    mapping = load_mapping(_mapping(tmp_path))
    source = data_dir / "profiles" / "dating" / "profile_1" / "profile.yaml"
    before = source.read_bytes()
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        plan = build_plan(mapping, data_dir, connection, force=False, now=_NOW)
        assert plan.blockers == []

        def _fail(_data_dir: Path, _profile_id: str) -> object:
            raise DatabaseError("registry is unavailable")

        monkeypatch.setattr(apply_module, "index_profile", _fail)
        with pytest.raises(DatabaseError):
            apply_plan(plan, connection, _NOW)

        assert source.read_bytes() == before
        assert (
            connection.execute(
                "SELECT 1 FROM profiles WHERE profile_id = ?",
                ("dating/profile_1",),
            ).fetchone()
            is None
        )
    finally:
        connection.close()
