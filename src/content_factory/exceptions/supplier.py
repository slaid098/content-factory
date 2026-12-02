"""Supplier-specific exceptions."""

from __future__ import annotations

from content_factory.exceptions.errors import SupplierError


class PermanentVideoError(SupplierError):
    """Raised when the source video is gone for good and retrying is useless."""


class BrokenLinkError(PermanentVideoError):
    """Raised when the source link is gone and the row must be rejected."""


class LlmError(SupplierError):
    """Raised when an LLM endpoint fails or returns an unusable response.

    The message never carries the prompt, the API key, the images or the
    response body; those stay out of logs and error chains.
    """


class LlmResponseError(LlmError):
    """Raised when the model answered with a shape the caller cannot read.

    The message names the broken part and never carries the response body.
    The failure policy treats this as a transport-level retry: the next tick
    sends the same request again without a pause or an alert.
    """


__all__ = [
    "BrokenLinkError",
    "LlmError",
    "LlmResponseError",
    "PermanentVideoError",
]
