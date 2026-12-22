"""Scheduled supplier and recipe refill flows: outcomes and idempotence."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.raw_pool import insert_raw_item
from content_factory.db.steps import upsert_settings
from content_factory.flows.recipe_refill.flow import recipe_refill
from content_factory.flows.supplier_refill.flow import supplier_refill
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC).isoformat()
_SUPPLIER_OWNER = "supplier/feed"
_PROFILE_OWNER = "dating/profile_1"


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Point flows at an isolated data directory and reset cached settings."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _keys(data_dir: Path, owner: str) -> list[str]:
    connection = _connection(data_dir)
    try:
        rows = connection.execute(
            "SELECT item_key FROM production_items WHERE profile_id = ? ORDER BY item_key",
            (owner,),
        ).fetchall()
    finally:
        connection.close()
    return [str(row[0]) for row in rows]


def _set_recipe_step(
    data_dir: Path,
    *,
    mode: StepMode = StepMode.AUTO,
    target: int = 3,
    refill_at: int = 1,
) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=_PROFILE_OWNER,
                step=StepName.GENERATION,
                mode=mode,
                target=target,
                refill_at=refill_at,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _add_raw(data_dir: Path, count: int) -> None:
    connection = _connection(data_dir)
    try:
        for index in range(count):
            insert_raw_item(
                connection,
                raw_id=f"feed-main-{index}",
                supplier_id="feed",
                variant_id="main",
                content_type="video",
                path=f"raw/feed/main/{index}.mp4",
                meta={},
                now=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
            )
        connection.commit()
    finally:
        connection.close()


def _add_video_stock(data_dir: Path, count: int) -> None:
    connection = _connection(data_dir)
    try:
        for index in range(count):
            path = f"content/dating/ru/clip{index}.mp4"
            connection.execute(
                """
                INSERT INTO stock_items
                    (path, language, niche, content_type, profile_id, size, created_at)
                VALUES (?, 'ru', 'dating', 'video', ?, 10, ?)
                """,
                (path, _PROFILE_OWNER, _NOW),
            )
        connection.commit()
    finally:
        connection.close()
    for index in range(count):
        add_title(data_dir / DB_DIR / DB_FILENAME, f"clip{index}", f"Название {index}")


def test_flows_are_callable_and_named() -> None:
    assert callable(supplier_refill)
    assert supplier_refill.name == "supplier_refill"
    assert callable(recipe_refill)
    assert recipe_refill.name == "recipe_refill"


def test_supplier_refill_flow_is_idle_without_suppliers(tmp_path: Path) -> None:
    assert supplier_refill.fn() == "idle"
    assert _keys(tmp_path, _SUPPLIER_OWNER) == []


def test_supplier_refill_flow_enqueues_then_is_idle(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=3, refill_at=1)

    first = supplier_refill.fn()
    second = supplier_refill.fn()

    assert first == "enqueued"
    assert second == "idle"
    assert _keys(tmp_path, _SUPPLIER_OWNER) == [
        "refill-000001",
        "refill-000002",
        "refill-000003",
    ]


def test_supplier_refill_flow_respects_existing_raw_stock(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=2)
    _add_raw(tmp_path, 2)

    outcome = supplier_refill.fn()

    assert outcome == "enqueued"
    assert _keys(tmp_path, _SUPPLIER_OWNER) == ["refill-000001", "refill-000002"]


def test_supplier_refill_flow_idle_when_raw_above_threshold(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", target=4, refill_at=1)
    _add_raw(tmp_path, 2)

    assert supplier_refill.fn() == "idle"
    assert _keys(tmp_path, _SUPPLIER_OWNER) == []


def test_recipe_refill_flow_is_idle_without_profiles(tmp_path: Path) -> None:
    assert recipe_refill.fn() == "idle"


def test_recipe_refill_flow_enqueues_then_is_idle(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)
    _set_recipe_step(tmp_path, target=3, refill_at=1)

    first = recipe_refill.fn()
    second = recipe_refill.fn()

    assert first == "enqueued"
    assert second == "idle"
    assert _keys(tmp_path, _PROFILE_OWNER) == [
        "refill-video-000001",
        "refill-video-000002",
        "refill-video-000003",
    ]


def test_recipe_refill_flow_skips_manual_profile(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)
    _set_recipe_step(tmp_path, mode=StepMode.MANUAL, target=3, refill_at=1)

    assert recipe_refill.fn() == "idle"
    assert _keys(tmp_path, _PROFILE_OWNER) == []


def test_recipe_refill_flow_counts_stock_and_skips_ready(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)
    _set_recipe_step(tmp_path, target=4, refill_at=2)
    _add_video_stock(tmp_path, 2)

    outcome = recipe_refill.fn()

    assert outcome == "enqueued"
    assert len(_keys(tmp_path, _PROFILE_OWNER)) == 2


def test_recipe_refill_flow_idle_when_ready_above_threshold(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)
    _set_recipe_step(tmp_path, target=4, refill_at=1)
    _add_video_stock(tmp_path, 2)

    assert recipe_refill.fn() == "idle"
    assert _keys(tmp_path, _PROFILE_OWNER) == []
