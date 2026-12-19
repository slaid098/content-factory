"""Uniqueization metadata of one stock copy and its delivery sidecar."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Uniqueization:
    """Engine-owned identity of one logical uniq copy.

    The values come from the validated result of the external engine and the
    claim that produced the copy. ``copy_sha256`` is not part of the identity:
    it describes the published bytes and is computed at stock publication.
    """

    copy_id: str
    source_sha256: str
    copy_index: int
    engine_version: str
    recipe_version: str
    seed: int
    effects: Any
    qc: Any
    source_path: str = ""


@dataclass(frozen=True, slots=True)
class StockUniqueization:
    """One ``stock_uniqueization`` row keyed by a relative stock path."""

    path: str
    copy_id: str
    source_sha256: str
    copy_index: int
    copy_sha256: str
    engine_version: str
    recipe_version: str
    seed: int
    effects: Any
    qc: Any
    created_at: str

    def sidecar(self) -> dict[str, object]:
        """Return the top-level ``uniqueization`` block of a delivery sidecar."""
        return {
            "copy_id": self.copy_id,
            "engine_version": self.engine_version,
            "recipe_version": self.recipe_version,
            "seed": self.seed,
            "effects": self.effects,
            "qc": self.qc,
            "hashes": {
                "source_sha256": self.source_sha256,
                "copy_sha256": self.copy_sha256,
            },
        }

    def provenance(self) -> dict[str, object]:
        """Return the flat provenance snapshot of a delivered uniq copy."""
        return {
            "copy_id": self.copy_id,
            "source_sha256": self.source_sha256,
            "copy_index": self.copy_index,
            "copy_sha256": self.copy_sha256,
            "engine_version": self.engine_version,
            "recipe_version": self.recipe_version,
            "seed": self.seed,
            "effects": self.effects,
            "qc": self.qc,
            "created_at": self.created_at,
        }


def copy_id_for(
    profile: str,
    source_sha256: str,
    copy_index: int,
    engine_version: str,
    recipe_version: str,
) -> str:
    """Return the deterministic id of one logical uniq copy.

    ``request_id``, the archive entry number and the stock path are not part of
    the formula, so a repeated publication of the same logical copy keeps its
    id while a different profile, source, copy index or engine version gets a
    different one.

    Args:
        profile: Canonical profile name such as ``dating/profile_1``.
        source_sha256: Lowercase SHA-256 of the profile source.
        copy_index: One-based logical copy index of the source.
        engine_version: Version of the engine that rendered the copy.
        recipe_version: Version of the engine recipe.

    Returns:
        Lowercase SHA-256 of the canonical identity parts.
    """
    payload = "\0".join(
        (
            str(profile),
            str(source_sha256),
            str(copy_index),
            str(engine_version),
            str(recipe_version),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = ["StockUniqueization", "Uniqueization", "copy_id_for"]
