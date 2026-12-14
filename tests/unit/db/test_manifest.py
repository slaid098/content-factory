"""Logical content identity and the production manifest of stock assets."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from content_factory.db.connection import connect
from content_factory.db.manifest import (
    MANIFEST_TTL_DAYS,
    ORIGIN_GENERAL,
    ORIGIN_GENERATION,
    ORIGIN_LEGACY,
    ContentManifest,
    ensure_content,
    existing_paths,
    expires_at,
    purge_expired,
    save_delivery,
)
from content_factory.schemas.content.delivery import ContentType, DeliveryAsset
from content_factory.schemas.database.port import Connection

_NOW = "2026-05-01T12:00:00+00:00"
_PATH = "content/dating/ru/a.mp4"
_OTHER = "content/dating/ru/b.mp4"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    yield connection
    connection.close()


def _ensure(connection: Connection, path: str = _PATH, **kwargs: object) -> ContentManifest:
    values: dict[str, object] = {
        "asset_sha256": "a" * 64,
        "profile_id": "dating/profile_1",
        "profile_type": "shorts",
        "method": "generation",
        "theme": "dating",
        "language": "ru",
        "content_type": "video",
        "origin": ORIGIN_GENERATION,
        "data": {"run_id": "run-1"},
        "created_at": _NOW,
    }
    values.update(kwargs)
    return ensure_content(connection, path, **values)


def test_ensure_content_creates_a_uuid4_identity_once_per_path(
    connection: Connection,
) -> None:
    first = _ensure(connection)
    second = _ensure(
        connection,
        asset_sha256="b" * 64,
        origin=ORIGIN_LEGACY,
        data={"legacy": True},
        created_at="2026-06-01T00:00:00+00:00",
    )

    assert UUID(first.content_id).version == 4
    assert second.content_id == first.content_id
    assert second.created_at == _NOW
    assert second.asset_sha256 == "a" * 64
    assert second.origin == ORIGIN_GENERATION
    assert second.data == {"run_id": "run-1"}


def test_ensure_content_reuses_a_provided_identity(connection: Connection) -> None:
    fixed = "11111111-1111-4111-8111-111111111111"
    first = _ensure(connection, content_id=fixed)
    second = _ensure(connection, content_id="22222222-2222-4222-8222-222222222222")

    assert first.content_id == fixed
    assert second.content_id == fixed


def test_ensure_content_gives_identical_bytes_on_two_paths_different_ids(
    connection: Connection,
) -> None:
    first = _ensure(connection, data={"video_id": "1"})
    second = _ensure(connection, _OTHER, data={"video_id": "1"})

    assert first.asset_sha256 == second.asset_sha256
    assert first.content_id != second.content_id
    assert first.content_id != first.asset_sha256


def test_ensure_content_stores_the_retention_deadline_and_data(
    connection: Connection,
) -> None:
    manifest = _ensure(connection, data={"video_id": "1", "is_aigc": False})

    created = datetime.fromisoformat(manifest.created_at)
    expires = datetime.fromisoformat(manifest.expires_at)
    assert expires - created == timedelta(days=MANIFEST_TTL_DAYS)
    assert manifest.theme == "dating"
    assert manifest.language == "ru"
    assert manifest.content_type == "video"
    assert manifest.profile_id == "dating/profile_1"
    assert manifest.profile_type == "shorts"
    assert manifest.method == "generation"
    assert manifest.path == _PATH
    assert manifest.data == {"video_id": "1", "is_aigc": False}


def test_existing_paths_reports_only_stored_paths(connection: Connection) -> None:
    _ensure(connection, _OTHER, theme="general", origin=ORIGIN_GENERAL)

    assert existing_paths(connection, [_PATH, _OTHER]) == {_OTHER}
    assert existing_paths(connection, []) == set()


def test_purge_expired_removes_only_manifests_past_the_deadline(
    connection: Connection,
) -> None:
    old = (datetime.now(UTC) - timedelta(days=MANIFEST_TTL_DAYS + 1)).isoformat()
    _ensure(connection, _PATH, created_at=old)
    fresh = _ensure(connection, _OTHER, created_at=datetime.now(UTC).isoformat())

    removed = purge_expired(connection)

    assert removed == 1
    assert existing_paths(connection, [_PATH, _OTHER]) == {_OTHER}
    assert purge_expired(connection) == 0
    assert existing_paths(connection, [_PATH, _OTHER]) == {_OTHER}
    assert fresh.content_id in {
        str(row["content_id"])
        for row in connection.execute("SELECT content_id FROM content_manifest").fetchall()
    }


def _asset(manifest: ContentManifest, relative: str, *, title: str | None) -> DeliveryAsset:
    """Build one delivered asset over a stored manifest."""
    return DeliveryAsset(
        path=Path("/unused") / relative,
        relative=relative,
        content_id=manifest.content_id,
        asset_sha256=manifest.asset_sha256,
        language=manifest.language,
        content_type=ContentType.VIDEO,
        profile_id=manifest.profile_id,
        title=title,
        hashtags=("#dating",),
        text=None,
        uniqueization={"copy_id": "c" * 64},
    )


def test_save_delivery_snapshots_values_once_and_extends_the_manifest(
    connection: Connection,
) -> None:
    manifest = _ensure(connection)
    asset = _asset(manifest, _PATH, title=None)
    delivered_at = datetime.now(UTC).isoformat()

    assert save_delivery(connection, "request-1", delivered_at, [asset]) == 1
    assert save_delivery(connection, "request-1", delivered_at, [asset]) == 0

    rows = connection.execute("SELECT * FROM delivery_manifest").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] is None
    assert row["hashtags"] == '["#dating"]'
    assert row["uniqueization"] == '{"copy_id":"' + "c" * 64 + '"}'
    delivered = datetime.fromisoformat(str(row["delivered_at"]))
    expires = datetime.fromisoformat(str(row["expires_at"]))
    assert expires - delivered == timedelta(days=MANIFEST_TTL_DAYS)
    assert (
        connection.execute(
            "SELECT expires_at FROM content_manifest WHERE path = ?",
            (_PATH,),
        ).fetchone()["expires_at"]
        == row["expires_at"]
    )


def test_purge_expired_removes_old_delivery_snapshots(connection: Connection) -> None:
    old = (datetime.now(UTC) - timedelta(days=MANIFEST_TTL_DAYS + 1)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    old_manifest = _ensure(connection, _PATH, created_at=old)
    fresh_manifest = _ensure(connection, _OTHER, created_at=fresh)
    save_delivery(connection, "request-old", old, [_asset(old_manifest, _PATH, title=None)])
    save_delivery(connection, "request-fresh", fresh, [_asset(fresh_manifest, _OTHER, title=None)])

    removed = purge_expired(connection)

    assert removed == 2
    rows = connection.execute("SELECT request_id FROM delivery_manifest").fetchall()
    assert [str(row["request_id"]) for row in rows] == ["request-fresh"]
    assert (
        expires_at(fresh)
        == connection.execute(
            "SELECT expires_at FROM delivery_manifest WHERE request_id = ?",
            ("request-fresh",),
        ).fetchone()["expires_at"]
    )
