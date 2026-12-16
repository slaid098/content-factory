"""Exhaustion rules of a uniq source version.

A source version is exhausted after three QC-passed copies or after a terminal
copy failure. Exhausted retry, expired running and adoptable completed claims
are closed atomically together with their QC row and journal item so they can
never block the queue or linger as active work.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from content_factory.db import generator_runs, uniq_qc
from content_factory.db.uniq_claims import COMPLETED, FAILED, RETRY, RUNNING, UniqClaim

if TYPE_CHECKING:
    from datetime import datetime

    from content_factory.schemas.database.port import Connection

_CLOSE_EXHAUSTED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND source_sha256 = ?
  AND (status = ? OR (status IN (?, ?) AND lease_until < ?))
"""

_EXHAUSTED_ERROR = "источник uniq исчерпан: лимит копий достигнут или копия закрыта терминально"


def source_exhausted(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
) -> bool:
    """Return whether a source version reached its limit or failed terminally.

    A source is exhausted after three QC-passed copies of the same profile and
    source version. A terminal copy failure also stops the source in the uniq
    layer: re-rendering the same defective copy would only repeat the incident.
    Retry, failed-check and not_checked rows without a canary pass never count
    as accepted copies.
    """
    if (
        uniq_qc.count_passed(
            connection,
            profile_id=profile_id,
            source_path=source_path,
            source_sha256=source_sha256,
        )
        >= 3
    ):
        return True
    row = connection.execute(
        """
        SELECT 1 FROM uniq_claims
        WHERE profile_id = ? AND source_path = ? AND source_sha256 = ? AND status = ?
        LIMIT 1
        """,
        (profile_id, source_path, source_sha256, FAILED),
    ).fetchone()
    return row is not None


def close_exhausted_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    now: datetime,
    stamp: str,
) -> bool:
    """Close an active or adoptable claim of an already exhausted source."""
    reason = _EXHAUSTED_ERROR
    connection.begin()
    try:
        changed = connection.execute(
            _CLOSE_EXHAUSTED,
            (
                FAILED,
                reason,
                stamp,
                stamp,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
                claim.source_sha256,
                RETRY,
                RUNNING,
                COMPLETED,
                stamp,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        uniq_qc.fail_exhausted(
            connection,
            profile_id=claim.profile_id,
            source_path=claim.source_path,
            copy_index=claim.copy_index,
            reason=reason,
            now=now,
        )
        generator_runs.fail_qc_item(
            connection,
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            error=reason,
            now=stamp,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    logger.bind(
        profile_id=claim.profile_id,
        source=claim.source_path,
        copy_index=claim.copy_index,
    ).warning("Uniq закрыл claim исчерпанного источника: {}", reason)
    return True


__all__ = ["close_exhausted_claim", "source_exhausted"]
