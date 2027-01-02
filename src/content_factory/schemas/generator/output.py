"""One produced file referenced by the ComfyUI history."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OutputFile:
    """Address of one output file on the ComfyUI server."""

    filename: str
    subfolder: str = ""
    folder_type: str = "output"
