"""Reuse of an existing uniq claim for a new source version or attempt."""

from __future__ import annotations

from typing import TYPE_CHECKING

from content_factory.db import generator_runs, uniq_qc
from content_factory.db.errors import IntegrityError
from content_factory.db.sources import get_source
from content_factory.db.uniq_claims import (
    RUNNING,
    SOURCE_FAILED,
    UniqClaim,
    _reuse_args,
    _reused_claim,
)

if TYPE_CHECKING:
    from pathlib import Path

    from content_factory.schemas.database.port import Connection
    from content_factory.schemas.generator.uniqueizer import SourceItem

_REUSE = """
UPDATE uniq_claims
SET language = ?, source_sha256 = ?, attempt = ?, status = ?, item = ?,
    run_id = ?, attempt_dir = ?, previous_attempt_dir = NULL,
    published_path = NULL, published_result_path = NULL, output_sha256 = NULL,
    result_json = NULL, error = NULL, owner = ?, lease_until = ?,
    journaled = 0, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = ? AND source_sha256 = ?
"""


def attempt_dir(root: Path, attempt: int) -> Path:
    """Return the attempt directory below *root*."""
    return root / f"attempt-{attempt}"


def _reset_reused_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    language: str,
    source_sha256: str,
    attempt: int,
    item: str,
    run_id: str,
    attempt_dir: Path,
    owner: str,
    lease_until: str,
    stamp: str,
) -> bool:
    """Rewrite the claim, close its old item and drop its old QC state.

    A completed claim may be reused after its source is imported with new
    bytes while the old journal item still waits in ``qc_pending``. That item
    would hold an in-flight slot forever once the QC row is deleted, so it is
    closed in the same transaction before the QC row is dropped.
    """
    try:
        connection.begin()
        changed = connection.execute(
            _REUSE,
            _reuse_args(
                claim,
                language=language,
                source_sha256=source_sha256,
                attempt=attempt,
                item=item,
                run_id=run_id,
                attempt_dir=attempt_dir,
                owner=owner,
                lease_until=lease_until,
                stamp=stamp,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        generator_runs.fail_qc_item(
            connection,
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            error="источник uniq импортирован заново: item старой версии снят",
            now=stamp,
        )
        uniq_qc.reset_for_claim(
            connection,
            profile_id=claim.profile_id,
            source_path=claim.source_path,
            copy_index=claim.copy_index,
            clear_attempts=claim.source_sha256 != source_sha256,
        )
        connection.commit()
    except IntegrityError:
        connection.rollback()
        return False
    except BaseException:
        connection.rollback()
        raise
    return True


def reuse_claim(
    connection: Connection,
    claim: UniqClaim,
    source: SourceItem,
    *,
    language: str,
    owner: str,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    attempt_root: Path,
) -> UniqClaim | None:
    """Move a claim of an older source version to the current one.

    A source re-imported with a new hash resets ``use_count`` but keeps the old
    claims of its path. Reusing the claim of the same copy index starts a fresh
    attempt instead of letting the old version block the source forever. A
    running claim with a live lease belongs to another producer and is left
    alone; a terminal claim, or an expired running one, is taken over.

    Returns:
        The reused claim, or ``None`` when the claim still owns the copy.
    """
    if claim.source_sha256 == source.sha256 and claim.status != SOURCE_FAILED:
        return None
    if claim.status == RUNNING and claim.lease_until >= stamp:
        return None
    version_changed = claim.source_sha256 != source.sha256
    attempt = 1 if version_changed else min(claim.attempt + 1, 3)
    target_dir = attempt_dir(attempt_root, attempt)
    if not _reset_reused_claim(
        connection,
        claim,
        language=language,
        source_sha256=source.sha256,
        attempt=attempt,
        item=item,
        run_id=run_id,
        attempt_dir=target_dir,
        owner=owner,
        lease_until=lease_until,
        stamp=stamp,
    ):
        return None
    return _reused_claim(
        claim,
        language=language,
        source_sha256=source.sha256,
        attempt=attempt,
        item=item,
        run_id=run_id,
        attempt_dir=target_dir,
        owner=owner,
        lease_until=lease_until,
        stamp=stamp,
    )


def source_version_available(connection: Connection, claim: UniqClaim) -> bool:
    """Return whether the claimed source version may be rendered again."""
    try:
        source = get_source(connection, claim.source_path)
    except ValueError:
        return False
    return source is not None and source.missing_at is None and source.sha256 == claim.source_sha256


__all__ = [
    "attempt_dir",
    "reuse_claim",
    "source_version_available",
]
