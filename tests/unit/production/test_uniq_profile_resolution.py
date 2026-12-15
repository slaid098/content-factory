"""Resolution of canonical, full and short names in the uniq flows."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.generator.helpers import make_uniq_profile

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.uniq_batch.prepare import load_profiles as load_batch_profiles
from content_factory.flows.uniq_shadow.flow import _load_profiles as load_shadow_profiles
from content_factory.services.production import uniq_qc
from content_factory.services.profiles import list_profiles, resolve_profile_name


def _duplicate_short_names(tmp_path: Path) -> Path:
    """Create two uniq profiles sharing the short name ``profile_9``."""
    make_uniq_profile(tmp_path / PROFILES_DIR, "z/profile_9")
    make_uniq_profile(tmp_path / PROFILES_DIR, "a/profile_9")
    return tmp_path


def test_profile_resolver_prefers_exact_canonical_id_over_suffix(tmp_path: Path) -> None:
    data_dir = _duplicate_short_names(tmp_path)
    profiles = list_profiles(data_dir)

    assert [(profile.id, profile.public_id) for profile in profiles] == [
        ("a/profile_9", "profile_1"),
        ("z/profile_9", "profile_9"),
    ]
    assert resolve_profile_name(profiles, "profile_9").id == "z/profile_9"
    assert resolve_profile_name(profiles, "profile_1").id == "a/profile_9"
    assert resolve_profile_name(profiles, "a/profile_9").id == "a/profile_9"
    assert resolve_profile_name(profiles, "z/profile_9").id == "z/profile_9"


def test_profile_resolver_reports_ambiguous_short_name_only_without_exact(
    tmp_path: Path,
) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR, "a/shorts_ru")
    make_uniq_profile(tmp_path / PROFILES_DIR, "b/shorts_ru")
    profiles = list_profiles(tmp_path)

    with pytest.raises(ProfileError, match="неоднозначно"):
        resolve_profile_name(profiles, "shorts_ru")
    assert resolve_profile_name(profiles, "profile_1").id == "a/shorts_ru"
    assert resolve_profile_name(profiles, "profile_2").id == "b/shorts_ru"


def test_uniq_lane_resolvers_accept_canonical_id_with_duplicate_short_name(
    tmp_path: Path,
) -> None:
    data_dir = _duplicate_short_names(tmp_path)

    assert [profile.id for profile in uniq_qc.resolve_profiles(data_dir, "profile_9")] == [
        "z/profile_9"
    ]
    assert [profile.name for profile in load_batch_profiles(data_dir, "profile_9")] == [
        "z/profile_9"
    ]
    assert [profile.name for profile in load_shadow_profiles(data_dir, "profile_9")] == [
        "z/profile_9"
    ]
    assert [profile.id for profile in uniq_qc.resolve_profiles(data_dir, "profile_1")] == [
        "a/profile_9"
    ]
    assert [profile.name for profile in load_batch_profiles(data_dir, "profile_1")] == [
        "a/profile_9"
    ]
    assert [profile.name for profile in load_shadow_profiles(data_dir, "profile_1")] == [
        "a/profile_9"
    ]
    assert [profile.id for profile in uniq_qc.resolve_profiles(data_dir, "a/profile_9")] == [
        "a/profile_9"
    ]


def test_uniq_lane_resolvers_keep_unique_short_name_fallback(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR, "uniq/shorts_ru")

    assert [profile.id for profile in uniq_qc.resolve_profiles(tmp_path, "shorts_ru")] == [
        "uniq/shorts_ru"
    ]
    assert [profile.name for profile in load_batch_profiles(tmp_path, "shorts_ru")] == [
        "uniq/shorts_ru"
    ]
    assert [profile.name for profile in load_shadow_profiles(tmp_path, "shorts_ru")] == [
        "uniq/shorts_ru"
    ]


def test_uniq_lane_resolvers_reject_ambiguous_short_name(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path / PROFILES_DIR, "a/shorts_ru")
    make_uniq_profile(tmp_path / PROFILES_DIR, "b/shorts_ru")

    with pytest.raises(ProfileError, match="неоднозначно"):
        uniq_qc.resolve_profiles(tmp_path, "shorts_ru")
    with pytest.raises(ProfileError, match="неоднозначно"):
        load_batch_profiles(tmp_path, "shorts_ru")
    with pytest.raises(ProfileError, match="неоднозначно"):
        load_shadow_profiles(tmp_path, "shorts_ru")
