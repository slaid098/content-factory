"""Local publish cube: copies a media and sidecar pair into stock atomically."""

from __future__ import annotations

import contextlib
import filecmp
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.constants import CONTENT_DIR, DB_DIR, LANGUAGE_CODE_RE, NICHE_CODE_RE
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.cubes.publish import PublishCubeConfig
from content_factory.services.cubes._local import InputPathError, resolve_input_path
from content_factory.services.cubes._shared import _ArtifactError, validate_filename
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import _is_json_value, run_local_batch

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

_FILE_MODE = 0o644
_LOCK_MODE = 0o600
_PUBLISH_LOCK_NAME = "publish.lock"
_CONFIG_KEYS = frozenset({"type", "niche", "language", "profile_id", "origin", "uniq_input"})
_ORIGINS = frozenset({"generation", "uniqueization"})
_DEFAULT_UNIQ_INPUT = "uniq"
_CANONICAL_PROFILE_RE = re.compile(r"profile_([1-9]\d*)")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# ``stock_uniqueization.seed`` follows the engine domain: the whole uint64
# range on PostgreSQL (migration 0022), while SQLite stores a signed 64-bit
# integer. ``copy_index`` is a PostgreSQL INTEGER. Provenance outside the
# engine domain is rejected before any file or row is written; a backend that
# cannot store an accepted uint64 seed fails safely and rolls the pair back.
_SEED_MAX = 2**64 - 1
_COPY_INDEX_MAX = 2**31 - 1
_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".webm", ".mkv"})
_PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def _is_safe_profile_id(profile_id: str) -> bool:
    """Return whether an id is canonical or a safe ``category/name`` pair."""
    if _CANONICAL_PROFILE_RE.fullmatch(profile_id) is not None:
        return True
    if Path(profile_id).is_absolute() or "\\" in profile_id:
        return False
    parts = profile_id.split("/")
    return len(parts) == 2 and all(part not in {"", ".", ".."} for part in parts)


class _PublishItemError(ValueError):
    """One publish item violates a stock or sidecar rule."""


@dataclass(frozen=True, slots=True)
class _Placed:
    """Result of placing one file into the destination directory."""

    stat: os.stat_result
    created: bool


@dataclass(frozen=True, slots=True)
class _UniqProvenance:
    """Validated provenance of one accepted uniqueization copy."""

    copy_id: str
    copy_index: int
    source_sha256: str
    copy_sha256: str
    engine_profile: str
    engine_version: str
    recipe_version: str
    seed: int
    effects: Any
    qc: Mapping[str, Any]
    content_id: Mapping[str, Any]

    def manifest_data(self) -> dict[str, Any]:
        """Return the provenance block stored in the content manifest."""
        return {
            "copy_id": self.copy_id,
            "copy_index": self.copy_index,
            "source_sha256": self.source_sha256,
            "copy_sha256": self.copy_sha256,
            "engine_profile": self.engine_profile,
            "engine_version": self.engine_version,
            "recipe_version": self.recipe_version,
            "seed": self.seed,
            "effects": self.effects,
            "qc": dict(self.qc),
            "content_id": dict(self.content_id),
        }


def _required_text(raw: Mapping[str, Any], name: str) -> str:
    """Return a required non-empty text field of the provenance mapping."""
    value = raw.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _PublishItemError(f"провенанс uniq: нет непустого {name}")
    return value.strip()


def _required_int(
    raw: Mapping[str, Any],
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Return a required integer field inside the database-safe range."""
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _PublishItemError(f"провенанс uniq: {name} должен быть целым числом")
    if minimum is not None and value < minimum:
        raise _PublishItemError(f"провенанс uniq: {name} должен быть не меньше {minimum}")
    if maximum is not None and value > maximum:
        raise _PublishItemError(f"провенанс uniq: {name} должен быть не больше {maximum}")
    return value


def _required_sha256(raw: Mapping[str, Any], name: str) -> str:
    """Return a normalized lowercase SHA-256 field of the provenance."""
    value = raw.get(name)
    if not isinstance(value, str):
        raise _PublishItemError(f"провенанс uniq: нет корректного {name}")
    text = value.strip().lower()
    if _SHA256_RE.fullmatch(text) is None:
        raise _PublishItemError(f"провенанс uniq: нет корректного {name}")
    return text


def _parse_uniq_provenance(raw: object) -> _UniqProvenance:
    """Validate the ``uniq_qc`` mapping before any file or database write."""
    if not isinstance(raw, Mapping):
        raise _PublishItemError("вход uniq должен быть словарём uniq_qc")
    if not raw:
        raise _PublishItemError("вход uniq не содержит провенанса")
    if raw.get("qc_passed") is not True:
        raise _PublishItemError("вход uniq не прошёл QC")
    if "status" in raw and raw.get("status") != "completed":
        raise _PublishItemError(f"вход uniq в статусе {raw.get('status')!r}")
    copy_id = _required_text(raw, "copy_id")
    copy_index = _required_int(raw, "copy_index", minimum=1, maximum=_COPY_INDEX_MAX)
    source_sha256 = _required_sha256(raw, "source_sha256")
    copy_sha256 = _required_sha256(raw, "copy_sha256")
    engine_profile = _required_text(raw, "engine_profile")
    engine_version = _required_text(raw, "engine_version")
    recipe_version = _required_text(raw, "recipe_version")
    seed = _required_int(raw, "seed", minimum=0, maximum=_SEED_MAX)
    effects = raw.get("effects")
    if effects is None or not _is_json_value(effects):
        raise _PublishItemError("провенанс uniq: effects должен быть JSON-значением")
    qc = raw.get("qc")
    if not isinstance(qc, Mapping) or not _is_json_value(qc):
        raise _PublishItemError("провенанс uniq: qc должен быть JSON-объектом")
    content_id = raw.get("content_id")
    if not isinstance(content_id, Mapping) or not _is_json_value(content_id):
        raise _PublishItemError("провенанс uniq: content_id должен быть JSON-объектом")
    for name in ("checked", "available"):
        if not isinstance(content_id.get(name), bool):
            raise _PublishItemError(f"провенанс uniq: content_id.{name} должен быть bool")
    return _UniqProvenance(
        copy_id=copy_id,
        copy_index=copy_index,
        source_sha256=source_sha256,
        copy_sha256=copy_sha256,
        engine_profile=engine_profile,
        engine_version=engine_version,
        recipe_version=recipe_version,
        seed=seed,
        effects=effects,
        qc=qc,
        content_id=content_id,
    )


def _verify_copy_sha256(media: Path, expected: str) -> None:
    """Require the media bytes to match the accepted ``copy_sha256``."""
    from content_factory.db.manifest import file_sha256

    try:
        actual = file_sha256(media)
    except OSError as ex:
        raise _PublishItemError("медиа uniq не читается") from ex
    if actual != expected:
        raise _PublishItemError("copy_sha256 не совпадает с медиа")


def _resolve_profile(
    data_root: Path,
    config: PublishCubeConfig,
) -> Any:
    """Resolve the registered profile for a non-General publication."""
    if config.profile_id is None:
        if config.niche != "general":
            raise _PublishItemError("General требует niche=general")
        if config.type != "video":
            raise _PublishItemError("фото без профиля публиковать запрещено")
        return None
    from content_factory.exceptions.generator import ProfileError
    from content_factory.schemas.content.delivery import ContentType
    from content_factory.services.profiles import get_profile

    try:
        profile = get_profile(data_root, config.profile_id)
    except (ProfileError, OSError) as ex:
        raise _PublishItemError(f"профиль публикации не найден: {config.profile_id}") from ex
    if profile.niche != config.niche:
        raise _PublishItemError("niche не совпадает с профилем")
    if profile.language != config.language:
        raise _PublishItemError("язык не совпадает с профилем")
    if ContentType(config.type) not in profile.outputs:
        raise _PublishItemError("тип публикации не поддерживается профилем")
    return profile


def _title_needs_generation(profile: Any) -> bool:
    """Return whether delivery expects generated titles for this profile."""
    from content_factory.services.profiles import general_title_policy, title_policy

    if profile is None:
        return general_title_policy().needs_generation
    return title_policy(profile.delivery.title).needs_generation


def _validate_title(payload: Mapping[str, Any], config: PublishCubeConfig, profile: Any) -> None:
    """Enforce sidecar title requirements according to the delivery title policy."""
    if config.type != "video" or config.origin != "generation":
        return
    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        raise _PublishItemError("video-сайдкар должен содержать непустой title")
    if not _title_needs_generation(profile):
        return
    from content_factory.services.titles import clean_title, normalize_title_key, validate_title

    cleaned = clean_title(title)
    if not validate_title(cleaned, config.language):
        raise _PublishItemError("title sidecar не прошёл проверку для языка")
    try:
        normalize_title_key(cleaned)
    except ValueError as ex:
        raise _PublishItemError("title sidecar не содержит пригодных символов") from ex


def _publish_payload_data(
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    destination: Path,
    profile: Any,
    sidecar_sha256: str,
    provenance: _UniqProvenance | None = None,
) -> dict[str, Any]:
    """Build manifest data from the sidecar payload and profile metadata."""
    from content_factory.db.manifest import add_publish_metadata

    data = dict(payload)
    data["file"] = destination.name
    add_publish_metadata(
        data,
        content_type=config.type,
        sidecar_sha256=sidecar_sha256,
        width=profile.width if profile is not None else 0,
        height=profile.height if profile is not None else 0,
    )
    if provenance is not None:
        data.update(provenance.manifest_data())
    return data


def _manifest_identity(connection: Any, relative: str) -> str | None:
    """Resolve the stable asset identity for a stock path."""
    from content_factory.db.manifest import ORIGIN_LEGACY
    from content_factory.db.stock import asset_ids

    known = connection.execute(
        "SELECT asset_id, origin FROM content_manifest WHERE path = ?",
        (relative,),
    ).fetchone()
    existing_id = str(known["asset_id"] or "") or None if known is not None else None
    if known is not None and str(known["origin"]) == ORIGIN_LEGACY:
        connection.execute("DELETE FROM content_manifest WHERE path = ?", (relative,))
        known = None
    stock_id = asset_ids(connection, [relative]).get(relative)
    return existing_id if known is not None else (stock_id or existing_id)


def _upsert_uniqueization_row(
    connection: Any,
    relative: str,
    provenance: _UniqProvenance,
    created_at: str,
) -> None:
    """Write the uniqueization metadata of one published stock path."""
    from content_factory.db.stock import upsert_uniqueization
    from content_factory.schemas.stock.uniqueization import StockUniqueization

    upsert_uniqueization(
        connection,
        StockUniqueization(
            path=relative,
            copy_id=provenance.copy_id,
            source_sha256=provenance.source_sha256,
            copy_index=provenance.copy_index,
            copy_sha256=provenance.copy_sha256,
            engine_version=provenance.engine_version,
            recipe_version=provenance.recipe_version,
            seed=provenance.seed,
            effects=provenance.effects,
            qc=provenance.qc,
            created_at=created_at,
        ),
    )


def _upsert_publish_rows(
    connection: Any,
    config: PublishCubeConfig,
    relative: str,
    size: int,
    created_at: str,
    asset_sha256: str,
    payload_data: Mapping[str, Any],
    profile: Any,
    provenance: _UniqProvenance | None = None,
) -> str:
    """Insert or refresh manifest and stock rows in the caller's transaction."""
    from content_factory.db.manifest import ensure_asset
    from content_factory.db.stock import upsert_item
    from content_factory.schemas.content.delivery import ContentType
    from content_factory.schemas.stock.layout import StockFile

    storage_profile_id = profile.id if profile is not None else None
    niche = profile.niche if profile is not None else config.niche
    language = profile.language if profile is not None else config.language
    identity = _manifest_identity(connection, relative)
    manifest = ensure_asset(
        connection,
        relative,
        asset_id=identity,
        asset_sha256=asset_sha256,
        profile_id=storage_profile_id,
        profile_type=profile.profile_type.value if profile is not None else None,
        method=profile.method.value if profile is not None else None,
        theme=niche,
        language=language,
        content_type=config.type,
        origin=config.origin,
        data=dict(payload_data),
        created_at=created_at,
    )
    upsert_item(
        connection,
        StockFile(
            path=Path(relative),
            niche=niche,
            language=language,
            content_type=ContentType(config.type),
            profile_id=storage_profile_id,
        ),
        size,
        created_at,
    )
    connection.execute(
        "UPDATE stock_items SET asset_id = ? WHERE path = ?",
        (manifest.asset_id, relative),
    )
    if provenance is not None:
        _upsert_uniqueization_row(connection, relative, provenance, created_at)
    return manifest.asset_id


def _mapping(value: object) -> Mapping[str, Any] | None:
    """Return a JSON object input or ``None`` when it is absent."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _PublishItemError("провенанс публикации должен быть JSON-объектом")
    return value


def _chain_value(
    key: str,
    payload: Mapping[str, Any],
    inputs: Mapping[str, Any],
    state: Mapping[str, Any],
) -> str | None:
    """Return the first non-empty chain value of one publication."""
    explicit = _mapping(inputs.get("provenance"))
    meta = _mapping(payload.get("meta"))
    claim = _mapping(state.get("claim"))
    for source in (inputs, explicit, claim, meta, payload):
        if source is None:
            continue
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _publication_payload(
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    profile: Any,
    inputs: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the JSON payload of one publication for the provenance table."""
    data: dict[str, Any] = {}
    meta = _mapping(payload.get("meta"))
    if meta is not None:
        data.update(meta)
    explicit = _mapping(inputs.get("provenance"))
    if explicit is not None:
        data.update(explicit)
    data.update({key: value for key, value in payload.items() if key != "meta"})
    data.update(
        {
            "profile_id": profile.id,
            "profile_type": profile.profile_type.value,
            "method": profile.method.value,
            "content_type": config.type,
            "origin": config.origin,
        }
    )
    return data


def _record_provenance(
    connection: Any,
    asset_id: str,
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    profile: Any,
    inputs: Mapping[str, Any],
    state: Mapping[str, Any],
    created_at: str,
) -> None:
    """Store the provenance chain of one profile asset in the caller's transaction."""
    from datetime import datetime

    from content_factory.services.provenance import record_provenance

    record_provenance(
        connection,
        asset_id=asset_id,
        raw_id=_chain_value("raw_id", payload, inputs, state),
        generation_key=_chain_value("generation_key", payload, inputs, state),
        supplier_id=_chain_value("supplier_id", payload, inputs, state),
        variant_id=_chain_value("variant_id", payload, inputs, state),
        payload=_publication_payload(config, payload, profile, inputs),
        now=datetime.fromisoformat(created_at),
    )


def _save_published_title(
    connection: Any,
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    destination: Path,
    created_at: str,
    profile: Any,
) -> None:
    """Store a generated video title when delivery expects generated titles."""
    from content_factory.db.titles import save_title
    from content_factory.services.titles import clean_title, normalize_title_key

    title = payload.get("title")
    if not (
        config.type == "video"
        and config.origin == "generation"
        and isinstance(title, str)
        and title.strip()
        and _title_needs_generation(profile)
    ):
        return
    clean = clean_title(title)
    inserted = save_title(
        connection,
        destination.stem,
        clean,
        normalize_title_key(clean),
        created_at,
        commit=False,
    )
    if not inserted:
        stored = connection.execute(
            "SELECT sha256 FROM titles WHERE sha256 = ?",
            (destination.stem,),
        ).fetchone()
        if stored is None:
            raise _PublishItemError("title уже занят другим элементом")


def _record_published(
    context: CubeContext,
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    destination: Path,
    sidecar_destination: Path,
    profile: Any = None,
    provenance: _UniqProvenance | None = None,
    inputs: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> None:
    """Записать manifest и stock-строку опубликованного элемента в одной транзакции."""
    from datetime import UTC, datetime

    from content_factory.db.manifest import connect_manifest, file_sha256

    data_root = context.data_dir.resolve(strict=False)
    relative = destination.relative_to(data_root).as_posix()
    stat = destination.stat()
    created_at = datetime.now(UTC).isoformat()
    asset_sha256 = file_sha256(destination)
    sidecar_sha256 = file_sha256(sidecar_destination)
    payload_data = _publish_payload_data(
        config,
        payload,
        destination,
        profile,
        sidecar_sha256,
        provenance,
    )
    connection = connect_manifest(data_root)
    try:
        asset_id = _upsert_publish_rows(
            connection,
            config,
            relative,
            stat.st_size,
            created_at,
            asset_sha256,
            payload_data,
            profile,
            provenance,
        )
        if profile is not None:
            _record_provenance(
                connection,
                asset_id,
                config,
                payload,
                profile,
                {} if inputs is None else inputs,
                {} if state is None else state,
                created_at,
            )
        _save_published_title(connection, config, payload, destination, created_at, profile)
        connection.commit()
    finally:
        connection.close()


def _record_or_rollback(
    context: CubeContext,
    config: PublishCubeConfig,
    payload: Mapping[str, Any],
    destination: Path,
    sidecar_destination: Path,
    profile: Any,
    provenance: _UniqProvenance | None,
    created: Sequence[tuple[Path, os.stat_result]],
    inputs: Mapping[str, Any],
    state: Mapping[str, Any],
) -> None:
    """Write the stock rows or remove every newly created file on any failure."""
    try:
        _record_published(
            context,
            config,
            payload,
            destination,
            sidecar_destination,
            profile,
            provenance,
            inputs,
            state,
        )
    except Exception as ex:
        for path, stat in reversed(created):
            _remove_if_same(path, stat)
        if isinstance(ex, _PublishItemError):
            raise
        raise _PublishItemError(f"ошибка записи публикации: {type(ex).__name__}") from ex


def _parse_config(config: Mapping[str, Any]) -> PublishCubeConfig:
    """Validate the stock address and type before item processing."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика publish должен быть словарём")
    unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config кубика publish: неизвестные ключи {', '.join(unknown)}")
    kind = config.get("type")
    if kind not in {"video", "photo"}:
        raise CubePermanentError("config.type кубика publish должен быть video или photo")
    niche = config.get("niche")
    if not isinstance(niche, str) or NICHE_CODE_RE.fullmatch(niche) is None:
        raise CubePermanentError("config.niche кубика publish недопустим")
    language = config.get("language")
    if not isinstance(language, str) or LANGUAGE_CODE_RE.fullmatch(language) is None:
        raise CubePermanentError("config.language кубика publish недопустим")
    raw_profile = config.get("profile_id")
    if raw_profile is not None and (
        not isinstance(raw_profile, str) or not raw_profile or not _is_safe_profile_id(raw_profile)
    ):
        raise CubePermanentError("config.profile_id кубика publish небезопасен")
    if raw_profile is None and niche != "general":
        raise CubePermanentError("General-публикация требует config.niche=general")
    origin = config.get("origin", "generation")
    if not isinstance(origin, str) or origin not in _ORIGINS:
        raise CubePermanentError(
            "config.origin кубика publish должен быть generation или uniqueization"
        )
    uniq_input = config.get("uniq_input", _DEFAULT_UNIQ_INPUT)
    if not isinstance(uniq_input, str) or not uniq_input.strip() or "\x00" in uniq_input:
        raise CubePermanentError("config.uniq_input кубика publish должен быть непустой строкой")
    return PublishCubeConfig(
        type=kind,
        niche=niche,
        language=language,
        profile_id=raw_profile,
        origin=origin,
        uniq_input=uniq_input.strip(),
    )


def _reject_json_constant(value: str) -> Any:
    """Reject non-standard JSON constants such as NaN and Infinity."""
    raise ValueError(f"недопустимая константа JSON: {value}")


def _read_sidecar(path: Path) -> Mapping[str, Any]:
    """Read a sidecar JSON object, rejecting corrupt or non-object files."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as ex:
        raise _PublishItemError("не удалось прочитать sidecar") from ex
    try:
        payload: Any = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as ex:
        raise _PublishItemError("sidecar не является корректным JSON") from ex
    if not isinstance(payload, dict):
        raise _PublishItemError("sidecar должен быть JSON-объектом")
    return payload


def _validate_sidecar(payload: Mapping[str, Any], config: PublishCubeConfig) -> None:
    """Check the sidecar type, language and photo text against config."""
    if "meta" in payload:
        meta = payload.get("meta")
        if not isinstance(meta, Mapping) or not _is_json_value(meta):
            raise _PublishItemError("поле meta sidecar должно быть JSON-объектом")
    if config.type == "video":
        if payload.get("type") != "video":
            raise _PublishItemError("sidecar видео должен иметь type=video")
        language = payload.get("language")
        if not isinstance(language, str) or not language.strip() or language != config.language:
            raise _PublishItemError("язык sidecar не совпадает с config.language")
        return
    text = payload.get("text")
    if "text" in payload and not isinstance(text, str):
        raise _PublishItemError("поле text photo-сайдкара должно быть строкой")
    if "type" in payload and payload.get("type") != "photo":
        raise _PublishItemError("тип sidecar не совпадает с config.type=photo")
    if "language" in payload and payload.get("language") != config.language:
        raise _PublishItemError("язык sidecar не совпадает с config.language")


def _item_paths(
    item: CubeItem,
    context: CubeContext,
) -> tuple[Path, Path]:
    """Resolve the media and sidecar pair and prove they sit together."""
    try:
        media = resolve_input_path(item.inputs.get("media"), context)
        sidecar = resolve_input_path(item.inputs.get("sidecar"), context, label="sidecar")
    except InputPathError as ex:
        raise _PublishItemError(str(ex)) from ex
    if not media.is_file():
        raise _PublishItemError("файл медиа не найден")
    if not media.suffix:
        raise _PublishItemError("у медиа нет расширения")
    if not sidecar.is_file():
        raise _PublishItemError("файл sidecar не найден")
    if sidecar.suffix.lower() != ".json":
        raise _PublishItemError("sidecar должен иметь расширение .json")
    if sidecar.parent != media.parent or sidecar.stem != media.stem:
        raise _PublishItemError("sidecar должен лежать рядом с медиа и иметь тот же stem")
    try:
        validate_filename(media.name)
    except _ArtifactError as ex:
        raise _PublishItemError(str(ex)) from ex
    return media, sidecar


def _destination(
    context: CubeContext,
    config: PublishCubeConfig,
    media_name: str,
) -> tuple[Path, Path]:
    """Build and validate the stock destination pair inside content root."""
    try:
        data_root = context.data_dir.resolve(strict=False)
        content_path = data_root / CONTENT_DIR
        stock_root = content_path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise _PublishItemError(f"не удалось разрешить корень стока: {ex}") from ex
    if stock_root != content_path:
        raise _PublishItemError("каталог стока перенаправлен симлинком")
    expected_dir = stock_root / config.niche / config.language
    try:
        resolved_dir = expected_dir.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise _PublishItemError(f"не удалось разрешить путь стока: {ex}") from ex
    if resolved_dir != expected_dir:
        raise _PublishItemError("каталог публикации перенаправлен симлинком")
    destination = resolved_dir / media_name
    sidecar_destination = destination.with_suffix(".json")
    if destination.parent != resolved_dir or sidecar_destination.parent != resolved_dir:
        raise _PublishItemError("файлы публикации должны лежать прямо в каталоге стока")
    if destination.is_symlink() or sidecar_destination.is_symlink():
        raise _PublishItemError("файл назначения в стоке является симлинком")
    return destination, sidecar_destination


@contextlib.contextmanager
def _publish_lock(context: CubeContext) -> Iterator[None]:
    """Serialize pair publication for one data dir with an exclusive flock."""
    db_dir = context.data_dir / DB_DIR
    try:
        db_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            db_dir / _PUBLISH_LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
            _LOCK_MODE,
        )
    except OSError as ex:
        raise _PublishItemError(f"не удалось открыть lock-файл публикации: {ex}") from ex
    try:
        if fcntl is None:  # pragma: no cover - Windows has no fcntl
            raise _PublishItemError("межпроцессные блокировки требуют fcntl")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except OSError as ex:
            raise _PublishItemError(f"не удалось заблокировать публикацию: {ex}") from ex
        yield
    finally:
        os.close(descriptor)


def _place(source: Path, destination: Path) -> _Placed:
    """Copy one file atomically with mode 0644 or accept its identical twin."""
    descriptor = -1
    temp: Path | None = None
    try:
        if destination.is_symlink():
            raise _PublishItemError("файл назначения в стоке является симлинком")
        if destination.exists():
            return _existing(source, destination)
        descriptor, temp_name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
        temp = Path(temp_name)
        with os.fdopen(descriptor, "wb") as writer:
            descriptor = -1
            with source.open("rb") as reader:
                shutil.copyfileobj(reader, writer)
            os.fchmod(writer.fileno(), _FILE_MODE)
        try:
            os.link(temp, destination)
        except FileExistsError:
            return _existing(source, destination)
        except OSError:
            return _copy_exclusive(temp, source, destination)
        try:
            stat = destination.stat()
        except OSError as ex:
            with contextlib.suppress(OSError):
                destination.unlink(missing_ok=True)
            raise _PublishItemError("не удалось проверить созданный файл стока") from ex
        return _Placed(stat, True)
    except _PublishItemError:
        raise
    except OSError as ex:
        raise _PublishItemError("не удалось записать файл в сток") from ex
    finally:
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        if temp is not None:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)


def _existing(source: Path, destination: Path) -> _Placed:
    """Accept an existing destination only when its bytes match *source*."""
    try:
        if destination.is_symlink():
            raise _PublishItemError("файл назначения в стоке является симлинком")
        if not destination.is_file():
            raise _PublishItemError("место назначения в стоке занято не файлом")
        same = filecmp.cmp(source, destination, shallow=False)
        stat = destination.stat()
    except _PublishItemError:
        raise
    except OSError as ex:
        raise _PublishItemError("не удалось проверить существующий файл стока") from ex
    if not same:
        raise _PublishItemError(f"файл в стоке отличается по содержимому: {destination.name}")
    return _Placed(stat, False)


def _copy_exclusive(temp: Path, source: Path, destination: Path) -> _Placed:
    """Place *temp* at a new *destination* when hard links are unsupported."""
    try:
        writer = destination.open("xb")
    except FileExistsError:
        return _existing(source, destination)
    except OSError as ex:
        raise _PublishItemError("не удалось создать файл стока") from ex
    created: os.stat_result | None = None
    completed = False
    try:
        created = os.fstat(writer.fileno())
        os.fchmod(writer.fileno(), _FILE_MODE)
        with writer, temp.open("rb") as reader:
            shutil.copyfileobj(reader, writer)
        completed = True
        return _Placed(created, True)
    except OSError as ex:
        raise _PublishItemError("не удалось скопировать файл в сток") from ex
    finally:
        with contextlib.suppress(OSError):
            writer.close()
        if not completed:
            if created is not None:
                _remove_if_same(destination, created)
            else:
                with contextlib.suppress(OSError):
                    destination.unlink(missing_ok=True)


def _remove_if_same(path: Path, expected: os.stat_result) -> None:
    """Remove a created destination only while it is still our inode."""
    try:
        current = path.stat()
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось откатить созданный файл стока {}",
            path,
        )


def _publish_pair(
    source_media: Path,
    source_sidecar: Path,
    destination_media: Path,
    destination_sidecar: Path,
) -> list[tuple[Path, os.stat_result]]:
    """Place the pair atomically with rollback of a newly created first file."""
    created: list[tuple[Path, os.stat_result]] = []
    try:
        for source, destination in (
            (source_sidecar, destination_sidecar),
            (source_media, destination_media),
        ):
            placed = _place(source, destination)
            if placed.created:
                created.append((destination, placed.stat))
    except BaseException:
        for path, stat in reversed(created):
            _remove_if_same(path, stat)
        raise
    return created


_PASSPORT = CubePassport(
    name="publish",
    work_type=WorkType.LOCAL,
    description="Публикация пары медиа и JSON-сайдкара в сток с сохранением правил выдачи.",
)


class PublishCube:
    """Local cube that publishes one media+sidecar pair per item into stock."""

    @property
    def passport(self) -> CubePassport:
        """Passport of the local publish cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config, then publish every media+sidecar pair."""
        return run_local_batch(items, config, _parse_config, self._publish_item, context)

    def _publish_item(
        self,
        item: CubeItem,
        config: PublishCubeConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Validate one item and publish its pair into the stock directory."""
        try:
            media, sidecar = _item_paths(item, context)
            if media.with_suffix(".json") != sidecar:
                raise _PublishItemError("имя sidecar должно совпадать с именем медиа")
            allowed = _VIDEO_SUFFIXES if config.type == "video" else _PHOTO_SUFFIXES
            if media.suffix.lower() not in allowed:
                raise _PublishItemError(
                    f"расширение медиа {media.suffix.lower()} не соответствует type={config.type}"
                )
            if config.type == "photo" and config.profile_id is None:
                raise _PublishItemError("фото без профиля публиковать запрещено")
            if config.origin not in _ORIGINS:
                raise _PublishItemError(f"неизвестный origin: {config.origin}")
            provenance: _UniqProvenance | None = None
            if config.origin == "uniqueization":
                provenance = _parse_uniq_provenance(item.inputs.get(config.uniq_input))
                _verify_copy_sha256(media, provenance.copy_sha256)
            payload = _read_sidecar(sidecar)
            _validate_sidecar(payload, config)
            profile = _resolve_profile(context.data_dir.resolve(strict=False), config)
            _validate_title(payload, config, profile)
            destination_media, destination_sidecar = _destination(context, config, media.name)
            destination_media.parent.mkdir(parents=True, exist_ok=True)
            with _publish_lock(context):
                destination_media, destination_sidecar = _destination(context, config, media.name)
                created = _publish_pair(media, sidecar, destination_media, destination_sidecar)
                _record_or_rollback(
                    context,
                    config,
                    payload,
                    destination_media,
                    destination_sidecar,
                    profile,
                    provenance,
                    created,
                    item.inputs,
                    item.state,
                )
        except _PublishItemError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason=f"ошибка записи публикации: {type(ex).__name__}",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={
                "media": str(destination_media),
                "sidecar": str(destination_sidecar),
            },
        )


__all__ = ["PublishCube"]
