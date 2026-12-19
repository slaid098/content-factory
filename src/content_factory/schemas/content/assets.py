"""HTTP response body of the content asset lookup endpoint."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ContentAsset(BaseModel):
    """Production manifest of one stock asset with its source generation."""

    model_config = ConfigDict(frozen=True)

    asset_id: str
    path: str
    asset_sha256: str
    profile_id: str | None
    profile_type: str | None
    method: str | None
    theme: str
    language: str
    content_type: str
    origin: str
    created_at: str
    expires_at: str
    data: dict[str, object]
    generation: dict[str, object] | None = None
