"""One anchor candidate read from a TikTok search page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type LinkType = Literal["video", "photo", "other"]


@dataclass(frozen=True, slots=True)
class ProbeCandidate:
    """One visible or hidden anchor of the probed page."""

    href: str
    ref: str | None
    tag: str
    visible: bool
    link_type: LinkType

    @property
    def type(self) -> LinkType:
        """Return the link type under the payload contract name."""
        return self.link_type
