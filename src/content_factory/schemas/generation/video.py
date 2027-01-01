"""One video of a generation order and its timestamps."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class GenVideo:
    """One video of an order with its generation and check timestamps."""

    key: str
    order_id: str
    supplier_id: str
    variant_id: str
    prompt_key: str
    seed: int
    length_frames: int
    status: str
    attempts: int
    server_id: str | None
    prompt_id: str | None
    file_path: str | None
    raw_id: str | None
    reject_reason: str | None
    failure_reason: str | None
    created_at: str
    submitted_at: str | None
    generation_started_at: str | None
    generation_finished_at: str | None
    downloaded_at: str | None
    checked_at: str | None
    size_bytes: int | None
    download_ms: int | None
