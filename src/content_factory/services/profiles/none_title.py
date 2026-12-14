"""None title policy: the profile never has a delivered title."""

from __future__ import annotations

from collections.abc import Mapping


class NoneTitle:
    """Return no title for any video of the profile."""

    needs_generation = False
    model: str | None = None
    rules: str | None = None

    def title_for(self, sha256: str, stored: Mapping[str, str]) -> str | None:
        """Return ``None``: a none-profile never names a delivered video."""
        return None
