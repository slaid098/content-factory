"""Generation capsule: media helpers and the DB-backed generation store."""

from content_factory.services.generation import store
from content_factory.services.generation.media import strip_metadata

__all__ = ["store", "strip_metadata"]
