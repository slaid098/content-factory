"""Title generation service capsule."""

from content_factory.services.titles.client import GENERAL_TITLE_RULES
from content_factory.services.titles.frames import extract_frames
from content_factory.services.titles.service import assign_titles
from content_factory.services.titles.text import clean_title, normalize_title_key, validate_title

__all__ = [
    "GENERAL_TITLE_RULES",
    "assign_titles",
    "clean_title",
    "extract_frames",
    "normalize_title_key",
    "validate_title",
]
