"""The claim row of the uniq producer and its parsed form.

A claim is one logical copy of one profile source. The row carries the lease,
the attempt directory and the published paths; the producer reads it as
:class:`UniqClaim` and the database module changes it through SQL statements.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Row


@dataclass(frozen=True, slots=True)
class UniqClaim:
    """One claim row with the state the producer needs."""

    language: str
    profile_id: str
    source_path: str
    copy_index: int
    source_sha256: str
    attempt: int
    status: str
    item: str
    run_id: str
    attempt_dir: str | None
    previous_attempt_dir: str | None
    published_path: str | None
    published_result_path: str | None
    output_sha256: str | None
    result_json: str | None
    error: str | None
    owner: str
    lease_until: str
    journaled: bool
    created_at: str
    updated_at: str


def claim_from_row(row: Row) -> UniqClaim:
    """Build one claim from a database row."""
    return UniqClaim(
        language=str(row["language"]),
        profile_id=str(row["profile_id"]),
        source_path=str(row["source_path"]),
        copy_index=int(row["copy_index"]),
        source_sha256=str(row["source_sha256"]),
        attempt=int(row["attempt"]),
        status=str(row["status"]),
        item=str(row["item"]),
        run_id=str(row["run_id"]),
        attempt_dir=None if row["attempt_dir"] is None else str(row["attempt_dir"]),
        previous_attempt_dir=(
            None if row["previous_attempt_dir"] is None else str(row["previous_attempt_dir"])
        ),
        published_path=None if row["published_path"] is None else str(row["published_path"]),
        published_result_path=(
            None if row["published_result_path"] is None else str(row["published_result_path"])
        ),
        output_sha256=None if row["output_sha256"] is None else str(row["output_sha256"]),
        result_json=None if row["result_json"] is None else str(row["result_json"]),
        error=None if row["error"] is None else str(row["error"]),
        owner=str(row["owner"]),
        lease_until=str(row["lease_until"]),
        journaled=bool(row["journaled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


__all__ = ["UniqClaim", "claim_from_row"]
