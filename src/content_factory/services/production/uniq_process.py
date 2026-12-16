"""Shared log-safe output helpers for external uniq subprocesses."""

from __future__ import annotations

import subprocess


def output_text(
    process: subprocess.CompletedProcess[bytes],
    *,
    limit: int,
    stderr_first: bool = False,
) -> str:
    """Return a short, log-safe output of a finished process.

    Args:
        process: Finished subprocess with captured stdout and stderr.
        limit: Maximum number of trailing characters to keep.
        stderr_first: Prefer stderr over stdout when both have bytes.

    Returns:
        Decoded stripped output cut to the last *limit* characters.
    """
    first = process.stderr if stderr_first else process.stdout
    second = process.stdout if stderr_first else process.stderr
    raw = first or second or b""
    text = raw.decode("utf-8", errors="replace").strip()
    return text[-limit:]


__all__ = ["output_text"]
