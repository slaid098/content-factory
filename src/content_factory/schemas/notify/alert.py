"""Critical events that may be reported to the operations chat."""

from __future__ import annotations

from enum import StrEnum

ALERT_COOLDOWN = 3600.0
"""Seconds before the same alert kind may be sent again."""


class AlertKind(StrEnum):
    """Kinds of operational problems; each kind has its own cooldown.

    Only problems are listed: a finished job or a successful tick is never an
    alert.
    """

    CAPTCHA_STREAK = "captcha_streak"
    ZERO_PRODUCTION = "zero_production"
    SUPPLIER_CRASH = "supplier_crash"
    NO_QUERIES = "no_queries"
    BITBROWSER_UNAVAILABLE = "bitbrowser_unavailable"
    STORAGE_ERROR = "storage_error"
    ALL_DOWNLOADS_FAILED = "all_downloads_failed"
    STEP_TRIPPED = "step_tripped"
    TITLES_STUCK = "titles_stuck"
    EXTRACTION_DRIFT = "extraction_drift"
    RENT_FAILED = "rent_failed"
    SERVER_KILLED = "server_killed"
    GENERATION_PAUSED = "generation_paused"


__all__ = ["ALERT_COOLDOWN", "AlertKind"]
