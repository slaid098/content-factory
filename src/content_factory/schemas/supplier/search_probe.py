"""Validated snapshot of one TikTok search-results page."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.supplier.probe_candidate import ProbeCandidate


@dataclass(frozen=True, slots=True)
class SearchProbe:
    """Validated snapshot of one search-results page."""

    url: str
    title: str
    candidates: tuple[ProbeCandidate, ...]
    card_markers: int
    truncated: bool
