"""Verdicts of the page classifier used when search cards never appear."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class CaptchaKind(StrEnum):
    """What a screenshot of a TikTok page shows."""

    CAPTCHA = "captcha"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class CaptchaVerdict:
    """Kind of the page and the score that decided it.

    ``score`` is the Clef score of the winning question. It is ``1.0`` when an
    explicit URL or text marker settled the page without a Clef call, and
    ``0.0`` when Clef is disabled, could not answer or gave no usable answer.
    """

    kind: CaptchaKind
    score: float


__all__ = ["CaptchaKind", "CaptchaVerdict"]
