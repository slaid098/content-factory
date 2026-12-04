"""Type-data of the read-only text quality report.

The report joins accepted text cards with their published title and item
status. Rows come from the database door; this module only describes their
shape and the rendered report, so both the database layer and the pure
renderer can depend on it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TextReportRow:
    """One accepted card joined with its published title and item status."""

    stock_stem: str
    title: str | None
    score: int | None
    scores: Mapping[str, int]
    failed: tuple[str, ...]
    writer_model: str
    judge_model: str | None
    prompt_sha256: str
    rubric_sha256: str | None
    created_at: str
    text_json: str


@dataclass(frozen=True, slots=True)
class ReportItem:
    """One reported card ready for text or JSON rendering."""

    stock_stem: str
    title: str | None
    score: int | None
    scores: Mapping[str, int]
    failed: tuple[str, ...]
    writer_model: str
    judge_model: str | None
    prompt_sha256: str
    rubric_sha256: str | None
    created_at: str
    blocks: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class TextReport:
    """Newest accepted cards of one profile."""

    profile: str
    items: tuple[ReportItem, ...]


__all__ = ["ReportItem", "TextReport", "TextReportRow"]
