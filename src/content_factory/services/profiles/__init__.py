"""Generator profile registry, API views, descriptions and refill decisions."""

# isort: skip_file
from content_factory.services.profiles.backfill import backfill_registry
from content_factory.services.profiles.create import create_profile
from content_factory.services.profiles.describe import describe_profile
from content_factory.services.profiles.registry import (
    index_profile, is_storage_profile_id, remove_profile,
    resolve_profile_name)  # fmt: skip
from content_factory.services.profiles.service import (
    decide_refill, get_profile, get_profile_view, is_safe_profile_id,
    list_profiles, list_profiles_response, preview_for_profile,
    update_profile_settings)  # fmt: skip
from content_factory.services.profiles.titles import general_title_policy, title_policy
from content_factory.services.profiles.views import select_profiles
from content_factory.services.profiles.recipe_refill import run_recipe_refill

__all__ = [
    "backfill_registry", "create_profile", "decide_refill", "describe_profile",
    "general_title_policy",
    "get_profile", "get_profile_view", "index_profile", "is_safe_profile_id",
    "is_storage_profile_id", "list_profiles", "list_profiles_response", "preview_for_profile",
    "remove_profile", "resolve_profile_name", "run_recipe_refill",
    "select_profiles", "title_policy", "update_profile_settings",
]  # fmt: skip
