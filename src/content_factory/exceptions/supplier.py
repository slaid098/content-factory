"""Supplier-specific exceptions."""

from __future__ import annotations

from content_factory.exceptions.errors import SupplierError


class PermanentVideoError(SupplierError):
    """Raised when the source video is gone for good and retrying is useless."""


class LlmError(SupplierError):
    """Raised when an LLM endpoint fails or returns an unusable response.

    The message never carries the prompt, the API key, the images or the
    response body; those stay out of logs and error chains.
    """


__all__ = ["LlmError", "PermanentVideoError"]
