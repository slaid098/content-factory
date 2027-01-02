"""Raw pool storage: idempotent inserts, filters and atomic profile claims."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from content_factory.db import raw_pool
from content_factory.db.connection import connect
from content_factory.schemas.database.port import Connection

_NOW = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)


@pytest.fixture
def connection(tmp_path: Path) -> Connection:
    """Open the migrated operational database of one test."""
    opened = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def _insert(
    connection: Connection,
    raw_id: str,
    *,
    supplier_id: str = "feed",
    variant_id: str = "main",
    content_type: str = "video",
    path: str | None = None,
    meta: dict[str, object] | None = None,
    now: datetime = _NOW,
) -> raw_pool.RawItem:
    """Insert one raw item with sensible defaults."""
    return raw_pool.insert_raw_item(
        connection,
        raw_id=raw_id,
        supplier_id=supplier_id,
        variant_id=variant_id,
        content_type=content_type,
        path=path or f"raw/{supplier_id}/{variant_id}/{raw_id}.mp4",
        meta=meta,
        now=now,
    )


def _claim(
    connection: Connection,
    item_key: str,
    *,
    supplier_id: str = "feed",
    supplier_variant_id: str | None = None,
    content_type: str = "video",
    profile_id: str = "dating/profile_1",
    variant_id: str = "main",
) -> raw_pool.RawClaimBinding | None:
    """Claim one raw item and commit the transaction."""
    try:
        binding = raw_pool.claim_raw_item(
            connection,
            supplier_id=supplier_id,
            content_type=content_type,
            supplier_variant_id=supplier_variant_id,
            profile_id=profile_id,
            variant_id=variant_id,
            item_key=item_key,
            now=_NOW,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return binding


def test_insert_is_idempotent_and_keeps_the_first_row(connection: Connection) -> None:
    first = _insert(connection, "raw-1", meta={"b": 2, "a": 1})
    second = _insert(connection, "raw-1", path="raw/other.mp4", meta={"c": 3})

    assert first == second
    assert first.path == "raw/feed/main/raw-1.mp4"
    assert first.meta == {"a": 1, "b": 2}
    assert first.created_at == _NOW.isoformat()
    assert raw_pool.count_raw_items(connection) == 1


def test_insert_without_meta_stores_an_empty_mapping(connection: Connection) -> None:
    item = _insert(connection, "raw-1", meta=None)

    assert item.meta == {}


def test_get_raw_item_returns_none_for_unknown_id(connection: Connection) -> None:
    assert raw_pool.get_raw_item(connection, "missing") is None


def test_list_and_count_filter_by_supplier_variant_and_type(connection: Connection) -> None:
    _insert(connection, "raw-1", supplier_id="feed", variant_id="main", content_type="video")
    _insert(
        connection,
        "raw-2",
        supplier_id="feed",
        variant_id="alt",
        content_type="photo",
        now=_NOW + timedelta(minutes=1),
    )
    _insert(connection, "raw-3", supplier_id="other", variant_id="main", content_type="video")

    assert [item.raw_id for item in raw_pool.list_raw_items(connection)] == [
        "raw-1",
        "raw-3",
        "raw-2",
    ]
    assert [item.raw_id for item in raw_pool.list_raw_items(connection, supplier_id="feed")] == [
        "raw-1",
        "raw-2",
    ]
    assert [
        item.raw_id
        for item in raw_pool.list_raw_items(
            connection, supplier_id="feed", supplier_variant_id="alt"
        )
    ] == ["raw-2"]
    assert [
        item.raw_id
        for item in raw_pool.list_raw_items(
            connection, supplier_id="feed", supplier_variant_id="main", content_type="video"
        )
    ] == ["raw-1"]
    assert raw_pool.count_raw_items(connection, supplier_id="feed") == 2
    assert raw_pool.count_raw_items(connection, content_type="photo") == 1
    assert raw_pool.count_raw_items(connection, supplier_id="none") == 0


def test_claim_returns_none_for_an_empty_pool(connection: Connection) -> None:
    assert _claim(connection, "item-1") is None
    assert raw_pool.count_claims(connection, "raw-1") == 0


def test_claim_binds_the_oldest_item_and_is_idempotent(connection: Connection) -> None:
    _insert(connection, "raw-2", now=_NOW + timedelta(minutes=1))
    _insert(connection, "raw-1")

    binding = _claim(connection, "item-1")

    assert binding is not None
    assert binding.raw_id == "raw-1"
    assert binding.profile_id == "dating/profile_1"
    assert binding.item_key == "item-1"
    assert binding.claim_index == 1
    assert binding.meta == {}
    assert raw_pool.count_claims(connection, "raw-1") == 1

    repeated = _claim(connection, "item-1")
    assert repeated == binding
    assert raw_pool.count_claims(connection, "raw-1") == 1


def test_claim_skips_items_already_bound_to_the_same_profile_variant(
    connection: Connection,
) -> None:
    _insert(connection, "raw-1")
    _insert(connection, "raw-2", now=_NOW + timedelta(minutes=1))

    first = _claim(connection, "item-1")
    second = _claim(connection, "item-2")

    assert first is not None and first.raw_id == "raw-1"
    assert second is not None and second.raw_id == "raw-2"
    assert _claim(connection, "item-3") is None


def test_claim_shares_raw_items_between_profiles_and_variants(connection: Connection) -> None:
    _insert(connection, "raw-1")

    first = _claim(connection, "item-1", profile_id="dating/profile_1", variant_id="main")
    other_profile = _claim(connection, "item-1", profile_id="dating/profile_2")
    other_variant = _claim(connection, "item-1", variant_id="alt")

    assert first is not None and first.claim_index == 1
    assert other_profile is not None and other_profile.raw_id == "raw-1"
    assert other_profile.claim_index == 2
    assert other_variant is not None and other_variant.raw_id == "raw-1"
    assert other_variant.claim_index == 3
    assert raw_pool.count_claims(connection, "raw-1") == 3


def test_claim_honours_supplier_variant_and_content_type(connection: Connection) -> None:
    _insert(connection, "raw-main", variant_id="main")
    _insert(connection, "raw-alt", variant_id="alt", now=_NOW + timedelta(minutes=1))
    _insert(connection, "raw-photo", content_type="photo")

    binding = _claim(connection, "item-1", supplier_variant_id="alt")

    assert binding is not None and binding.raw_id == "raw-alt"
    assert _claim(connection, "item-2", content_type="photo") is not None
    assert _claim(connection, "item-3", supplier_id="other") is None


def test_get_claim_binding_returns_the_joined_row_or_none(connection: Connection) -> None:
    _insert(connection, "raw-1", meta={"k": 1})
    binding = _claim(connection, "item-1")
    assert binding is not None

    stored = raw_pool.get_claim_binding(
        connection,
        profile_id="dating/profile_1",
        variant_id="main",
        item_key="item-1",
    )

    assert stored == binding
    assert stored is not None and stored.meta == {"k": 1}
    assert (
        raw_pool.get_claim_binding(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="missing",
        )
        is None
    )
