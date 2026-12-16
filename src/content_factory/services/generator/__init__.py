"""Dating and overlay batch generator service capsule."""  # isort: skip_file

from content_factory.services.generator.background import validate_background
from content_factory.services.generator.media import probe as probe
from content_factory.services.generator.overlay_batch import generate_overlays
from content_factory.services.generator.overlay_cli import main as overlay_main
from content_factory.services.generator.plan import plan_batch, validate_count
from content_factory.services.generator.profile_checks import (
    check_context, run_profile_checks, selected_checks)  # fmt: skip
from content_factory.services.generator.postprocess import make_assembly_handler, make_text_handler
from content_factory.services.generator.profiles import (
    choose_run_id, load_profile, load_uniq_profile, parse_names, profile_identity,
    profile_slug)  # fmt: skip
from content_factory.services.generator.profiles_batch import load_generation_profiles
from content_factory.services.generator.publish import publish_photo
from content_factory.services.generator.qa import check_image, check_video
from content_factory.services.generator.report import _write_report as write_report
from content_factory.services.generator.service import generate_batch, read_profile_cursor, tick
from content_factory.services.generator.texts import TextClient, generate_overlay
from content_factory.services.generator.vast import GENERATOR_LABEL, destroy_verified
from content_factory.services.generator.vast_cli import VastProvider

__all__ = (
    "GENERATOR_LABEL", "TextClient", "VastProvider", "check_context", "check_image",
    "check_video", "choose_run_id", "destroy_verified", "generate_batch", "generate_overlay",
    "generate_overlays", "load_generation_profiles", "load_profile", "load_uniq_profile",
    "make_assembly_handler", "make_text_handler", "overlay_main", "parse_names", "plan_batch",
    "profile_identity", "profile_slug", "publish_photo", "read_profile_cursor",
    "run_profile_checks", "selected_checks", "tick", "validate_background",
    "validate_count", "write_report")  # fmt: skip
