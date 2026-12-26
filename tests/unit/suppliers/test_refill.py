"""Raw-pool and recipe-queue refill logic, thresholds, pending and keys."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier, make_variant

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.db.raw_pool import insert_raw_item
from content_factory.db.steps import upsert_settings
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings
from content_factory.schemas.suppliers.registry import supplier_owner_id
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.profiles import list_profiles
from content_factory.services.profiles.recipe_refill import (
    next_recipe_seq,
    run_recipe_refill,
)
from content_factory.services.profiles.recipe_refill import (
    pending_item_count as recipe_pending_count,
)
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.suppliers.refill import (
    available_raw_count,
    next_supplier_seq,
    run_supplier_refill,
)
from content_factory.services.suppliers.refill import pending_item_count as supplier_pending_count
from content_factory.services.suppliers.registry import get_supplier, list_suppliers

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_SUPPLIER_OWNER = "supplier/feed"
_BASE_PROFILE = "dating/profile_1"
_GENERATED_DELIVERY = {
    "title": {
        "mode": "generated",
        "model": "profile-titles-model",
        "rules": "- Describe only what is visible in the frames.",
    }
}
_FIXED_DELIVERY = {"title": {"mode": "fixed", "value": "Название"}}


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _items(data_dir: Path, owner: str, *, variant_id: str | None = None) -> list[Any]:
    connection = _connection(data_dir)
    try:
        conditions = ["profile_id = ?"]
        params: list[object] = [owner]
        if variant_id is not None:
            conditions.append("variant_id = ?")
            params.append(variant_id)
        return list(
            connection.execute(
                f"SELECT item_key, variant_id, status FROM production_items "
                f"WHERE {' AND '.join(conditions)} ORDER BY variant_id, item_key",
                tuple(params),
            ).fetchall()
        )
    finally:
        connection.close()


def _add_raw(
    data_dir: Path,
    supplier_id: str,
    variant_id: str,
    count: int,
    *,
    content_type: str = "video",
    start: int = 0,
) -> list[str]:
    connection = _connection(data_dir)
    ids: list[str] = []
    try:
        for index in range(start, start + count):
            raw_id = f"{supplier_id}-{variant_id}-{index}"
            insert_raw_item(
                connection,
                raw_id=raw_id,
                supplier_id=supplier_id,
                variant_id=variant_id,
                content_type=content_type,
                path=f"raw/{supplier_id}/{variant_id}/{raw_id}.mp4",
                meta={},
                now=_NOW,
            )
            ids.append(raw_id)
        connection.commit()
    finally:
        connection.close()
    return ids


def _claim_raw(data_dir: Path, raw_id: str) -> None:
    connection = _connection(data_dir)
    try:
        connection.execute(
            """
            INSERT INTO raw_claims
                (raw_id, profile_id, variant_id, item_key, claim_index, created_at)
            VALUES (?, 'dating/profile_1', 'main', ?, 0, ?)
            """,
            (raw_id, f"claim-{raw_id}", _NOW_TEXT),
        )
        connection.commit()
    finally:
        connection.close()


def _set_recipe_step(
    data_dir: Path,
    profile_id: str,
    *,
    mode: StepMode = StepMode.AUTO,
    target: int = 5,
    refill_at: int = 2,
) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=StepName.GENERATION,
                mode=mode,
                target=target,
                refill_at=refill_at,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW_TEXT,
        )
        connection.commit()
    finally:
        connection.close()


def _set_supplier_step(
    data_dir: Path,
    supplier_id: str,
    step: str,
    *,
    mode: StepMode = StepMode.MANUAL,
) -> None:
    """Persist one supplier step settings row under its owner."""
    connection = _connection(data_dir)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=supplier_owner_id(supplier_id),
                step=step,
                mode=mode,
                target=0,
                refill_at=0,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW_TEXT,
        )
        connection.commit()
    finally:
        connection.close()


def _add_stock(
    data_dir: Path,
    profile_id: str,
    content_type: str,
    count: int,
    *,
    prefix: str = "clip",
    titled: bool = False,
) -> None:
    connection = _connection(data_dir)
    try:
        for index in range(count):
            stem = f"{prefix}{index}"
            path = f"content/dating/ru/{stem}.{'mp4' if content_type == 'video' else 'jpg'}"
            connection.execute(
                """
                INSERT INTO stock_items
                    (path, language, niche, content_type, profile_id, size, created_at)
                VALUES (?, 'ru', 'dating', ?, ?, 10, ?)
                """,
                (path, content_type, profile_id, _NOW_TEXT),
            )
        connection.commit()
    finally:
        connection.close()
    if titled:
        for index in range(count):
            add_title(
                data_dir / DB_DIR / DB_FILENAME,
                f"{prefix}{index}",
                f"Название {index}",
            )


def _profiles(data_dir: Path) -> tuple[ProfileInfo, ...]:
    return list_profiles(data_dir)


# ---------------------------------------------------------------------------
# supplier_refill


def test_supplier_refill_enqueues_deficit_for_each_variant(tmp_path: Path) -> None:
    variants = {
        "video_main": make_variant("feed", variant_id="video_main", content_type="video"),
        "photo_main": make_variant("feed", variant_id="photo_main", content_type="photo"),
    }
    add_supplier(tmp_path, "feed", target=4, refill_at=1, variants=variants)
    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert created == 8
    rows = _items(tmp_path, _SUPPLIER_OWNER)
    assert [(row[0], row[1]) for row in rows] == [
        (f"refill-{seq:06d}", "photo_main") for seq in range(1, 5)
    ] + [(f"refill-{seq:06d}", "video_main") for seq in range(1, 5)]


def test_supplier_refill_skips_when_available_above_threshold(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=5, refill_at=2)
    _add_raw(tmp_path, "feed", "main", 3)
    connection = _connection(tmp_path)
    try:
        assert available_raw_count(connection, "feed", "main") == 3
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert created == 0
    assert _items(tmp_path, _SUPPLIER_OWNER) == []


def test_supplier_refill_enqueues_exact_deficit_at_threshold_and_is_idempotent(
    tmp_path: Path,
) -> None:
    add_supplier(tmp_path, "feed", target=5, refill_at=2)
    _add_raw(tmp_path, "feed", "main", 2)
    connection = _connection(tmp_path)
    try:
        first = run_supplier_refill(connection, tmp_path, now=_NOW)
        second = run_supplier_refill(connection, tmp_path, now=_NOW)
        pending = supplier_pending_count(connection, _SUPPLIER_OWNER, "main")
        seq = next_supplier_seq(connection, _SUPPLIER_OWNER, "main")
    finally:
        connection.close()

    assert first == 3
    assert second == 0
    assert pending == 3
    assert seq == 3
    assert [row[0] for row in _items(tmp_path, _SUPPLIER_OWNER)] == [
        "refill-000001",
        "refill-000002",
        "refill-000003",
    ]


def test_supplier_refill_does_not_count_claimed_raw_items(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=1)
    raw_ids = _add_raw(tmp_path, "feed", "main", 2)
    _claim_raw(tmp_path, raw_ids[0])
    connection = _connection(tmp_path)
    try:
        assert available_raw_count(connection, "feed", "main") == 1
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert created == 3
    assert [row[0] for row in _items(tmp_path, _SUPPLIER_OWNER)] == [
        "refill-000001",
        "refill-000002",
        "refill-000003",
    ]


def test_supplier_refill_replaces_failed_item_with_monotonic_key(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=2, refill_at=0)
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 2
        connection.execute(
            """
            UPDATE production_items SET status = 'failed'
            WHERE profile_id = ? AND item_key = 'refill-000001'
            """,
            (_SUPPLIER_OWNER,),
        )
        connection.commit()
        assert supplier_pending_count(connection, _SUPPLIER_OWNER, "main") == 1
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
        keys = [row[0] for row in _items(tmp_path, _SUPPLIER_OWNER)]
    finally:
        connection.close()

    assert created == 1
    assert keys == ["refill-000001", "refill-000002", "refill-000003"]


def test_supplier_refill_counts_running_and_distinct_pending(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=3, refill_at=0)
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 3
        connection.execute(
            """
            UPDATE production_items SET status = 'running'
            WHERE profile_id = ? AND item_key = 'refill-000001'
            """,
            (_SUPPLIER_OWNER,),
        )
        connection.commit()
        pending = supplier_pending_count(connection, _SUPPLIER_OWNER, "main")
        again = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert pending == 3
    assert again == 0


def test_supplier_refill_only_refills_variant_below_threshold(tmp_path: Path) -> None:
    variants = {
        "video_main": make_variant("feed", variant_id="video_main", content_type="video"),
        "photo_main": make_variant("feed", variant_id="photo_main", content_type="photo"),
    }
    add_supplier(tmp_path, "feed", target=4, refill_at=1, variants=variants)
    _add_raw(tmp_path, "feed", "video_main", 2, content_type="video")
    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert created == 4
    rows = _items(tmp_path, _SUPPLIER_OWNER)
    assert {row[1] for row in rows} == {"photo_main"}
    assert [row[0] for row in rows] == [f"refill-{seq:06d}" for seq in range(1, 5)]


def test_supplier_refill_with_no_suppliers_is_noop(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 0
        add_supplier(tmp_path, "feed", target=3, refill_at=1)
        _add_raw(tmp_path, "feed", "main", 10)
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 0
    finally:
        connection.close()


def test_supplier_refill_stops_at_manual_step_and_resumes_at_auto(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=3, refill_at=1)
    _set_supplier_step(tmp_path, "feed", "llm_step", mode=StepMode.MANUAL)

    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 0
    finally:
        connection.close()

    assert _items(tmp_path, _SUPPLIER_OWNER) == []

    _set_supplier_step(tmp_path, "feed", "llm_step", mode=StepMode.AUTO)
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 3
    finally:
        connection.close()

    assert [row[0] for row in _items(tmp_path, _SUPPLIER_OWNER)] == [
        "refill-000001",
        "refill-000002",
        "refill-000003",
    ]


def test_supplier_refill_any_manual_step_pauses_only_that_supplier(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=2, refill_at=0)
    add_supplier(tmp_path, "other", target=2, refill_at=0)
    _set_supplier_step(tmp_path, "feed", "llm_step", mode=StepMode.AUTO)
    _set_supplier_step(tmp_path, "feed", "local_step", mode=StepMode.MANUAL)

    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
    finally:
        connection.close()

    assert created == 2
    assert _items(tmp_path, _SUPPLIER_OWNER) == []
    assert [row[0] for row in _items(tmp_path, "supplier/other")] == [
        "refill-000001",
        "refill-000002",
    ]


def test_supplier_refill_continues_the_sequence_after_pause_and_auto(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=2, refill_at=0)
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 2
        connection.execute(
            """
            UPDATE production_items SET status = 'failed'
            WHERE profile_id = ? AND item_key = 'refill-000001'
            """,
            (_SUPPLIER_OWNER,),
        )
        connection.commit()
    finally:
        connection.close()

    _set_supplier_step(tmp_path, "feed", "llm_step", mode=StepMode.MANUAL)
    connection = _connection(tmp_path)
    try:
        assert run_supplier_refill(connection, tmp_path, now=_NOW) == 0
    finally:
        connection.close()

    _set_supplier_step(tmp_path, "feed", "llm_step", mode=StepMode.AUTO)
    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, now=_NOW)
        seq = next_supplier_seq(connection, _SUPPLIER_OWNER, "main")
    finally:
        connection.close()

    assert created == 1
    assert seq == 3
    assert [row[0] for row in _items(tmp_path, _SUPPLIER_OWNER)] == [
        "refill-000001",
        "refill-000002",
        "refill-000003",
    ]


# ---------------------------------------------------------------------------
# recipe_refill


def _profile_with_variants(
    data_dir: Path,
    variants: dict[str, Any] | None = None,
    *,
    delivery: dict[str, Any] | None = None,
) -> ProfileInfo:
    values = {"delivery": delivery if delivery is not None else _FIXED_DELIVERY}
    add_recipe_profile(data_dir, variants=variants, values=values)
    return _profiles(data_dir)[0]


def _video_variants() -> dict[str, Any]:
    base = {"type": "video", "steps": [{"id": "llm_step", "cube": "llm"}]}
    return {"video_a": base, "video_b": dict(base)}


def test_recipe_refill_enqueues_deficit_and_is_idempotent(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path)
    _set_recipe_step(tmp_path, profile.id, target=5, refill_at=2)
    connection = _connection(tmp_path)
    try:
        first = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
        second = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert first == 5
    assert second == 0
    assert [row[0] for row in _items(tmp_path, profile.id)] == [
        f"refill-video-{seq:06d}" for seq in range(1, 6)
    ]


def test_recipe_refill_skips_missing_settings_manual_zero_target_and_threshold(
    tmp_path: Path,
) -> None:
    _profile_with_variants(tmp_path)
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 0
    finally:
        connection.close()

    _set_recipe_step(tmp_path, _BASE_PROFILE, mode=StepMode.MANUAL, target=5, refill_at=1)
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 0
    finally:
        connection.close()

    _set_recipe_step(tmp_path, _BASE_PROFILE, mode=StepMode.AUTO, target=0, refill_at=0)
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 0
    finally:
        connection.close()

    _set_recipe_step(tmp_path, _BASE_PROFILE, mode=StepMode.AUTO, target=3, refill_at=3)
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 0
    finally:
        connection.close()

    assert _items(tmp_path, _BASE_PROFILE) == []


def test_recipe_refill_counts_ready_stock_with_title_rule(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path, delivery=_GENERATED_DELIVERY)
    _set_recipe_step(tmp_path, profile.id, target=5, refill_at=1)
    _add_stock(tmp_path, profile.id, "video", 2, prefix="clip", titled=False)
    _set_recipe_step(tmp_path, profile.id, target=5, refill_at=1)
    # Only one of the two videos gets a title; the other does not close the gap.
    add_title(tmp_path / DB_DIR / DB_FILENAME, "clip0", "Название")
    connection = _connection(tmp_path)
    try:
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert created == 4


def test_recipe_refill_skips_when_ready_above_threshold(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path)
    _set_recipe_step(tmp_path, profile.id, target=5, refill_at=2)
    _add_stock(tmp_path, profile.id, "video", 3)
    connection = _connection(tmp_path)
    try:
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert created == 0


def test_recipe_refill_pending_closes_target_and_ignores_rejected(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path)
    _set_recipe_step(tmp_path, profile.id, target=4, refill_at=1)
    variants = profile_variants(profile)
    connection = _connection(tmp_path)
    try:
        enqueue_items(
            connection,
            profile.id,
            variants,
            [EnqueueItem(item_key="pending-1", inputs={})],
            _NOW,
        )
        enqueue_items(
            connection,
            profile.id,
            variants,
            [EnqueueItem(item_key="pending-2", inputs={})],
            _NOW,
        )
        pending = recipe_pending_count(connection, profile.id, ["main"])
        assert pending == 2
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 2
        connection.execute(
            """
            UPDATE production_items SET status = 'rejected'
            WHERE profile_id = ? AND item_key = 'pending-1'
            """,
            (profile.id,),
        )
        connection.commit()
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
        keys = [row[0] for row in _items(tmp_path, profile.id)]
    finally:
        connection.close()

    assert created == 1
    assert keys == [
        "pending-1",
        "pending-2",
        "refill-video-000001",
        "refill-video-000002",
        "refill-video-000003",
    ]


def test_recipe_refill_distributes_deficit_round_robin_without_multiplication(
    tmp_path: Path,
) -> None:
    profile = _profile_with_variants(tmp_path, variants=_video_variants())
    _set_recipe_step(tmp_path, profile.id, target=5, refill_at=2)
    connection = _connection(tmp_path)
    try:
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert created == 5
    rows = _items(tmp_path, profile.id)
    assert [(row[1], row[0]) for row in rows] == [
        ("video_a", "refill-video-000001"),
        ("video_a", "refill-video-000003"),
        ("video_a", "refill-video-000005"),
        ("video_b", "refill-video-000002"),
        ("video_b", "refill-video-000004"),
    ]


def test_recipe_refill_handles_mixed_video_and_photo_types_separately(tmp_path: Path) -> None:
    variants = {
        "video_main": {"type": "video", "steps": [{"id": "llm_step", "cube": "llm"}]},
        "photo_main": {"type": "photo", "steps": [{"id": "llm_step", "cube": "llm"}]},
    }
    profile = _profile_with_variants(tmp_path, variants=variants)
    _set_recipe_step(tmp_path, profile.id, target=3, refill_at=1)
    _add_stock(tmp_path, profile.id, "video", 2)
    connection = _connection(tmp_path)
    try:
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert created == 3
    rows = _items(tmp_path, profile.id)
    assert [(row[1], row[0]) for row in rows] == [
        ("photo_main", "refill-photo-000001"),
        ("photo_main", "refill-photo-000002"),
        ("photo_main", "refill-photo-000003"),
    ]


def test_recipe_refill_replaces_rejected_item_with_next_sequence(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path)
    _set_recipe_step(tmp_path, profile.id, target=2, refill_at=0)
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW) == 2
        connection.execute(
            """
            UPDATE production_items SET status = 'rejected'
            WHERE profile_id = ? AND item_key = 'refill-video-000001'
            """,
            (profile.id,),
        )
        connection.commit()
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
        seq = next_recipe_seq(connection, profile.id, "video")
        keys = [row[0] for row in _items(tmp_path, profile.id)]
    finally:
        connection.close()

    assert created == 1
    assert seq == 3
    assert keys == ["refill-video-000001", "refill-video-000002", "refill-video-000003"]


def test_recipe_refill_ignores_non_recipe_and_missing_profiles(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        assert run_recipe_refill(connection, tmp_path, (), now=_NOW) == 0
    finally:
        connection.close()


def test_recipe_refill_photo_does_not_require_title(tmp_path: Path) -> None:
    variants = {
        "photo_main": {"type": "photo", "steps": [{"id": "llm_step", "cube": "llm"}]},
    }
    profile = _profile_with_variants(tmp_path, variants=variants, delivery=_GENERATED_DELIVERY)
    _set_recipe_step(tmp_path, profile.id, target=3, refill_at=1)
    _add_stock(tmp_path, profile.id, "photo", 2)
    connection = _connection(tmp_path)
    try:
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert created == 0


def test_supplier_refill_uses_listed_suppliers_when_none_passed(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=1)
    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, suppliers=None, now=_NOW)
    finally:
        connection.close()

    assert created == 4


def test_supplier_refill_accepts_explicit_suppliers(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=1)
    supplier = get_supplier(tmp_path, "feed")
    connection = _connection(tmp_path)
    try:
        created = run_supplier_refill(connection, tmp_path, suppliers=[supplier], now=_NOW)
    finally:
        connection.close()

    assert created == 4
    assert [item.id for item in list_suppliers(tmp_path)] == ["feed"]


def test_supplier_refill_does_not_touch_profiles_or_stock(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=1)
    connection = _connection(tmp_path)
    try:
        run_supplier_refill(connection, tmp_path, now=_NOW)
        profiles = connection.execute("SELECT COUNT(*) FROM profiles").fetchone()
        stock = connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()
    finally:
        connection.close()

    assert profiles is not None and profiles[0] == 0
    assert stock is not None and stock[0] == 0


def test_recipe_refill_video_ready_and_pending_combined(tmp_path: Path) -> None:
    profile = _profile_with_variants(tmp_path)
    _set_recipe_step(tmp_path, profile.id, target=4, refill_at=2)
    _add_stock(tmp_path, profile.id, "video", 2)
    variants = profile_variants(profile)
    connection = _connection(tmp_path)
    try:
        enqueue_items(
            connection,
            profile.id,
            variants,
            [EnqueueItem(item_key="pending-1", inputs={})],
            _NOW,
        )
        ready_plus_pending = 2 + recipe_pending_count(connection, profile.id, ["main"])
        created = run_recipe_refill(connection, tmp_path, _profiles(tmp_path), now=_NOW)
    finally:
        connection.close()

    assert ready_plus_pending == 3
    assert created == 1
    assert [row[0] for row in _items(tmp_path, profile.id) if row[0].startswith("refill-")] == [
        "refill-video-000001"
    ]


def test_raw_pool_insert_helper_is_used_consistently(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=1, refill_at=0)
    _add_raw(tmp_path, "feed", "main", 1)
    connection = _connection(tmp_path)
    try:
        items = raw_pool_db.list_raw_items(connection, supplier_id="feed")
    finally:
        connection.close()

    assert [item.raw_id for item in items] == ["feed-main-0"]
