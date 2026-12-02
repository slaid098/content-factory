"""Counters collected while crawling one search query."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class QueryStats:
    """Counters collected while crawling one search query."""

    links_seen: int = 0
    found: int = 0
    duplicates: int = 0
    errors: int = 0
    empty: int = 0
    unavailable: int = 0


__all__ = ["QueryStats"]
