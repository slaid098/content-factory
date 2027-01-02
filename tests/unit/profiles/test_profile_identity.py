"""Canonical flat profile ids, legacy aliases and profile storage compatibility."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import yaml
from tests.unit.generator.helpers import make_profile

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.registry import (
    allocate_canonical_id,
    is_canonical_profile_id,
)
from content_factory.services.generator.profiles import load_profile
from content_factory.services.profiles.registry import (
    get_profile,
    get_profile_aliases,
    index_profile,
    remove_profile,
)


def test_canonical_id_format_and_allocation() -> None:
    assert is_canonical_profile_id("profile_1")
    assert is_canonical_profile_id("profile_42")
    assert not is_canonical_profile_id("profile_0")
    assert not is_canonical_profile_id("dating/profile_1")
    assert not is_canonical_profile_id("profile_")

    assert allocate_canonical_id(set(), "profile_7") == "profile_7"
    assert allocate_canonical_id({"profile_1", "profile_2"}, "profile_2") == "profile_3"
    assert allocate_canonical_id({"profile_1", "profile_3"}, None) == "profile_2"


def test_registry_assigns_canonical_ids_and_resolves_legacy_aliases(tmp_path: Path) -> None:
    root = tmp_path / PROFILES_DIR
    make_profile(root, "dating/profile_1", extra={"title": "Человеческое название"})
    make_profile(root, "dating/profile_2")
    make_profile(root, "psychology/profile_9")

    first = get_profile(tmp_path, "dating/profile_1")
    second = get_profile(tmp_path, "dating/profile_2")
    ninth = get_profile(tmp_path, "psychology/profile_9")

    assert first.public_id == first.canonical_id == "profile_1"
    assert second.public_id == "profile_2"
    assert ninth.public_id == "profile_9"
    assert first.title == "Человеческое название"
    assert second.title is None
    assert first.category == "dating"
    assert first.name == "profile_1"
    assert "dating" not in first.public_id.lower()
    assert "ru" not in first.public_id.lower()
    assert "shorts" not in first.public_id.lower()

    for legacy, public_id in (
        ("dating/profile_1", "profile_1"),
        ("dating/profile_2", "profile_2"),
        ("psychology/profile_9", "profile_9"),
    ):
        by_legacy = get_profile(tmp_path, legacy)
        by_canonical = get_profile(tmp_path, public_id)
        assert by_legacy.id == legacy
        assert by_canonical.id == legacy
        assert by_canonical.canonical_id == public_id
        assert get_profile_aliases(tmp_path, public_id) == (legacy,)
        assert get_profile_aliases(tmp_path, legacy) == (legacy,)


def test_canonical_assignment_skips_an_already_used_name(tmp_path: Path) -> None:
    root = tmp_path / PROFILES_DIR
    make_profile(root, "auto/profile_2")
    make_profile(root, "dating/profile_2")

    first = get_profile(tmp_path, "auto/profile_2")
    second = get_profile(tmp_path, "dating/profile_2")

    assert first.canonical_id == "profile_2"
    assert second.canonical_id == "profile_1"
    assert get_profile(tmp_path, "profile_2").id == "auto/profile_2"
    assert get_profile(tmp_path, "profile_1").id == "dating/profile_2"


def test_unknown_and_unsafe_profile_ids_raise_clear_errors(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_1")

    with pytest.raises(ProfileError, match="профиль не найден: profile_999"):
        get_profile(tmp_path, "profile_999")
    with pytest.raises(ProfileError, match="профиль не найден: dating/missing"):
        get_profile(tmp_path, "dating/missing")
    with pytest.raises(ProfileError, match="небезопасный"):
        get_profile(tmp_path, "../escape/profile_1")


def test_migration_backfills_canonical_ids_and_aliases_idempotently(tmp_path: Path) -> None:
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        now = "2026-05-01T12:00:00+00:00"
        connection.execute(
            "INSERT INTO languages (code, title, stock_target, created_at, updated_at)"
            " VALUES ('ru', 'Русский', 10, ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO themes (code, title, created_at, updated_at)"
            " VALUES ('dating', 'dating', ?, ?), ('psychology', 'psychology', ?, ?)",
            (now, now, now, now),
        )
        for profile_id, name, theme in (
            ("psychology/profile_9", "profile_9", "psychology"),
            ("dating/profile_1", "profile_1", "dating"),
            ("dating/profile_2", "profile_2", "dating"),
        ):
            connection.execute(
                "INSERT INTO profiles ("
                " profile_id, name, language, theme, profile_type, method, pipeline,"
                " deliverable, created_at, updated_at, canonical_id"
                ") VALUES (?, ?, 'ru', ?, 'shorts', 'generation',"
                ' \'["generation","assembly"]\', 1, ?, ?, NULL)',
                (profile_id, name, theme, now, now),
            )
        connection.commit()
        migration = importlib.import_module("content_factory.db.migrations.0027_profile_identity")
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        rows = {
            str(row["profile_id"]): str(row["canonical_id"])
            for row in connection.execute(
                "SELECT profile_id, canonical_id FROM profiles ORDER BY profile_id"
            ).fetchall()
        }
        assert rows == {
            "dating/profile_1": "profile_1",
            "dating/profile_2": "profile_2",
            "psychology/profile_9": "profile_9",
        }
        aliases = {
            str(row["alias"]): str(row["profile_id"])
            for row in connection.execute(
                "SELECT alias, profile_id FROM profile_aliases ORDER BY alias"
            ).fetchall()
        }
        assert aliases == {
            "dating/profile_1": "dating/profile_1",
            "dating/profile_2": "dating/profile_2",
            "psychology/profile_9": "psychology/profile_9",
        }
    finally:
        connection.close()


def test_old_profile_yaml_without_new_fields_is_readable(tmp_path: Path) -> None:
    directory = tmp_path / PROFILES_DIR / "legacy" / "old_profile"
    directory.mkdir(parents=True)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_type": "shorts",
                "method": "generation",
                "pipeline": ["generation", "assembly"],
                "language": "ru",
                "niche": "legacy",
                "width": 544,
                "height": 960,
                "recipe": {
                    "variants": {
                        "main": {
                            "type": "video",
                            "steps": [{"id": "vast", "cube": "background"}],
                        }
                    }
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    indexed = index_profile(tmp_path, "legacy/old_profile")
    loaded = get_profile(tmp_path, indexed.canonical_id)

    assert indexed.public_id == "profile_1"
    assert loaded.id == "legacy/old_profile"
    assert loaded.public_id == "profile_1"
    assert loaded.title is None
    assert loaded.profile_type.value == "shorts"
    assert loaded.pipeline[0].value == "generation"


def test_audio_true_reads_default_and_custom_audio_dir(tmp_path: Path) -> None:
    root = tmp_path / PROFILES_DIR
    make_profile(root, "dating/profile_1", audio=True)
    custom = make_profile(root, "dating/profile_2", audio=True, extra={"audio_dir": "music"})
    (custom / "audio").rename(custom / "music")

    default_tracks = load_profile("dating/profile_1", root).audio_tracks
    custom_tracks = load_profile("dating/profile_2", root).audio_tracks

    assert [path.name for path in default_tracks] == ["neutral_1.mp3"]
    assert default_tracks[0].parent.name == "audio"
    assert [path.name for path in custom_tracks] == ["neutral_1.mp3"]
    assert custom_tracks[0].parent.name == "music"


def test_remove_profile_accepts_canonical_id_and_drops_aliases(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_1")

    assert remove_profile(tmp_path, "profile_1") is True

    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_1")
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "profile_1")
