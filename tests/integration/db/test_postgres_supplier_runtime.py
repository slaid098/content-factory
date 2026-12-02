"""Row leases of the supplier queue on PostgreSQL.

The suite is skipped unless ``CONTENT_FACTORY_TEST_DATABASE_URL`` points to a
reachable empty database, so the atomic claim is exercised where two workers
really can run the statement at the same time.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.supplier_lease import claim_batch
from content_factory.schemas.database.port import Connection

_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _add_videos(connection: Connection, video_ids: tuple[str, ...]) -> None:
    for video_id in video_ids:
        connection.execute(
            """
            INSERT INTO videos (video_id, url, author, status, discovered_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                f"https://example.test/{video_id}",
                "alice",
                "found",
                _NOW.isoformat(),
                _NOW.isoformat(),
            ),
        )
    connection.commit()


def test_two_claims_return_disjoint_rows(pg: Path) -> None:
    connection = connect(pg)
    try:
        _add_videos(connection, ("v1", "v2", "v3"))
        first = claim_batch(connection, status="found", limit=2, owner="tick-a", now=_NOW, ttl=60)
        second = claim_batch(connection, status="found", limit=2, owner="tick-b", now=_NOW, ttl=60)
    finally:
        connection.close()

    first_ids = {item.video_id for item in first}
    second_ids = {item.video_id for item in second}
    assert len(first_ids) == 2
    assert len(second_ids) == 1
    assert not first_ids & second_ids


def test_expired_lease_is_claimed_by_the_next_tick(pg: Path) -> None:
    connection = connect(pg)
    try:
        _add_videos(connection, ("v1",))
        claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=0)
        claimed = claim_batch(
            connection,
            status="found",
            limit=1,
            owner="tick-b",
            now=_NOW + timedelta(seconds=1),
            ttl=60,
        )
    finally:
        connection.close()

    assert [item.video_id for item in claimed] == ["v1"]
    assert claimed[0].lease_owner == "tick-b"


def test_concurrent_claims_never_share_a_row(pg: Path) -> None:
    connection = connect(pg)
    try:
        _add_videos(connection, tuple(f"v{index}" for index in range(10)))
    finally:
        connection.close()

    def claim(owner: str) -> set[str]:
        with connect(pg) as worker:
            return {
                item.video_id
                for item in claim_batch(
                    worker,
                    status="found",
                    limit=5,
                    owner=owner,
                    now=_NOW,
                    ttl=300,
                )
            }

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(claim, ("tick-a", "tick-b"))

    assert len(first) == 5
    assert len(second) == 5
    assert not first & second
    assert len(first | second) == 10
