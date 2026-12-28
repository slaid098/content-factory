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

    def to_payload(self) -> dict[str, object]:
        """Return the snapshot as a JSON-ready probe payload."""
        return {
            "url": self.url,
            "title": self.title,
            "card_markers": self.card_markers,
            "truncated": self.truncated,
            "candidates": [
                {
                    "href": candidate.href,
                    "ref": candidate.ref,
                    "tag": candidate.tag,
                    "visible": candidate.visible,
                    "type": candidate.link_type,
                }
                for candidate in self.candidates
            ],
        }
