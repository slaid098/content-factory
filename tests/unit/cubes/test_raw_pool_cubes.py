"""Raw pool stash and claim cubes plus migration 0035."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
from content_factory.services.cubes import default_registry
from content_factory.services.cubes.raw_pool import ClaimCube, StashCube
from content_factory.services.cubes.runner import (
    EnqueueItem,
    enqueue_items,
    run_step_pass,
)
from content_factory.services.cubes.state import ItemStatePort

_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


class _FakePort:
    """State port bound to a DB connection for direct cube tests."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.now = _NOW
        self.checkpoints: list[tuple[str, dict[str, Any]]] = []

    def checkpoint(
        self,
        item_key: str,
        state: dict[str, Any],
        **_: Any,
    ) -> bool:
        self.checkpoints.append((item_key, dict(state)))
        return True


def _connection(tmp_path: Path) -> Any:
    return connect(tmp_path / "data" / "db" / "db.sqlite3")


def _source(tmp_path: Path, name: str = "clip.mp4", content: bytes = b"raw-video") -> Path:
    path = tmp_path / "work" / "incoming" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _context(tmp_path: Path, *, variant_id: str = "main") -> CubeContext:
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    return CubeContext(
        data_dir=data_dir,
        work_dir=work_dir,
        variant_id=variant_id,
        owner_id="dating/profile_1",
        content_type="video",
    )


def _row(
    connection: Any,
    profile: str,
    variant_id: str,
    step_id: str,
    item_key: str,
) -> Any:
    row = queue.get_item(
        connection,
        profile_id=profile,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
    )
    assert row is not None
    return row


def test_migration_0035_creates_raw_pool_tables_idempotently(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        assert connection.has_table("raw_items")
        assert connection.has_table("raw_claims")
        assert connection.columns("raw_items") == {
            "raw_id",
            "supplier_id",
            "variant_id",
            "content_type",
            "path",
            "meta",
            "created_at",
        }
        assert connection.columns("raw_claims") == {
            "raw_id",
            "profile_id",
            "variant_id",
            "item_key",
            "claim_index",
            "created_at",
        }
        import importlib

        migration = importlib.import_module("content_factory.db.migrations.0035_raw_pool")
        migration.apply(connection)
        migration.apply(connection)
    finally:
        connection.close()


def test_stash_is_idempotent_and_records_file_under_raw(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        source = _source(tmp_path, name="movie.MP4")
        item = CubeItem(key="item-1", inputs={"media": str(source)})
        context = _context(tmp_path)
        port = ItemStatePort(_connection=connection, _now=_NOW)
        context = context.model_copy(update={"state": port})
        cube = StashCube()
        stash_config = {"supplier_id": "sup-1", "type": "video", "meta": {"k": 1}}
        first = cube.run([item], stash_config, context=context)
        second = cube.run([item], stash_config, context=context)
        assert first.outcomes[0].status.value == "ok"
        assert second.outcomes[0].status.value == "ok"
        expected_id = hashlib.sha256(b"sup-1:main:item-1").hexdigest()
        assert first.outcomes[0].outputs["raw_id"] == expected_id
        assert second.outcomes[0].outputs["raw_id"] == expected_id
        relative = f"raw/sup-1/main/{expected_id}.MP4"
        assert first.outcomes[0].outputs["path"] == relative
        assert Path(first.outcomes[0].outputs["media"]).is_file()
        assert len(raw_pool_db.list_raw_items(connection)) == 1
        assert raw_pool_db.get_raw_item(connection, expected_id).meta == {"k": 1}
        assert not (tmp_path / "data" / "content").exists()

        # A lost pool file is restored from the same input on repeat.
        Path(first.outcomes[0].outputs["media"]).unlink()
        restored = cube.run([item], {"supplier_id": "sup-1", "type": "video"}, context=context)
        assert restored.outcomes[0].status.value == "ok"
        assert Path(restored.outcomes[0].outputs["media"]).is_file()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("config", "content"),
    [
        ({"supplier_id": "Bad", "type": "video"}, b"x"),
        ({"supplier_id": "sup-1", "type": "audio"}, b"x"),
        ({"supplier_id": "sup-1", "type": "video"}, b""),
    ],
)
def test_stash_rejects_invalid_config_or_media_without_rows(
    tmp_path: Path,
    config: dict[str, Any],
    content: bytes,
) -> None:
    connection = _connection(tmp_path)
    try:
        source = _source(tmp_path, content=content)
        item = CubeItem(key="item-1", inputs={"media": str(source)})
        context = _context(tmp_path).model_copy(
            update={"state": ItemStatePort(_connection=connection, _now=_NOW)}
        )
        with pytest.raises(CubePermanentError):
            StashCube().run([item], config, context=context)
        assert raw_pool_db.count_raw_items(connection) == 0
    finally:
        connection.close()


def test_stash_rejects_symlink_and_missing_media(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        source = _source(tmp_path)
        link = tmp_path / "work" / "incoming" / "link.mp4"
        link.symlink_to(source)
        context = _context(tmp_path).model_copy(
            update={"state": ItemStatePort(_connection=connection, _now=_NOW)}
        )
        for inputs in ({"media": str(link)}, {}, {"media": str(tmp_path / "missing.mp4")}):
            with pytest.raises(CubePermanentError):
                StashCube().run(
                    [CubeItem(key="item-1", inputs=inputs)],
                    {"supplier_id": "sup-1", "type": "video"},
                    context=context,
                )
        assert raw_pool_db.count_raw_items(connection) == 0
    finally:
        connection.close()


def test_claim_empty_pool_retries_then_claims_and_checkpoints_state(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        step = "claim"
        config = {"supplier": "sup-1"}
        step_def = RecipeStep(id=step, cube="claim", inputs={}, config=config)
        variant = RecipeVariant(id="main", type=ContentType.VIDEO, steps=(step_def,))
        enqueue_items(
            connection,
            "dating/profile_1",
            [variant],
            [EnqueueItem("item-1", {}, {})],
            _NOW,
        )
        report = run_step_pass(
            connection,
            "dating/profile_1",
            variant,
            step_def,
            default_registry().resolve("claim"),
            config,
            CubeContext(
                data_dir=tmp_path / "data",
                work_dir=tmp_path / "work",
                state=ItemStatePort(),
            ),
            5,
            _NOW,
            owner="worker-1",
        )
        assert report.retry == 1
        row = _row(connection, "dating/profile_1", "main", step, "item-1")
        assert row.status == queue.STATUS_QUEUED
        assert row.reason == "no raw items for supplier sup-1"

        source = _source(tmp_path)
        stash_step = RecipeStep(
            id="stash",
            cube="stash",
            inputs={},
            config={"supplier_id": "sup-1", "type": "video"},
        )
        stash_variant = RecipeVariant(
            id="supplier-variant", type=ContentType.VIDEO, steps=(stash_step,)
        )
        enqueue_items(
            connection,
            "supplier/feed",
            [stash_variant],
            [EnqueueItem("stash-1", {"media": str(source)}, {})],
            _NOW,
        )
        run_step_pass(
            connection,
            "supplier/feed",
            stash_variant,
            stash_step,
            default_registry().resolve("stash"),
            {"supplier_id": "sup-1", "type": "video"},
            CubeContext(
                data_dir=tmp_path / "data",
                work_dir=tmp_path / "work",
                state=ItemStatePort(),
            ),
            5,
            _NOW,
            owner="worker-1",
        )

        report = run_step_pass(
            connection,
            "dating/profile_1",
            variant,
            step_def,
            default_registry().resolve("claim"),
            config,
            CubeContext(
                data_dir=tmp_path / "data",
                work_dir=tmp_path / "work",
                state=ItemStatePort(),
            ),
            5,
            _NOW,
            owner="worker-1",
        )
        assert report.ok == 1
        row = _row(connection, "dating/profile_1", "main", step, "item-1")
        assert row.status == queue.STATUS_DONE
        assert row.outputs["claim_index"] == 1
        assert row.outputs["supplier_id"] == "sup-1"
        assert row.outputs["variant_id"] == "supplier-variant"
        assert row.outputs["type"] == "video"
        assert Path(row.outputs["media"]).is_file()
        assert row.state["claim"] == {
            "raw_id": row.outputs["raw_id"],
            "supplier_id": "sup-1",
            "claim_index": 1,
        }
        events = [
            entry.event
            for entry in queue.list_journal(
                connection, "dating/profile_1", variant_id="main", item_key="item-1"
            )
        ]
        assert "state" in events
    finally:
        connection.close()


def test_claim_reuses_raw_between_profiles_and_variants_but_not_same_variant(
    tmp_path: Path,
) -> None:
    connection = _connection(tmp_path)
    try:
        source = _source(tmp_path)
        stash_cube = StashCube()
        stash_context = _context(tmp_path, variant_id="supplier-variant").model_copy(
            update={"state": ItemStatePort(_connection=connection, _now=_NOW)}
        )
        stashed = stash_cube.run(
            [CubeItem(key="raw-1", inputs={"media": str(source)})],
            {"supplier_id": "sup-1", "type": "video"},
            context=stash_context,
        )
        raw_id = stashed.outcomes[0].outputs["raw_id"]
        cube = ClaimCube()
        port = _FakePort(connection)

        def claim(profile: str, variant: str, key: str, state: dict[str, Any] | None = None):
            ctx = _context(tmp_path, variant_id=variant).model_copy(
                update={
                    "owner_id": profile,
                    "state": port,
                    "content_type": "video",
                }
            )
            item = CubeItem(key=key, state=state or {})
            return cube.run([item], {"supplier": "sup-1"}, context=ctx).outcomes[0]

        first = claim("dating/profile_1", "main", "item-1")
        assert first.status.value == "ok"
        assert first.outputs["raw_id"] == raw_id
        assert first.outputs["claim_index"] == 1
        assert raw_pool_db.count_claims(connection, raw_id) == 1
        # Same profile+variant on a new item gets a retry: the raw item is
        # already used there and the pool has no other raw.
        same_variant = claim("dating/profile_1", "main", "item-2")
        assert same_variant.status.value == "retry"
        assert same_variant.reason
        assert raw_pool_db.count_claims(connection, raw_id) == 1
        other_variant = claim("dating/profile_1", "second", "item-1")
        assert other_variant.status.value == "ok"
        assert other_variant.outputs["raw_id"] == raw_id
        assert other_variant.outputs["claim_index"] == 2
        assert raw_pool_db.count_claims(connection, raw_id) == 2
        other_profile = claim("dating/profile_2", "main", "item-1")
        assert other_profile.status.value == "ok"
        assert other_profile.outputs["raw_id"] == raw_id
        assert other_profile.outputs["claim_index"] == 3
        assert raw_pool_db.count_claims(connection, raw_id) == 3
        # A repeat item from durable state returns the same raw/claim_index.
        restored = claim(
            "dating/profile_1", "main", "item-1", state={"claim": first_raw_state(first)}
        )
        assert restored.status.value == "ok"
        assert restored.outputs["raw_id"] == raw_id
        assert restored.outputs["claim_index"] == 1
    finally:
        connection.close()


def first_raw_state(outcome: Any) -> dict[str, Any]:
    """Return the checkpointed claim state of a direct claim outcome."""
    return {
        "raw_id": outcome.outputs["raw_id"],
        "supplier_id": outcome.outputs["supplier_id"],
        "claim_index": outcome.outputs["claim_index"],
    }
