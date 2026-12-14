"""Repository of supplier videos and downloaded files."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.manifest import ORIGIN_GENERAL, ensure_content
from content_factory.db.supplier_lease import claim_batch, release_batch
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection, Row
from content_factory.schemas.supplier.results import FilterDecision
from content_factory.schemas.supplier.runtime import ClaimedVideo
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_FOUND,
    STATUS_REJECTED,
    VIDEO_STATUSES,
    DownloadedVideo,
    QueuedVideo,
    Video,
    VideoMetadata,
    utcnow,
)


@contextmanager
def _connect(db_path: Path) -> Iterator[Connection]:
    """Open one write transaction through the database connection factory."""
    try:
        connection = connect(db_path)
    except OSError as ex:
        raise SupplierError(f"не удалось создать каталог {db_path.parent}: {ex}") from ex
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _row_to_video(row: Row) -> Video:
    """Build a video from one selected row."""
    return Video(
        video_id=str(row["video_id"]),
        url=str(row["url"]),
        author=str(row["author"]),
        query=str(row["query"]),
        language=str(row["language"]),
        discovered_at=str(row["discovered_at"]),
        description=str(row["description"] or ""),
    )


def _row_to_queued_video(row: Row) -> QueuedVideo:
    """Build a queued video from one selected row."""
    return QueuedVideo(video=_row_to_video(row), status=str(row["status"]))


def _owned_where(
    video_id: str,
    *,
    owner: str | None,
    expected_status: str | None,
    now: str,
) -> tuple[str, list[object]]:
    """Build the row condition of a leased status write.

    A write of a leased tick must match its owner and the status it saw, so a
    tick that lost the lease cannot overwrite a newer result. A legacy write
    without an owner may only touch a row that no tick currently leases.
    """
    clauses = ["video_id = ?"]
    params: list[object] = [video_id]
    if owner is None:
        clauses.append("(lease_owner IS NULL OR lease_until <= ?)")
        params.append(now)
    else:
        clauses.append("lease_owner = ?")
        params.append(owner)
    if expected_status is not None:
        clauses.append("status = ?")
        params.append(expected_status)
    return " AND ".join(clauses), params


def _sibling_lease(owner: str | None, now: str) -> tuple[str, list[object]]:
    """Build the lease filter of rows rejected because their author is used.

    A leased tick keeps the siblings of a parallel tick and expired rows; a
    legacy write without an owner only skips rows leased right now.
    """
    if owner is None:
        return "(lease_owner IS NULL OR lease_until <= ?)", [now]
    return "(lease_owner IS NULL OR lease_owner = ? OR lease_until <= ?)", [owner, now]


def _write_download(
    conn: Connection,
    item: DownloadedVideo,
    *,
    data_dir: Path,
    now: str,
    owner: str | None,
    where: str,
    where_params: list[object],
) -> None:
    """Write the download row, its manifest, status and sibling rejections.

    All statements run on one connection: a partial state would leave a
    download without its video status, a manifest without its download or a
    second author in the queue.
    """
    cursor = conn.execute(
        f"""
        UPDATE videos
        SET status = ?, reject_reason = NULL, updated_at = ?
        WHERE {where}
        """,
        (STATUS_DOWNLOADED, now, *where_params),
    )
    if cursor.rowcount == 0:
        raise SupplierError(
            "не удалось записать скачивание "
            f"{item.video.video_id}: видео не найдено или аренда потеряна"
        )
    conn.execute(
        """
        INSERT INTO downloads (video_id, sha256, path, size, downloaded_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO NOTHING
        """,
        (
            item.video.video_id,
            item.sha256,
            item.path,
            item.size,
            now,
        ),
    )
    _write_general_manifest(conn, item, data_dir, now)
    sibling_lease, sibling_params = _sibling_lease(owner, now)
    conn.execute(
        f"""
        UPDATE videos
        SET status = ?, reject_reason = ?, description = '', updated_at = ?
        WHERE author = ? AND video_id <> ? AND status IN (?, ?)
          AND {sibling_lease}
        """,
        (
            STATUS_REJECTED,
            "author_used",
            now,
            item.video.author,
            item.video.video_id,
            STATUS_FOUND,
            STATUS_APPROVED,
            *sibling_params,
        ),
    )


def _write_general_manifest(
    conn: Connection,
    item: DownloadedVideo,
    data_dir: Path,
    now: str,
) -> None:
    """Write the General manifest of one downloaded video."""
    ensure_content(
        conn,
        _manifest_path(item.path, data_dir),
        asset_sha256=item.sha256,
        theme="general",
        language=item.video.language,
        content_type="video",
        origin=ORIGIN_GENERAL,
        data=_general_data(conn, item),
        created_at=now,
    )


def _manifest_path(path: str, data_dir: Path) -> str:
    """Return the stock-relative manifest path of a downloaded file."""
    candidate = Path(path)
    if not candidate.is_absolute():
        return candidate.as_posix()
    try:
        return candidate.resolve().relative_to(data_dir.resolve()).as_posix()
    except ValueError:
        return candidate.as_posix()


def _general_data(conn: Connection, item: DownloadedVideo) -> dict[str, object]:
    """Build the General provenance that the download row actually has."""
    row = conn.execute(
        "SELECT is_aigc FROM videos WHERE video_id = ?",
        (item.video.video_id,),
    ).fetchone()
    is_aigc = False if row is None else bool(int(row["is_aigc"]))
    return {
        "video_id": item.video.video_id,
        "url": item.video.url,
        "author": item.video.author,
        "query": item.video.query,
        "is_aigc": is_aigc,
        "download_sha256": item.sha256,
    }


class Repository:
    """Хранилище операционной базы, общее для этапов поставщика.

    Каждый метод открывает своё соединение, поэтому один репозиторий можно
    использовать из параллельных потоков фильтра и загрузчика.
    """

    def __init__(self, db_path: Path) -> None:
        """Создать репозиторий одного файла базы.

        Args:
            db_path: Путь к базе SQLite; в режиме PostgreSQL не используется.
        """
        self._db_path = db_path

    @property
    def db_path(self) -> Path:
        """Вернуть путь к базе."""
        return self._db_path

    def add_found(self, video: Video) -> bool:
        """Сохранить видео из поисковой выдачи.

        Args:
            video: Видео, найденное в ленте.

        Returns:
            True, если строка добавлена; False, если видео уже известно.

        Raises:
            SupplierError: Запись не удалась.
        """
        return self._insert(video, cycle_id=None)

    def add_collected(self, video: Video, cycle_id: int) -> bool:
        """Store a card found by the collector with its cycle id.

        Args:
            video: Card found in the search feed.
            cycle_id: Cycle whose query produced the card.

        Returns:
            True when the row was inserted; False when the video is known.

        Raises:
            SupplierError: The insert failed.
        """
        return self._insert(video, cycle_id=cycle_id)

    def _insert(self, video: Video, *, cycle_id: int | None) -> bool:
        """Insert one found card unless its video id is already known."""
        now = utcnow()
        try:
            with _connect(self._db_path) as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, language, url, author, query, status,
                        cycle_id, discovered_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        video.video_id,
                        video.language,
                        video.url,
                        video.author,
                        video.query,
                        STATUS_FOUND,
                        cycle_id,
                        video.discovered_at or now,
                        now,
                    ),
                )
                return cursor.rowcount > 0
        except DatabaseError as ex:
            raise SupplierError(f"не удалось сохранить видео {video.video_id}: {ex}") from ex

    def save_decision(
        self,
        video: Video,
        metadata: VideoMetadata,
        decision: FilterDecision,
        *,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Сохранить метаданные и решение фильтра.

        Args:
            video: Видео, чья строка обновляется.
            metadata: Метаданные страницы видео.
            decision: Результат контентных фильтров.
            owner: Lease owner of the tick; ``None`` keeps the legacy
                unleased write.
            expected_status: Status the tick saw before deciding.

        Raises:
            SupplierError: Строка видео не найдена, аренда потеряна или
                запись не удалась.
        """
        status = STATUS_APPROVED if decision.approved else STATUS_REJECTED
        reason = None if decision.approved else decision.reason
        description = metadata.description if decision.approved else ""
        now = utcnow()
        where, where_params = _owned_where(
            video.video_id,
            owner=owner,
            expected_status=expected_status,
            now=now,
        )
        try:
            with _connect(self._db_path) as conn:
                cursor = conn.execute(
                    f"""
                    UPDATE videos SET
                        url = ?,
                        views = ?,
                        followers = ?,
                        duration = ?,
                        width = ?,
                        height = ?,
                        create_time = ?,
                        description = ?,
                        is_aigc = ?,
                        status = ?,
                        reject_reason = ?,
                        updated_at = ?
                    WHERE {where}
                    """,
                    (
                        metadata.url or video.url,
                        metadata.views,
                        metadata.followers,
                        metadata.duration,
                        metadata.width,
                        metadata.height,
                        metadata.create_time,
                        description,
                        int(metadata.has_aigc_signal()),
                        status,
                        reason,
                        now,
                        *where_params,
                    ),
                )
                if cursor.rowcount == 0:
                    raise SupplierError(f"видео не найдено или аренда потеряна: {video.video_id}")
        except DatabaseError as ex:
            raise SupplierError(f"не удалось сохранить решение {video.video_id}: {ex}") from ex

    def save_rejection(
        self,
        video: Video,
        reason: str,
        *,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Пометить видео отклонённым.

        Args:
            video: Видео для обновления.
            reason: Машиночитаемая причина отказа.
            owner: Lease owner of the tick; ``None`` keeps the legacy
                unleased write.
            expected_status: Status the tick saw before rejecting.
        """
        self._set_status(
            video.video_id,
            STATUS_REJECTED,
            reason,
            owner=owner,
            expected_status=expected_status,
        )

    def save_failure(
        self,
        video: Video,
        reason: str,
        *,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Пометить видео неудачным.

        Args:
            video: Видео для обновления.
            reason: Машиночитаемая причина сбоя.
            owner: Lease owner of the tick; ``None`` keeps the legacy
                unleased write.
            expected_status: Status the tick saw before marking the failure.
        """
        self._set_status(
            video.video_id,
            STATUS_FAILED,
            reason,
            owner=owner,
            expected_status=expected_status,
        )

    def save_download(
        self,
        item: DownloadedVideo,
        *,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Сохранить скачивание и отклонить других видео того же автора.

        Запись скачивания, смена статуса видео и отказ остальных видео автора
        выполняются одной транзакцией: частичное состояние недопустимо.

        Args:
            item: Запись о скачанном видео.
            owner: Lease owner of the tick; ``None`` keeps the legacy
                unleased write.
            expected_status: Status the tick saw before downloading.

        Raises:
            SupplierError: Скачивание, аренда или автор конфликтуют с базой.
        """
        now = utcnow()
        where, where_params = _owned_where(
            item.video.video_id,
            owner=owner,
            expected_status=expected_status,
            now=now,
        )
        try:
            with _connect(self._db_path) as conn:
                _write_download(
                    conn,
                    item,
                    data_dir=self._db_path.parent.parent,
                    now=now,
                    owner=owner,
                    where=where,
                    where_params=where_params,
                )
        except DatabaseError as ex:
            raise SupplierError(
                f"не удалось записать скачивание {item.video.video_id}: {ex}"
            ) from ex

    def has_sha256(self, sha256: str) -> bool:
        """Вернуть, есть ли уже файл с таким хэшем.

        Raises:
            SupplierError: Запрос к базе не удался.
        """
        try:
            with _connect(self._db_path) as conn:
                row = conn.execute(
                    "SELECT 1 FROM downloads WHERE sha256 = ?",
                    (sha256,),
                ).fetchone()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось проверить SHA-256: {ex}") from ex
        return row is not None

    def decided_video_ids(self) -> set[str]:
        """Вернуть идентификаторы видео с финальным статусом.

        Raises:
            SupplierError: Запрос к базе не удался.
        """
        try:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT video_id FROM videos WHERE status <> ?",
                    (STATUS_FOUND,),
                ).fetchall()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось прочитать решения: {ex}") from ex
        return {str(row["video_id"]) for row in rows}

    def used_authors(self) -> set[str]:
        """Вернуть авторов, у которых уже есть скачанное видео.

        Raises:
            SupplierError: Запрос к базе не удался.
        """
        try:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT author FROM videos WHERE status = ?",
                    (STATUS_DOWNLOADED,),
                ).fetchall()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось прочитать авторов: {ex}") from ex
        return {str(row["author"]) for row in rows}

    def downloaded_count(self, language: str) -> int:
        """Посчитать скачанные видео одного языка.

        Raises:
            SupplierError: Запрос к базе не удался.
        """
        try:
            with _connect(self._db_path) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS count FROM videos WHERE language = ? AND status = ?",
                    (language, STATUS_DOWNLOADED),
                ).fetchone()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось посчитать скачанные видео: {ex}") from ex
        return 0 if row is None else int(row["count"])

    def list_videos(
        self,
        status: str | None = None,
        *,
        language: str | None = None,
        limit: int | None = None,
    ) -> list[Video]:
        """Вернуть видео в порядке обнаружения.

        Args:
            status: Необязательный фильтр статуса.
            language: Необязательный фильтр языка.
            limit: Необязательный максимум строк.

        Returns:
            Видео в порядке обнаружения.

        Raises:
            ValueError: Статус не входит в список допустимых.
        """
        if status is not None and status not in VIDEO_STATUSES:
            raise ValueError(f"неизвестный статус видео: {status}")
        query = (
            "SELECT video_id, url, author, query, language, discovered_at, description FROM videos"
        )
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if language is not None:
            clauses.append("language = ?")
            params.append(language)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY discovered_at, video_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        try:
            with _connect(self._db_path) as conn:
                rows = conn.execute(query, params).fetchall()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось прочитать видео: {ex}") from ex
        return [_row_to_video(row) for row in rows]

    def queued_videos(self, video_ids: Iterable[str]) -> tuple[QueuedVideo, ...]:
        """Return claimed queue rows in the order they were discovered.

        Args:
            video_ids: Identifiers returned by :meth:`claim`.

        Returns:
            Rows that still exist, each with its current status.

        Raises:
            SupplierError: The query failed.
        """
        ids = tuple(video_ids)
        if not ids:
            return ()
        placeholders = ", ".join("?" for _ in ids)
        query = f"""
            SELECT video_id, url, author, query, language, discovered_at,
                   description, status
            FROM videos
            WHERE video_id IN ({placeholders})
            ORDER BY discovered_at, video_id
        """
        try:
            with _connect(self._db_path) as conn:
                rows = conn.execute(query, ids).fetchall()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось прочитать очередь: {ex}") from ex
        return tuple(_row_to_queued_video(row) for row in rows)

    def claim(
        self,
        status: str,
        *,
        limit: int,
        owner: str,
        now: datetime,
        ttl: float,
        languages: Collection[str] | None = None,
    ) -> tuple[ClaimedVideo, ...]:
        """Lease queued rows of one status for one tick.

        A lease never changes the video status: only the scenario that brings
        the row to a result writes it. Rows of a crashed tick return to the
        queue when their lease expires.

        Args:
            status: Status to claim, usually ``found`` or ``approved``.
            limit: Maximum number of rows to claim.
            owner: Identifier of the claiming tick.
            now: Current aware UTC time.
            ttl: Lease length in seconds.
            languages: Languages that may supply the batch; ``None`` keeps
                every language.

        Returns:
            Claimed rows; an empty tuple when the queue has no free row.

        Raises:
            SupplierError: The claim failed.
        """
        try:
            with _connect(self._db_path) as conn:
                return claim_batch(
                    conn,
                    status=status,
                    limit=limit,
                    owner=owner,
                    now=now,
                    ttl=ttl,
                    languages=languages,
                )
        except DatabaseError as ex:
            raise SupplierError(f"не удалось арендовать строки {status}: {ex}") from ex

    def release(self, video_ids: Iterable[str], *, owner: str) -> int:
        """Drop the lease of ``owner`` on the given rows.

        Rows leased by another owner keep their lease, so a tick cannot
        release work of a parallel one.

        Args:
            video_ids: Rows to release.
            owner: Owner whose lease is cleared.

        Returns:
            Number of released rows.

        Raises:
            SupplierError: The release failed.
        """
        try:
            with _connect(self._db_path) as conn:
                return release_batch(conn, video_ids, owner=owner)
        except DatabaseError as ex:
            raise SupplierError(f"не удалось снять аренду: {ex}") from ex

    def video_duration(self, video_id: str) -> int | None:
        """Вернуть длительность видео в секундах, если она известна.

        Raises:
            SupplierError: Запрос к базе не удался.
        """
        try:
            with _connect(self._db_path) as conn:
                row = conn.execute(
                    "SELECT duration FROM videos WHERE video_id = ?",
                    (video_id,),
                ).fetchone()
        except DatabaseError as ex:
            raise SupplierError(f"не удалось прочитать длительность {video_id}: {ex}") from ex
        if row is None or row["duration"] is None:
            return None
        return int(row["duration"])

    def remove_download(
        self,
        video_id: str,
        reason: str | None,
        *,
        status: str = STATUS_REJECTED,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Delete a download and write the outcome status in one transaction.

        Args:
            video_id: Video whose download row is deleted.
            reason: Machine-readable rejection reason; ``None`` on requeue.
            status: New status: ``rejected`` for a refusal, ``approved`` to
                return the video to the download queue.
            owner: Lease owner of the tick; ``None`` keeps the legacy
                unleased write.
            expected_status: Status the tick saw before removing the download.

        Raises:
            ValueError: The status is neither ``rejected`` nor ``approved``.
            SupplierError: The row is missing, the lease is lost or the
                update failed.
        """
        if status not in (STATUS_APPROVED, STATUS_REJECTED):
            raise ValueError(f"недопустимый статус возврата: {status}")
        now = utcnow()
        clear_description = ", description = ''" if status == STATUS_REJECTED else ""
        where, where_params = _owned_where(
            video_id,
            owner=owner,
            expected_status=expected_status,
            now=now,
        )
        try:
            with _connect(self._db_path) as conn:
                cursor = conn.execute(
                    f"""
                    UPDATE videos
                    SET status = ?, reject_reason = ?, updated_at = ?{clear_description}
                    WHERE {where}
                    """,
                    (status, reason, now, *where_params),
                )
                if cursor.rowcount == 0:
                    raise SupplierError(
                        "не удалось удалить скачивание "
                        f"{video_id}: видео не найдено или аренда потеряна"
                    )
                conn.execute("DELETE FROM downloads WHERE video_id = ?", (video_id,))
        except DatabaseError as ex:
            raise SupplierError(f"не удалось удалить скачивание {video_id}: {ex}") from ex

    def _set_status(
        self,
        video_id: str,
        status: str,
        reason: str | None,
        *,
        owner: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Set one video status, raising when the row or lease is missing."""
        now = utcnow()
        clear_description = (
            ", description = ''" if status in (STATUS_REJECTED, STATUS_FAILED) else ""
        )
        where, where_params = _owned_where(
            video_id,
            owner=owner,
            expected_status=expected_status,
            now=now,
        )
        try:
            with _connect(self._db_path) as conn:
                cursor = conn.execute(
                    f"""
                    UPDATE videos
                    SET status = ?, reject_reason = ?, updated_at = ?{clear_description}
                    WHERE {where}
                    """,
                    (status, reason, now, *where_params),
                )
                if cursor.rowcount == 0:
                    raise SupplierError(f"видео не найдено или аренда потеряна: {video_id}")
        except DatabaseError as ex:
            raise SupplierError(f"не удалось обновить видео {video_id}: {ex}") from ex


__all__ = ["Repository"]
