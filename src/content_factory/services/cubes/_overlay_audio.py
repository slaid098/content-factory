"""Audio resolution of the overlay cube: external input and music rotation.

The overlay takes its music from an explicit input or from the profile track
list. The rotation list is a durable circular cursor in the operational
database, so the order survives a restart and parallel workers never take the
same position.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.schemas.cubes.overlay import OverlayCubeConfig
from content_factory.services.cubes._local import InputPathError, resolve_input_path
from content_factory.services.cubes._overlay_media import _AudioSpec


class _AudioRotationError(Exception):
    """Raised when the rotation state cannot name the next track of an item."""


def parse_audio_tracks(raw: object) -> tuple[str, ...]:
    """Validate the optional ``audio_tracks`` list of profile tracks."""
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple) or not raw:
        raise CubePermanentError("config.audio_tracks должен быть непустым списком")
    tracks: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
            raise CubePermanentError("config.audio_tracks должен содержать пути треков")
        tracks.append(entry.strip())
    return tuple(tracks)


def parse_rotation_key(raw: object) -> str:
    """Validate the optional rotation state key of the overlay config."""
    if raw is None:
        return "music"
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise CubePermanentError("config.audio_rotation должен быть непустой строкой")
    return raw.strip()


def resolve_video_audio(
    item: CubeItem,
    config: OverlayCubeConfig,
    audio_spec: _AudioSpec | None,
    context: CubeContext,
) -> Path | None:
    """Resolve the external audio path for the requested audio mode."""
    need_music = audio_spec is not None and audio_spec.mode == "music"
    if audio_spec is not None and audio_spec.mode in {"keep", "silent"}:
        return None
    if config.audio_tracks:
        return _rotation_track(item, config, context)
    if config.audio_input is None:
        if need_music:
            raise InputPathError("config.audio.mode=music требует audio_input")
        return None
    raw = item.inputs.get(config.audio_input)
    if raw is None or raw == "":
        if need_music:
            raise InputPathError("config.audio.mode=music требует путь аудио в inputs")
        return None
    path = resolve_input_path(raw, context, label="аудио")
    if not path.is_file():
        raise FileNotFoundError(f"аудиодорожка не найдена: {raw}")
    return path


def _rotation_now(context: CubeContext) -> datetime:
    """Return the pass timestamp bound to the durable state, if any."""
    now = getattr(context.state, "now", None)
    return now if isinstance(now, datetime) else datetime.now(UTC)


def _rotation_track(
    item: CubeItem,
    config: OverlayCubeConfig,
    context: CubeContext,
) -> Path:
    """Pick the next track of the circular rotation through the DB state."""
    tracks = config.audio_tracks
    if len(tracks) == 1:
        return _track_path(tracks[0], context)
    store = getattr(context.state, "audio_rotation", None)
    if store is None:
        raise CubePermanentError("состояние ротации аудио не привязано к базе")
    owner = context.owner_id
    if not isinstance(owner, str) or not owner:
        raise CubePermanentError("кубик overlay требует context.owner_id для ротации аудио")
    connection = store.connection
    try:
        connection.begin()
        index = store.claim(
            profile_id=owner,
            rotation_key=config.audio_rotation,
            track_count=len(tracks),
            item_key=item.key,
            now=_rotation_now(context),
        )
        connection.commit()
    except CubePermanentError:
        connection.rollback()
        raise
    except Exception as ex:  # noqa: BLE001 — DB errors are retryable for the item
        connection.rollback()
        raise _AudioRotationError(f"не удалось выбрать трек ротации: {ex}") from ex
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tracks):
        raise _AudioRotationError("ротация аудио вернула недопустимый индекс трека")
    return _track_path(tracks[index], context)


def _track_path(raw: str, context: CubeContext) -> Path:
    """Resolve one rotation track and prove the file is readable."""
    path = resolve_input_path(raw, context, label="аудио")
    if not path.is_file():
        raise FileNotFoundError(f"аудиодорожка не найдена: {raw}")
    return path


__all__ = ["resolve_video_audio"]
