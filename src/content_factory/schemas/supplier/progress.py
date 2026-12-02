"""Counters collected while crawling one search query."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.exceptions.errors import SupplierError


@dataclass(slots=True)
class QueryStats:
    """Counters collected while crawling one search query.

    ``error`` keeps the first real failure behind the error counter, so the
    collector stops the query with the original exception instead of a
    synthetic MCP outage; failures without one, such as an unparsable card
    link, leave it ``None``.
    """

    links_seen: int = 0
    found: int = 0
    duplicates: int = 0
    errors: int = 0
    empty: int = 0
    unavailable: int = 0
    error: SupplierError | None = None


__all__ = ["QueryStats"]
