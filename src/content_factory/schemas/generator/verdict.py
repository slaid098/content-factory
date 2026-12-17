"""Shared formatting of LLM verdict summaries."""

from __future__ import annotations


def verdict_summary(label: str, score: int, failed: tuple[str, ...]) -> str:
    """Return a one-line verdict for logs and error messages."""
    if not failed:
        return f"{label} {score}/100: принято"
    return f"{label} {score}/100: отклонено ({', '.join(failed)})"


__all__ = ["verdict_summary"]
