"""Stock publication of finished generator videos and photo posts."""

from __future__ import annotations

import filecmp
import hashlib
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass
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
from content_factory.db.lock import DELIVERY_LOCK, lock_path, locked
from content_factory.db.stock import upsert_uniqueization
from content_factory.db.uniq import COMPLETED, read_claim_by_item
from content_factory.db.uniq_qc import PASSED as QC_PASSED
from content_factory.db.uniq_qc import invalidate_passed, read_qc
from content_factory.exceptions.errors import LockError
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.generator.queue import QueueItem
from content_factory.schemas.generator.uniq import UniqResult, supports_schema_version
from content_factory.schemas.stock.uniqueization import (
    StockUniqueization,
    Uniqueization,
    copy_id_for,
)
from content_factory.services.generator.profiles import _Profile, profile_niche

if TYPE_CHECKING:
    from content_factory.db.uniq import UniqClaim
    from content_factory.db.uniq_qc import UniqQc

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
    of other producers keep the previous publication path unchanged.
    """
    if item.producer != _UNIQ_PRODUCER:
        return publish_stock(profile, final, data_root)
    uniqueization = _claim_uniqueization(item, data_root)
    return publish_stock(profile, final, data_root, uniqueization=uniqueization)


def publish_stock(
    profile: _Profile,
    final: Path,
    data_root: Path,
    *,
    uniqueization: Uniqueization | None = None,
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

    With *uniqueization* the media link and the metadata row of the stock path
    are committed while the delivery lock is held. The row keeps the first
    ``created_at`` and the deterministic ``copy_id`` of the logical copy, so a
    repeated publication of the same content changes nothing.

    Args:
        profile: Profile that produced the video; an empty niche falls back
            to the profile category.
        final: Finished mp4 inside the run ``final`` directory.
        data_root: Root ``app_data`` directory.
        uniqueization: Engine identity of a uniq copy, or ``None`` for legacy
            stock that gets no metadata and no sidecar block.

    Returns:
        Path of the published stock file.

    Raises:
        GeneratorError: The niche or language is invalid, the destination
            escapes the stock root, the stock file has different content, the
            destination cannot be created, neither linking nor copying
            succeeded, or the uniqueization metadata cannot be stored.
    """
    destination = _stock_path(profile, final.name, data_root)
    if uniqueization is None:
        _place(final, destination)
        return destination
    _publish_with_metadata(final, destination, data_root, uniqueization)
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

    Args:
        profile: Profile that produced the photo.
        final: Finished JPEG inside the run ``final`` directory.
        data_root: Root ``app_data`` directory.

    Returns:
        Path of the published stock photo.

    Raises:
        GeneratorError: The sidecar is missing, the niche or language is
            invalid, a destination escapes the stock root or holds different
            content, or either file cannot be linked or copied.
    """
    sidecar = final.with_suffix(".json")
    if not sidecar.is_file():
        raise GeneratorError(f"не удалось положить в сток: нет текста поста {sidecar}")
    destination = _stock_path(profile, final.name, data_root)
    sidecar_destination = _stock_path(profile, sidecar.name, data_root)
    sidecar_placed = _place(sidecar, sidecar_destination)
    try:
        _place(final, destination)
    except GeneratorError:
        if sidecar_placed.created:
            _remove_if_same(sidecar_destination, sidecar_placed.stat)
        raise
    return destination


def _publish_with_metadata(
    final: Path,
    destination: Path,
    data_root: Path,
    uniqueization: Uniqueization,
) -> None:
    """Place the media and commit its metadata under the delivery lock."""
    relative = _relative_stock_path(destination, data_root)
    record = StockUniqueization(
        path=relative,
        copy_id=uniqueization.copy_id,
        source_sha256=uniqueization.source_sha256,
        copy_index=uniqueization.copy_index,
        copy_sha256=_sha256_file(final),
        engine_version=uniqueization.engine_version,
        recipe_version=uniqueization.recipe_version,
        seed=uniqueization.seed,
        effects=uniqueization.effects,
        qc=uniqueization.qc,
        created_at=datetime.now(UTC).isoformat(),
    )
    try:
        with locked(lock_path(data_root / DB_DIR, DELIVERY_LOCK)):
            placed = _place(final, destination)
            try:
                connection = connect(data_root / DB_DIR / DB_FILENAME)
                try:
                    upsert_uniqueization(connection, record)
                    connection.commit()
                finally:
                    connection.close()
            except (DatabaseError, OSError) as ex:
                if placed.created:
                    _remove_if_same(destination, placed.stat)
                raise GeneratorError(_metadata_error(destination)) from ex
    except LockError as ex:
        raise GeneratorError(_metadata_error(destination)) from ex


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
