"""Stock publication of finished generator videos and photo posts."""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.constants import (
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
    LANGUAGE_CODE_RE,
    NICHE_CODE_RE,
)
from content_factory.db.connection import connect, connect_readonly
from content_factory.db.errors import DatabaseError
from content_factory.db.generator_prompts import find_prompt as find_scene_prompt
from content_factory.db.generator_texts import load_text
from content_factory.db.lock import DELIVERY_LOCK, lock_path, locked
from content_factory.db.manifest import (
    ORIGIN_GENERATION,
    ORIGIN_UNIQUEIZATION,
    add_publish_metadata,
    ensure_asset,
)
from content_factory.db.stock import upsert_uniqueization
from content_factory.db.uniq import COMPLETED, read_claim_by_item
from content_factory.db.uniq_qc import PASSED as QC_PASSED
from content_factory.db.uniq_qc import invalidate_passed, read_qc
from content_factory.exceptions.errors import LockError
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.generator.prompt import PromptProvenance
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.uniq import UniqResult, supports_schema_version
from content_factory.schemas.profiles.registry import content_type_of
from content_factory.schemas.stock.uniqueization import (
    StockUniqueization,
    Uniqueization,
    copy_id_for,
)
from content_factory.services.generator.profiles import _Profile, profile_niche

if TYPE_CHECKING:
    from content_factory.db.uniq import UniqClaim
    from content_factory.db.uniq_qc import UniqQc
    from content_factory.schemas.database.port import Connection, Row

_STOCK_FILE_MODE = 0o644
_UNIQ_PRODUCER = "uniq"


@dataclass(frozen=True, slots=True)
class _Placed:
    """Result of placing one stock file."""

    stat: os.stat_result
    created: bool


def publish_copy(profile: _Profile, item: QueueItem, final: Path, data_root: Path) -> Path:
    """Publish one assembled item and record uniq metadata when it has one.

    A uniq item keeps the validated result of its claim in the operational
    database. The media link and the metadata row are committed under the
    delivery lock, so a concurrent delivery either sees both or neither. Items
    of other producers keep the previous publication path unchanged. Every
    item gets a manifest after its final file appears; the generation row
    names the run, the card and the accepted text when they are known.
    """
    if item.producer != _UNIQ_PRODUCER:
        return publish_stock(profile, final, data_root, item=item)
    uniqueization = _claim_uniqueization(item, data_root)
    return publish_stock(
        profile,
        final,
        data_root,
        uniqueization=uniqueization,
        item=item,
    )


def publish_stock(
    profile: _Profile,
    final: Path,
    data_root: Path,
    *,
    uniqueization: Uniqueization | None = None,
    item: QueueItem | None = None,
) -> Path:
    """Publish one final video into ``content/<niche>/<language>/``.

    A hard link keeps the video in ``generated/`` without spending disk space.
    When linking is impossible, the file is copied into a hidden temporary file
    next to the destination and linked under its stock name only after the copy
    is complete. On a filesystem without hard links the stock name appears
    before the copy finishes, but an existing file is still never overwritten.
    A copied stock file gets mode ``0644`` so the partner can read it. An
    existing stock file with the same content means the video was already
    published and is not an error; different content is a publication error.
    The niche and the language are validated again here, and the resolved
    destination must stay inside the stock root, so a malformed profile cannot
    write anywhere else.

    With *uniqueization* the media link, the metadata row and the manifest of
    the stock path are committed while the delivery lock is held. The row keeps
    the first ``created_at`` and the deterministic ``copy_id`` of the logical
    copy, so a repeated publication of the same content changes nothing.

    Args:
        profile: Profile that produced the video; an empty niche falls back
            to the profile category.
        final: Finished mp4 inside the run ``final`` directory.
        data_root: Root ``app_data`` directory.
        uniqueization: Engine identity of a uniq copy, or ``None`` for stock
            that gets its generation provenance.
        item: Journal row of the published item when the caller has one.

    Returns:
        Path of the published stock file.

    Raises:
        GeneratorError: The niche or language is invalid, the destination
            escapes the stock root, the stock file has different content, the
            destination cannot be created, neither linking nor copying
            succeeded, or the manifest cannot be stored.
    """
    destination = _stock_path(profile, final.name, data_root)
    if uniqueization is not None:
        _publish_with_metadata(profile, final, destination, data_root, uniqueization)
        return destination
    placed = _place(final, destination)
    try:
        _record_generation(profile, final, destination, data_root, item)
    except GeneratorError:
        if placed.created:
            _remove_if_same(destination, placed.stat)
        raise
    return destination


def publish_photo(profile: _Profile, final: Path, data_root: Path) -> Path:
    """Publish a photo and its text sidecar as one stock pair.

    The text sidecar is placed first and the photo last, so a published photo
    is never without its text. Each file is handled on its own: a file that is
    already published with the same content is accepted, a different file at
    its destination is an error. On a filesystem with hard links each name
    appears only after its copy is complete; without hard links a name appears
    before its copy finishes, but an existing file is still never overwritten.
    Copied stock files get mode ``0644`` so the partner can read them. When the
    photo cannot be placed, a sidecar created by this call is removed, but only
    while it is still the inode this call created, so a file replaced by
    someone else is never deleted. The source files stay in ``generated/``.

    After both files appear, the photo gets a manifest with the hash of its
    text sidecar and the generation parameters that are actually available.

    Args:
        profile: Profile that produced the photo.
        final: Finished JPEG inside the run ``final`` directory.
        data_root: Root ``app_data`` directory.

    Returns:
        Path of the published stock photo.

    Raises:
        GeneratorError: The sidecar is missing, the niche or language is
            invalid, a destination escapes the stock root or holds different
            content, either file cannot be linked or copied, or the manifest
            cannot be stored.
    """
    sidecar = final.with_suffix(".json")
    if not sidecar.is_file():
        raise GeneratorError(f"не удалось положить в сток: нет текста поста {sidecar}")
    destination = _stock_path(profile, final.name, data_root)
    sidecar_destination = _stock_path(profile, sidecar.name, data_root)
    sidecar_placed = _place(sidecar, sidecar_destination)
    try:
        photo_placed = _place(final, destination)
    except GeneratorError:
        if sidecar_placed.created:
            _remove_if_same(sidecar_destination, sidecar_placed.stat)
        raise
    try:
        _record_photo(profile, final, destination, data_root)
    except GeneratorError:
        if photo_placed.created:
            _remove_if_same(destination, photo_placed.stat)
        if sidecar_placed.created:
            _remove_if_same(sidecar_destination, sidecar_placed.stat)
        raise
    return destination


def _publish_with_metadata(
    profile: _Profile,
    final: Path,
    destination: Path,
    data_root: Path,
    uniqueization: Uniqueization,
) -> None:
    """Place the media and commit its metadata and manifest under the lock."""
    relative = _relative_stock_path(destination, data_root)
    created_at = datetime.now(UTC).isoformat()
    copy_sha256 = _sha256_file(final)
    try:
        with locked(lock_path(data_root / DB_DIR, DELIVERY_LOCK)):
            placed = _place(final, destination)
            try:
                _write_uniqueization_manifest(
                    data_root,
                    relative,
                    profile,
                    uniqueization,
                    copy_sha256,
                    created_at,
                )
            except (DatabaseError, OSError) as ex:
                if placed.created:
                    _remove_if_same(destination, placed.stat)
                raise GeneratorError(_manifest_error(destination)) from ex
    except LockError as ex:
        raise GeneratorError(_manifest_error(destination)) from ex


def _write_uniqueization_manifest(
    data_root: Path,
    relative: str,
    profile: _Profile,
    uniqueization: Uniqueization,
    copy_sha256: str,
    created_at: str,
) -> None:
    """Write the uniq metadata row and content manifest in one transaction."""
    record = StockUniqueization(
        path=relative,
        copy_id=uniqueization.copy_id,
        source_sha256=uniqueization.source_sha256,
        copy_index=uniqueization.copy_index,
        copy_sha256=copy_sha256,
        engine_version=uniqueization.engine_version,
        recipe_version=uniqueization.recipe_version,
        seed=uniqueization.seed,
        effects=uniqueization.effects,
        qc=uniqueization.qc,
        created_at=created_at,
    )
    connection = connect(data_root / DB_DIR / DB_FILENAME)
    try:
        upsert_uniqueization(connection, record)
        source_asset_id = _source_asset_id(
            connection,
            uniqueization.source_path,
            uniqueization.source_sha256,
        )
        ensure_asset(
            connection,
            relative,
            asset_sha256=copy_sha256,
            profile_id=profile.name,
            profile_type=profile.profile_type.value,
            method=profile.method.value,
            theme=profile_niche(profile),
            language=profile.language,
            content_type=content_type_of(profile.profile_type).value,
            origin=ORIGIN_UNIQUEIZATION,
            data=_uniqueization_data(
                profile,
                uniqueization,
                copy_sha256,
                source_asset_id=source_asset_id,
            ),
            created_at=created_at,
        )
        connection.commit()
    finally:
        connection.close()


def _record_generation(
    profile: _Profile,
    final: Path,
    destination: Path,
    data_root: Path,
    item: QueueItem | None,
) -> None:
    """Write the generation manifest of a published final file."""
    relative = _relative_stock_path(destination, data_root)
    try:
        connection = connect(data_root / DB_DIR / DB_FILENAME)
        try:
            data = _generation_data(connection, final, item)
            ensure_asset(
                connection,
                relative,
                asset_sha256=_sha256_file(destination),
                profile_id=profile.name,
                profile_type=profile.profile_type.value,
                method=profile.method.value,
                theme=profile_niche(profile),
                language=profile.language,
                content_type=content_type_of(profile.profile_type).value,
                origin=ORIGIN_GENERATION,
                data=data,
                created_at=datetime.now(UTC).isoformat(),
            )
            connection.commit()
        finally:
            connection.close()
    except (DatabaseError, OSError) as ex:
        raise GeneratorError(_manifest_error(destination)) from ex


def _record_photo(
    profile: _Profile,
    final: Path,
    destination: Path,
    data_root: Path,
) -> None:
    """Write the photo manifest with its sidecar hash and known parameters."""
    relative = _relative_stock_path(destination, data_root)
    sidecar = destination.with_suffix(".json")
    try:
        sidecar_sha256 = _sha256_file(sidecar)
        connection = connect(data_root / DB_DIR / DB_FILENAME)
        try:
            data = add_publish_metadata(
                _generation_data(connection, final, None),
                content_type="photo",
                sidecar_sha256=sidecar_sha256,
                width=profile.width,
                height=profile.height,
            )
            ensure_asset(
                connection,
                relative,
                asset_sha256=_sha256_file(destination),
                profile_id=profile.name,
                profile_type=profile.profile_type.value,
                method=profile.method.value,
                theme=profile_niche(profile),
                language=profile.language,
                content_type=content_type_of(profile.profile_type).value,
                origin=ORIGIN_GENERATION,
                data=data,
                created_at=datetime.now(UTC).isoformat(),
            )
            connection.commit()
        finally:
            connection.close()
    except (DatabaseError, OSError) as ex:
        raise GeneratorError(_manifest_error(destination)) from ex


def _source_asset_id(
    connection: Connection,
    source_path: str,
    source_sha256: str,
) -> str | None:
    """Return the manifest identity of the source asset when it exists."""
    if not source_path or not source_sha256:
        return None
    row = connection.execute(
        """
        SELECT asset_id, expires_at FROM content_manifest
        WHERE path = ? AND asset_sha256 = ?
        """,
        (source_path, source_sha256),
    ).fetchone()
    if row is None or not _manifest_is_live(row["expires_at"]):
        return None
    asset_id = str(row["asset_id"] or "").strip()
    return asset_id or None


def _manifest_is_live(expires_at: object) -> bool:
    """Return whether the stored manifest deadline is still in the future."""
    try:
        moment = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment > datetime.now(UTC)


def _uniqueization_data(
    profile: _Profile,
    uniqueization: Uniqueization,
    copy_sha256: str,
    *,
    source_asset_id: str | None = None,
) -> dict[str, object]:
    """Build the provenance document of a published uniq copy."""
    data: dict[str, object] = {
        "copy_id": uniqueization.copy_id,
        "copy_index": uniqueization.copy_index,
        "source_sha256": uniqueization.source_sha256,
        "copy_sha256": copy_sha256,
        "engine_profile": profile.engine_profile,
        "engine_version": uniqueization.engine_version,
        "recipe_version": uniqueization.recipe_version,
        "seed": uniqueization.seed,
        "effects": uniqueization.effects,
        "qc": uniqueization.qc,
    }
    if source_asset_id:
        data["source_asset_id"] = source_asset_id
    return data


@dataclass(frozen=True, slots=True)
class _RunRef:
    """Run, profile and file that produced a final media file."""

    run_id: str | None
    profile: str | None
    file: str


def _generation_data(
    connection: Connection,
    final: Path,
    item: QueueItem | None,
) -> dict[str, object]:
    """Build the generation provenance that is actually available.

    The journal row and the accepted text row are added when the item or the
    run meta sidecar identifies them. Missing values are omitted instead of
    invented: a direct publication without a run still gets a manifest with
    its file name.
    """
    meta = _run_meta(final)
    ref = _run_ref(item, meta, final)
    data: dict[str, object] = {"file": ref.file}
    if ref.run_id is not None:
        data["run_id"] = ref.run_id
    row = _journal_row(connection, ref)
    if row is not None:
        if row["look_id"] is not None:
            data["look_id"] = str(row["look_id"])
        if row["seed"] is not None:
            data["seed"] = int(row["seed"])
        if row["prompt_id"] is not None:
            data["prompt_id"] = str(row["prompt_id"])
        prompt = _scene_prompt(connection, ref, row)
        if prompt is not None:
            data["scene_prompt"] = prompt.prompt
            data["attempt"] = prompt.attempt
            data["attempt_seed"] = prompt.seed
            if prompt.negative_prompt:
                data["negative_prompt"] = prompt.negative_prompt
    provenance = _text_provenance(connection, ref)
    if provenance is None and meta is not None:
        provenance = meta
    if provenance is not None:
        data["text_provenance"] = provenance
    return data


def _journal_row(connection: Connection, ref: _RunRef) -> Row | None:
    """Read the journal identity of a run item when all its keys are known."""
    if ref.run_id is None or ref.profile is None:
        return None
    return connection.execute(
        """
        SELECT look_id, seed, prompt_id, attempt FROM generator_items
        WHERE run_id = ? AND profile = ? AND file = ?
        """,
        (ref.run_id, ref.profile, ref.file),
    ).fetchone()


def _scene_prompt(
    connection: Connection,
    ref: _RunRef,
    row: Row,
) -> PromptProvenance | None:
    """Read the prompt provenance of the accepted journal attempt."""
    prompt_id = row["prompt_id"]
    if ref.run_id is None or ref.profile is None or prompt_id is None:
        return None
    prompt_key = str(prompt_id).strip()
    if not prompt_key:
        return None
    attempt = None if row["attempt"] is None else int(row["attempt"])
    return find_scene_prompt(
        connection,
        ref.run_id,
        ref.profile,
        ref.file,
        prompt_key,
        attempt=attempt,
    )


def _text_provenance(connection: Connection, ref: _RunRef) -> dict[str, object] | None:
    """Read the accepted text row of a run item when it exists."""
    if ref.run_id is None or ref.profile is None:
        return None
    stored = load_text(connection, ref.run_id, ref.profile, ref.file)
    return None if stored is None else dict(asdict(stored))


def _run_ref(
    item: QueueItem | None,
    meta: dict[str, object] | None,
    final: Path,
) -> _RunRef:
    """Resolve the run identity from the journal item or the meta sidecar."""
    if item is not None:
        return _RunRef(item.run_id, item.profile, item.file)
    if meta is None:
        return _RunRef(None, None, final.name)
    run_id = meta.get("run_id")
    profile = meta.get("profile")
    file = meta.get("file")
    return _RunRef(
        None if run_id is None else str(run_id),
        None if profile is None else str(profile),
        final.name if file is None else str(file),
    )


def _run_meta(final: Path) -> dict[str, object] | None:
    """Read the text provenance sidecar of a final file when it exists."""
    if final.parent.name != "final":
        return None
    path = final.parent.parent / "text" / f"{final.stem}.meta.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in parsed.items()}


def _manifest_error(destination: Path) -> str:
    """Return the user-facing text of a failed manifest write."""
    return f"не удалось записать манифест контента: {destination}"


def _withdraw_qc_pass(db_path: Path, claim: UniqClaim, reason: str) -> GeneratorError:
    """Withdraw a stale QC pass and return the publication error.

    A passed row is terminal for the QC worker, but the stock gate hashes the
    artifact again. When the bytes changed after the pass, the artifact must go
    back to the queue instead of waiting forever on an assembly that can never
    publish it. A failed withdrawal is logged and the publication still stops.
    """
    try:
        connection = connect(db_path)
        try:
            invalidate_passed(
                connection,
                profile_id=claim.profile_id,
                source_path=claim.source_path,
                copy_index=claim.copy_index,
                reason=reason,
                now=datetime.now(UTC),
            )
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        logger.bind(
            profile_id=claim.profile_id,
            file=claim.item,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("QC uniq не удалось вернуть на повторную проверку")
    return GeneratorError(reason)


def _verify_checked_bytes(
    db_path: Path,
    item: str,
    claim: UniqClaim,
    qc: UniqQc,
    result_json: str,
) -> None:
    """Block publication unless the checked bytes are still in place.

    Raises:
        GeneratorError: The published MP4 or the result sidecar changed after
            the independent QC pass.
    """
    if claim.output_sha256 is None or qc.output_sha256 != claim.output_sha256:
        raise _withdraw_qc_pass(
            db_path,
            claim,
            f"output_sha256 QC не совпадает с claim: {item}",
        )
    if claim.published_path is None:
        raise _withdraw_qc_pass(
            db_path,
            claim,
            f"нет опубликованного MP4 uniq для {item}",
        )
    try:
        digest = _sha256_file(Path(claim.published_path))
    except OSError as ex:
        raise _withdraw_qc_pass(
            db_path,
            claim,
            f"опубликованный MP4 uniq не читается: {item}",
        ) from ex
    if digest != claim.output_sha256:
        raise _withdraw_qc_pass(
            db_path,
            claim,
            f"output_sha256 не совпадает с MP4: {item}",
        )
    result_digest = hashlib.sha256(result_json.encode("utf-8")).hexdigest()
    if qc.result_sha256 != result_digest:
        raise _withdraw_qc_pass(
            db_path,
            claim,
            f"result uniq заменён после QC: {item}",
        )


def _uniqueization(claim: UniqClaim, item: str, result_json: str) -> Uniqueization:
    """Build the stock metadata of the checked engine result.

    Raises:
        GeneratorError: The stored result does not match the engine contract.
    """
    try:
        result = UniqResult.model_validate_json(result_json)
    except ValueError as ex:
        raise GeneratorError(f"результат uniq не соответствует контракту: {item}") from ex
    if not supports_schema_version(result.schema_version):
        raise GeneratorError(f"результат uniq с несовместимой schema_version: {item}")
    engine_version = str(result.engine_version or "").strip()
    recipe_version = str(result.recipe_version or "").strip()
    if not engine_version or not recipe_version or result.seed is None:
        raise GeneratorError(f"результат uniq без обязательных полей: {item}")
    return Uniqueization(
        copy_id=copy_id_for(
            claim.profile_id,
            claim.source_sha256,
            claim.copy_index,
            engine_version,
            recipe_version,
        ),
        source_sha256=claim.source_sha256,
        copy_index=claim.copy_index,
        engine_version=engine_version,
        recipe_version=recipe_version,
        seed=result.seed,
        effects=result.effects,
        qc=result.qc,
        source_path=claim.source_path,
    )


def _claim_uniqueization(item: QueueItem, data_root: Path) -> Uniqueization:
    """Read the validated result of the claim that produced *item*.

    The stock row is the last gate: a copy may leave the workflow only when its
    independent QC row passed and the published MP4 still has the exact hash
    that row checked. A stale or replaced artifact blocks publication.

    Raises:
        GeneratorError: The claim or its result is missing, the QC gate has not
            passed, or the stored result no longer matches the engine contract
            or the checked bytes.
    """
    db_path = data_root / DB_DIR / DB_FILENAME
    try:
        connection = connect_readonly(db_path)
    except (OSError, DatabaseError) as ex:
        raise GeneratorError(_metadata_error(Path(item.file))) from ex
    try:
        claim = read_claim_by_item(connection, item.profile, item.run_id, item.file)
        if claim is None:
            qc = None
        else:
            qc = read_qc(
                connection,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
            )
    finally:
        connection.close()
    if claim is None or claim.status != COMPLETED or claim.result_json is None:
        raise GeneratorError(f"нет результата uniq для {item.file}")
    if qc is None or qc.status != QC_PASSED:
        raise GeneratorError(f"QC uniq не пройден для {item.file}")
    _verify_checked_bytes(db_path, item.file, claim, qc, claim.result_json)
    return _uniqueization(claim, item.file, claim.result_json)


def _relative_stock_path(destination: Path, data_root: Path) -> str:
    """Return the relative POSIX stock path stored in the metadata table.

    Raises:
        GeneratorError: The destination is outside the data root.
    """
    try:
        return destination.relative_to(data_root.resolve()).as_posix()
    except ValueError as ex:
        raise GeneratorError(_metadata_error(destination)) from ex


def _sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _metadata_error(destination: Path) -> str:
    """Return the user-facing text of a failed metadata write."""
    return f"не удалось записать metadata uniq в сток: {destination}"


def _stock_path(profile: _Profile, name: str, data_root: Path) -> Path:
    """Return a validated destination inside the stock root.

    An existing file is accepted by :func:`_place` only when its content
    matches the source; the path itself is still checked against the root.

    Raises:
        GeneratorError: The niche or language is invalid, the destination
            escapes the stock root or its directory cannot be created.
    """
    niche = profile_niche(profile)
    if (
        NICHE_CODE_RE.fullmatch(niche) is None
        or LANGUAGE_CODE_RE.fullmatch(profile.language) is None
    ):
        raise GeneratorError(
            "не удалось положить в сток: недопустимая ниша или язык профиля "
            f"{niche!r}/{profile.language!r}"
        )
    stock_root = (data_root / CONTENT_DIR).resolve()
    destination = (stock_root / niche / profile.language / name).resolve()
    if not destination.is_relative_to(stock_root):
        raise GeneratorError(_publish_error(destination))
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    return destination


def _place(source: Path, destination: Path) -> _Placed:
    """Link *source* to *destination* or accept an identical existing file.

    The returned stat describes the inode that now holds the destination name.
    When a hard link is impossible, the source is copied into an exclusive
    temporary file in the destination directory and linked under its final name
    only after the copy is complete; the final name never receives a partial
    file and never replaces an existing one. An existing destination with the
    same content is treated as already published; different content raises.

    Args:
        source: Finished file inside the run ``final`` directory.
        destination: Stock path of the file.

    Returns:
        Stat of the inode at *destination* and whether this call created it.

    Raises:
        GeneratorError: The source cannot be read, the destination holds
            different content, or neither linking nor copying succeeded.
    """
    try:
        created = source.stat()
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    try:
        os.link(source, destination)
    except FileExistsError:
        return _existing(source, destination)
    except OSError:
        return _copy_exclusive(source, destination)
    return _Placed(created, True)


def _existing(source: Path, destination: Path) -> _Placed:
    """Accept an existing destination only when it equals *source*.

    Raises:
        GeneratorError: The destination is unreadable or has other content.
    """
    try:
        current = destination.stat()
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    try:
        same = filecmp.cmp(source, destination, shallow=False)
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    if not same:
        raise GeneratorError(_publish_error(destination))
    return _Placed(current, False)


def _copy_exclusive(source: Path, destination: Path) -> _Placed:
    """Copy *source* into a temporary file and place it at *destination*.

    The temporary copy is made readable by the partner (``0644``) regardless
    of the source mode or the process umask, and a hard link then makes the
    destination name appear atomically. On a filesystem without hard links the
    temporary file is copied into an exclusively created destination: there
    the name appears before the copy is complete, but an existing file is
    still never overwritten. The temporary file is removed in every case.

    Args:
        source: Finished file inside the run ``final`` directory.
        destination: Stock path of the file.

    Returns:
        Stat of the inode placed at *destination*.

    Raises:
        GeneratorError: The source cannot be read, the temporary file cannot
            be written, or the destination holds different content.
    """
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp"
        )
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    temp = Path(temp_name)
    try:
        created = _fill_temp(source, fd, destination)
        try:
            os.link(temp, destination)
        except FileExistsError:
            return _existing(source, destination)
        except OSError:
            return _copy_into_new_inode(temp, destination)
        return _Placed(created, True)
    finally:
        _remove(temp)


def _fill_temp(source: Path, fd: int, destination: Path) -> os.stat_result:
    """Fill a ``mkstemp`` descriptor from *source* and make it stock-readable.

    The descriptor is closed on every path, including a failed ``os.fdopen``.

    Args:
        source: Finished file inside the run ``final`` directory.
        fd: Open descriptor of the temporary file.
        destination: Final stock path, used in error messages.

    Returns:
        Stat of the temporary inode taken before copying.

    Raises:
        GeneratorError: The source cannot be read or the temporary file cannot
            be written.
    """
    try:
        writer = os.fdopen(fd, "wb")
    except OSError as ex:
        with suppress(OSError):
            os.close(fd)
        raise GeneratorError(_publish_error(destination)) from ex
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    try:
        with writer:
            created = os.fstat(writer.fileno())
            with source.open("rb") as reader:
                shutil.copyfileobj(reader, writer)
            os.fchmod(writer.fileno(), _STOCK_FILE_MODE)
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    return created


def _copy_into_new_inode(source: Path, destination: Path) -> _Placed:
    """Copy *source* into an exclusively created *destination*.

    Used when the filesystem does not support hard links. ``open("xb")``
    refuses an existing name, so a concurrent publication is never
    overwritten, and the new inode gets the stock mode ``0644`` before the
    copy starts.

    Args:
        source: Completed temporary file next to the destination.
        destination: Stock path of the file.

    Returns:
        Stat of the inode created at *destination*.

    Raises:
        GeneratorError: The destination holds different content or cannot be
            written.
    """
    try:
        writer = destination.open("xb")
    except FileExistsError:
        return _existing(source, destination)
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    created: os.stat_result | None = None
    completed = False
    try:
        created = os.fstat(writer.fileno())
        os.fchmod(writer.fileno(), _STOCK_FILE_MODE)
        with writer, source.open("rb") as reader:
            shutil.copyfileobj(reader, writer)
        completed = True
        return _Placed(created, True)
    except OSError as ex:
        raise GeneratorError(_publish_error(destination)) from ex
    finally:
        with suppress(OSError):
            writer.close()
        if not completed and created is not None:
            _remove_if_same(destination, created)


def _remove_if_same(path: Path, expected: os.stat_result) -> None:
    """Remove *path* only while it is still the inode this call created."""
    try:
        current = path.stat()
    except FileNotFoundError:
        return
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось проверить файл стока перед откатом {}", path
        )
        return
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        logger.bind(path=str(path)).warning(
            "Файл стока {} заменён другим — откат его не удаляет", path
        )
        return
    _remove(path)


def _remove(path: Path) -> None:
    """Remove a half-published file, logging a failure instead of masking it."""
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось убрать недописанный файл стока {}", path
        )


def _publish_error(destination: Path) -> str:
    """Return the user-facing text of a failed stock publication."""
    return f"не удалось положить в сток: {destination}"
