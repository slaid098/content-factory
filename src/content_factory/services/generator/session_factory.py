"""Rental factory that binds every Vast.ai session to the server journal."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.server_journal import ServerJournal
from content_factory.schemas.generator.server import RentProfile
from content_factory.services.generator.vast import VastSession


def _production_sessions(
    data_root: Path,
    run_id: str,
) -> Callable[[RentProfile, GeneratorSettings], VastSession]:
    """Build the rental factory that journals every Vast.ai server."""
    journal = ServerJournal(data_root / DB_DIR / DB_FILENAME)

    def create(profile: RentProfile, settings: GeneratorSettings) -> VastSession:
        return VastSession(profile, settings, journal=journal, run_id=run_id)

    return create


__all__ = ["_production_sessions"]
