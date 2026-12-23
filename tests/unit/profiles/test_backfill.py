"""Backfill of the profile registry from the legacy YAML layout."""

from __future__ import annotations

from pathlib import Path

from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.settings_helpers import write_config
from tests.unit.generator.helpers import make_profile

from content_factory.constants import DB_DIR, PROFILES_DIR, language_label
from content_factory.db.connection import connect
from content_factory.db.profiles import list_registry_profiles
from content_factory.schemas.profiles.registry import RegistryProfile
from content_factory.services.profiles.backfill import backfill_registry
from content_factory.services.profiles.registry import index_profile


def _clear_database(data_dir: Path) -> None:
    """Emulate an installation where the registry tables are still empty."""
    connection = connect(data_dir / DB_DIR / "db.sqlite3")
    try:
        connection.execute("DELETE FROM profiles")
        connection.execute("DELETE FROM languages")
        connection.execute("DELETE FROM themes")
        connection.commit()
    finally:
        connection.close()


def _rows(data_dir: Path) -> dict[str, RegistryProfile]:
    connection = connect(data_dir / DB_DIR / "db.sqlite3")
    try:
        return {row.profile_id: row for row in list_registry_profiles(connection)}
    finally:
        connection.close()


def test_backfill_adds_only_enabled_languages_and_indexes_yaml(tmp_path: Path) -> None:
    profiles = tmp_path / PROFILES_DIR
    make_profile(
        profiles,
        "psychology/profile_1",
        extra={"language": "ru", "theme": "psychology"},
    )
    make_profile(profiles, "dating/profile_2", extra={"language": "ru"})
    add_recipe_profile(
        tmp_path,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["uniq", "qc", "assembly"],
        values={"theme": "uniq"},
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "uniq_step", "cube": "uniq"},
                        {"id": "qc_step", "cube": "uniq_qc"},
                    ],
                }
            }
        },
    )
    _clear_database(tmp_path)
    write_config(
        tmp_path,
        """
languages:
  en:
    enabled: false
    stock_target: 9
  ru:
    enabled: true
    stock_target: 7
""",
    )

    result = backfill_registry(tmp_path)

    assert result.added_languages == ("ru",)
    assert set(result.indexed) == {
        "dating/profile_2",
        "psychology/profile_1",
        "uniq/shorts_ru",
    }
    assert result.skipped == ()
    rows = _rows(tmp_path)
    assert rows["psychology/profile_1"].theme == "psychology"
    assert rows["psychology/profile_1"].language == "ru"
    assert rows["dating/profile_2"].theme == "dating"
    assert rows["uniq/shorts_ru"].theme == "uniq"
    assert rows["uniq/shorts_ru"].deliverable is False

    connection = connect(tmp_path / DB_DIR / "db.sqlite3")
    try:
        languages = {
            row["code"]: row["stock_target"]
            for row in connection.execute(
                "SELECT code, stock_target FROM languages ORDER BY code"
            ).fetchall()
        }
    finally:
        connection.close()
    assert languages == {"ru": 7}
    assert language_label("ru") == "Русский"


def test_backfill_is_idempotent_and_keeps_existing_targets(tmp_path: Path) -> None:
    make_profile(
        tmp_path / PROFILES_DIR,
        "psychology/profile_1",
        extra={"language": "ru", "theme": "psychology"},
    )
    _clear_database(tmp_path)
    write_config(
        tmp_path,
        """
languages:
  ru:
    enabled: true
    stock_target: 7
""",
    )
    first = backfill_registry(tmp_path)
    changed_config = write_config(
        tmp_path,
        """
languages:
  ru:
    enabled: true
    stock_target: 99
""",
    )

    second = backfill_registry(tmp_path)

    assert first.added_languages == ("ru",)
    assert second.added_languages == ()
    assert second.indexed == ("psychology/profile_1",)
    connection = connect(tmp_path / DB_DIR / "db.sqlite3")
    try:
        target = connection.execute(
            "SELECT stock_target FROM languages WHERE code = 'ru'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert target == 7
    assert changed_config.is_file()


def test_backfill_keeps_stored_multi_channel(tmp_path: Path) -> None:
    make_profile(
        tmp_path / PROFILES_DIR,
        "psychology/profile_1",
        extra={"language": "ru", "theme": "psychology"},
    )
    index_profile(tmp_path, "psychology/profile_1", multi_channel=True)

    backfill_registry(tmp_path)

    rows = _rows(tmp_path)
    assert rows["psychology/profile_1"].multi_channel is True
