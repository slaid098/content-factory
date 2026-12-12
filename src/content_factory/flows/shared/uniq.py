"""Engine gate and output root shared by the uniq flows.

Both the automatic canary and the manual shadow must fail before the first
claim when the external engine does not support the CF render contract. The
check and the root creation live here so the two flows keep one behavior and
one error text.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.sources import count_available_sources
from content_factory.exceptions.generator import ProfileError
from content_factory.services.production import preflight


def preflight_reason(settings: GeneratorSettings, names: Sequence[str]) -> str | None:
    """Return why the engine is incompatible, or ``None`` when it is usable."""
    result = preflight(
        settings.uniq_executable,
        profiles=list(names),
        timeout=min(settings.uniq_timeout, 30),
        cwd=settings.uniq_cwd,
    )
    return None if result.ok else result.reason


def ensure_output_root(root: Path, *, subject: str) -> None:
    """Create the flow output root before the first profile directory."""
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as ex:
        raise ProfileError(f"не удалось создать каталог {subject} {root}: {ex}") from ex


def missing_sources(data_dir: Path, profiles: Sequence[tuple[str, str]]) -> list[str]:
    """Return profiles without a single available source copy."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        available = {
            name: count_available_sources(connection, language, name) for name, language in profiles
        }
    finally:
        connection.close()
    return [name for name, _language in profiles if available[name] == 0]


__all__ = ["ensure_output_root", "missing_sources", "preflight_reason"]
