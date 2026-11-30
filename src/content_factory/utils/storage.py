"""Storage-failure logging shared by services and API routes."""

from __future__ import annotations

from loguru import logger


def log_storage_failure(
    ex: BaseException,
    action: str,
    *,
    subject: str,
    profile_id: str | None = None,
) -> None:
    """Log a failed storage access without the stored values."""
    bound: dict[str, object] = {
        "error": ex,
        "error_type": type(ex).__name__,
    }
    if profile_id is not None:
        bound["profile_id"] = profile_id
    logger.bind(**bound).error("Не удалось {} {}", action, subject)


__all__ = ["log_storage_failure"]
