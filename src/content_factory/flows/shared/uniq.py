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
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.services.production import preflight
from content_factory.utils.filesystem import read_yaml_mapping
from content_factory.utils.profiles import read_profile_engine_profile


def require_engine_profile(profile: ProfileInfo) -> str:
    """Return the required engine profile of a uniq profile.

    Raises:
        ProfileError: The profile has no ``engine_profile``. Substituting the
            CF id or a hard-coded default is forbidden: the engine knows only
            its own profile ids.
    """
    try:
        data = read_yaml_mapping(profile.dir / "profile.yaml", "profile.yaml")
        return read_profile_engine_profile(data, profile.id)
    except (ProfileError, ValueError) as ex:
        raise ProfileError(f"у uniq-профиля {profile.id} нет engine_profile") from ex


def preflight_reason(
    settings: GeneratorSettings,
    engine_profiles: Sequence[str],
) -> str | None:
    """Return why the engine is incompatible, or ``None`` when it is usable.

    The call takes ``engine_profile`` ids of the uniq profiles, never their CF
    ids: the engine manifest and its ``--profile`` flag know only the former.
    """
    result = preflight(
        settings.uniq_executable,
        engine_profiles=list(engine_profiles),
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


__all__ = ["ensure_output_root", "missing_sources", "preflight_reason", "require_engine_profile"]
