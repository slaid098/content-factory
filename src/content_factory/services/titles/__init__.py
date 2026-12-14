"""Title generation service capsule."""

from content_factory.services.titles.client import GENERAL_TITLE_RULES
from content_factory.services.titles.frames import extract_frames
from content_factory.services.titles.service import assign_titles

__all__ = ["GENERAL_TITLE_RULES", "assign_titles", "extract_frames"]
