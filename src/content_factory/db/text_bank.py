"""Text bank cursor, ready queue and anti-repeat history of a profile.

The bank file lives in the profile directory and is loaded by the recipe
``$file`` marker; this module keeps only the operational state of the
``texts`` cube: how far the circular source rotation has advanced, which
paraphrased texts wait for a video and which texts were already produced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from content_factory.schemas.database.port import Connection

READY = "ready"
USED = "used"


@dataclass(frozen=True, slots=True)
class BankText:
    """One paraphrased text of the profile queue or history."""

    text_id: int
    profile_id: str
    bank_id: str
    source_id: str
    text: str
    text_key: str
    status: str
    item_key: str | None
    batch_id: str
    retried: bool
    created_at: str
    used_at: str | None


@dataclass(frozen=True, slots=True)
class NewBankText:
    """One validated paraphrase ready to enqueue."""

    source_id: str
    text: str
    text_key: str
    batch_id: str
    retried: bool


_COLUMNS = (
    "text_id, profile_id, bank_id, source_id, text, text_key, status, "
    "item_key, batch_id, retried, created_at, used_at"
)


def _iso(now: datetime) -> str:
    """Return an ISO timestamp string for *now*."""
    return now.isoformat()


def _from_row(row: Any) -> BankText:
    """Build a BankText from a database row."""
    return BankText(
        text_id=int(row[0]),
        profile_id=str(row[1]),
        bank_id=str(row[2]),
        source_id=str(row[3]),
        text=str(row[4]),
        text_key=str(row[5]),
        status=str(row[6]),
        item_key=None if row[7] is None else str(row[7]),
        batch_id=str(row[8]),
        retried=bool(int(row[9])),
        created_at=str(row[10]),
        used_at=None if row[11] is None else str(row[11]),
    )


def get_cursor(connection: Connection, *, profile_id: str, bank_id: str) -> int:
    """Return the stored rotation cursor, or ``0`` for a fresh bank."""
    row = connection.execute(
        """
        SELECT cursor_index FROM profile_text_bank
        WHERE profile_id = ? AND bank_id = ?
        """,
        (profile_id, bank_id),
    ).fetchone()
    return 0 if row is None else int(row[0])


def set_cursor(
    connection: Connection,
    *,
    profile_id: str,
    bank_id: str,
    cursor: int,
    now: datetime,
) -> int:
    """Store the rotation cursor and return it."""
    connection.execute(
        """
        INSERT INTO profile_text_bank (profile_id, bank_id, cursor_index, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(profile_id, bank_id) DO UPDATE SET
            cursor_index = excluded.cursor_index,
            updated_at = excluded.updated_at
        """,
        (profile_id, bank_id, int(cursor), _iso(now)),
    )
    return int(cursor)


def recent_texts(connection: Connection, *, profile_id: str, window: int) -> list[str]:
    """Return the newest *window* produced texts of the profile."""
    rows = connection.execute(
        """
        SELECT text FROM profile_text_bank_texts
        WHERE profile_id = ?
        ORDER BY text_id DESC
        LIMIT ?
        """,
        (profile_id, int(window)),
    ).fetchall()
    return [str(row[0]) for row in rows]


def count_ready(connection: Connection, *, profile_id: str) -> int:
    """Return how many unused texts wait in the profile queue."""
    row = connection.execute(
        """
        SELECT COUNT(*) FROM profile_text_bank_texts
        WHERE profile_id = ? AND status = ?
        """,
        (profile_id, READY),
    ).fetchone()
    return 0 if row is None else int(row[0])


def enqueue_text(
    connection: Connection,
    *,
    profile_id: str,
    bank_id: str,
    row: NewBankText,
    now: datetime,
) -> bool:
    """Enqueue one paraphrase, ignoring an already known text of the bank."""
    cursor = connection.execute(
        """
        INSERT INTO profile_text_bank_texts (
            profile_id, bank_id, source_id, text, text_key, status,
            item_key, batch_id, retried, created_at, used_at
        )
        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL)
        ON CONFLICT(profile_id, bank_id, text_key) DO NOTHING
        """,
        (
            profile_id,
            bank_id,
            row.source_id,
            row.text,
            row.text_key,
            READY,
            row.batch_id,
            int(row.retried),
            _iso(now),
        ),
    )
    return cursor.rowcount == 1


def get_text(connection: Connection, text_id: int) -> BankText | None:
    """Return one stored text by id."""
    row = connection.execute(
        f"SELECT {_COLUMNS} FROM profile_text_bank_texts WHERE text_id = ?",
        (int(text_id),),
    ).fetchone()
    return None if row is None else _from_row(row)


def get_item_text(connection: Connection, *, profile_id: str, item_key: str) -> BankText | None:
    """Return the text already used by one profile item, if any."""
    row = connection.execute(
        f"""
        SELECT {_COLUMNS} FROM profile_text_bank_texts
        WHERE profile_id = ? AND item_key = ?
        """,
        (profile_id, item_key),
    ).fetchone()
    return None if row is None else _from_row(row)


def list_texts(connection: Connection, *, profile_id: str) -> list[BankText]:
    """Return every stored text of the profile in insertion order."""
    rows = connection.execute(
        f"""
        SELECT {_COLUMNS} FROM profile_text_bank_texts
        WHERE profile_id = ?
        ORDER BY text_id
        """,
        (profile_id,),
    ).fetchall()
    return [_from_row(row) for row in rows]


def _select_ready(connection: Connection, profile_id: str) -> BankText | None:
    """Select the oldest unused text of the profile queue."""
    row = connection.execute(
        f"""
        SELECT {_COLUMNS} FROM profile_text_bank_texts
        WHERE profile_id = ? AND status = ?
        ORDER BY text_id
        LIMIT 1
        """,
        (profile_id, READY),
    ).fetchone()
    return None if row is None else _from_row(row)


def _mark_used(
    connection: Connection,
    *,
    text_id: int,
    item_key: str,
    now: datetime,
) -> bool:
    """Mark one ready text as used by *item_key*, or do nothing on a race."""
    cursor = connection.execute(
        """
        UPDATE profile_text_bank_texts
        SET status = ?, item_key = ?, used_at = ?
        WHERE text_id = ? AND status = ?
        """,
        (USED, item_key, _iso(now), int(text_id), READY),
    )
    return cursor.rowcount == 1


def claim_text(
    connection: Connection,
    *,
    profile_id: str,
    item_key: str,
    now: datetime,
) -> BankText | None:
    """Atomically bind the oldest ready text of the profile to one item.

    Returns the text already bound to ``(profile_id, item_key)`` when the
    claim happened earlier, otherwise marks the oldest ready text as used and
    returns it. Returns ``None`` when the queue has no ready text. The caller
    owns the transaction started here and commits or rolls it back.
    """
    connection.begin()
    existing = get_item_text(connection, profile_id=profile_id, item_key=item_key)
    if existing is not None:
        return existing
    while True:
        candidate = _select_ready(connection, profile_id)
        if candidate is None:
            return None
        if not _mark_used(connection, text_id=candidate.text_id, item_key=item_key, now=now):
            continue
        claimed = get_text(connection, candidate.text_id)
        if claimed is None:
            raise RuntimeError(f"text {candidate.text_id} is missing after claim")
        return claimed


class TextBankStore:
    """Connection-bound adapter of the profile text bank queue."""

    __slots__ = ("_connection",)

    def __init__(self, connection: Connection) -> None:
        """Bind the adapter to an open connection of the operational database."""
        self._connection = connection

    @property
    def connection(self) -> Connection:
        """Return the connection the adapter writes through."""
        return self._connection

    def get_cursor(self, *, profile_id: str, bank_id: str) -> int:
        """Return the stored rotation cursor, or ``0`` for a fresh bank."""
        return get_cursor(self._connection, profile_id=profile_id, bank_id=bank_id)

    def set_cursor(self, *, profile_id: str, bank_id: str, cursor: int, now: datetime) -> int:
        """Store the rotation cursor and return it."""
        return set_cursor(
            self._connection,
            profile_id=profile_id,
            bank_id=bank_id,
            cursor=cursor,
            now=now,
        )

    def recent_texts(self, *, profile_id: str, window: int) -> list[str]:
        """Return the newest *window* produced texts of the profile."""
        return recent_texts(self._connection, profile_id=profile_id, window=window)

    def count_ready(self, *, profile_id: str) -> int:
        """Return how many unused texts wait in the profile queue."""
        return count_ready(self._connection, profile_id=profile_id)

    def enqueue(
        self,
        *,
        profile_id: str,
        bank_id: str,
        source_id: str,
        text: str,
        text_key: str,
        batch_id: str,
        retried: bool,
        now: datetime,
    ) -> bool:
        """Enqueue one paraphrase, ignoring an already known text of the bank."""
        row = NewBankText(
            source_id=source_id,
            text=text,
            text_key=text_key,
            batch_id=batch_id,
            retried=retried,
        )
        return enqueue_text(
            self._connection,
            profile_id=profile_id,
            bank_id=bank_id,
            row=row,
            now=now,
        )

    def claim(self, *, profile_id: str, item_key: str, now: datetime) -> BankText | None:
        """Atomically take the oldest ready text of the profile queue."""
        return claim_text(
            self._connection,
            profile_id=profile_id,
            item_key=item_key,
            now=now,
        )


__all__ = [
    "READY",
    "USED",
    "BankText",
    "NewBankText",
    "TextBankStore",
    "claim_text",
    "count_ready",
    "enqueue_text",
    "get_cursor",
    "get_item_text",
    "get_text",
    "list_texts",
    "recent_texts",
    "set_cursor",
]
