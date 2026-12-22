"""Supplier step controls: bindings under supplier/<id>, mode and reset."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.unit.common.supplier_helpers import add_supplier, make_variant

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import (
    get_state,
    upsert_state,
)
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepSettings,
    StepState,
)
from content_factory.services.steps.catalog import supplier_step_bindings
from content_factory.services.suppliers.registry import get_supplier
from content_factory.services.suppliers.steps import (
    reset_supplier_step,
    supplier_step_target,
    update_supplier_step_mode,
)

_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_OWNER = "supplier/feed"


def _variants() -> dict[str, object]:
    return {
        "main": make_variant("feed"),
        "extra": make_variant("feed", variant_id="extra"),
    }


def _gen_variants() -> dict[str, object]:
    steps = [
        {"id": "gen_step", "cube": "comfy", "inputs": {}, "config": {}},
        {
            "id": "stash",
            "cube": "stash",
            "inputs": {},
            "config": {"supplier_id": "feed", "type": "video"},
        },
    ]
    return {"main": {"type": "video", "steps": steps}}


def test_supplier_step_target_resolves_binding_and_owner(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", variants=_variants())
    supplier = get_supplier(tmp_path, "feed")

    target = supplier_step_target(tmp_path, "feed", "llm_step")

    assert target.owner_id == _OWNER
    assert target.binding.id == "llm_step"
    assert [entry.variant.id for entry in target.binding.entries] == ["main", "extra"]
    assert [binding.id for binding in supplier_step_bindings(supplier)] == [
        "llm_step",
        "local_step",
        "stash",
    ]


def test_supplier_step_target_rejects_missing_unknown_and_unsafe(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    with pytest.raises(SupplierError):
        supplier_step_target(tmp_path, "missing", "llm_step")
    with pytest.raises(SupplierError):
        supplier_step_target(tmp_path, "feed", "unknown")
    with pytest.raises(SupplierError):
        supplier_step_target(tmp_path, "../feed", "llm_step")
    with pytest.raises(ValueError):
        supplier_step_target(tmp_path, "feed", "bad.id")


def test_update_supplier_step_mode_stores_under_owner_and_preserves_refill_at(
    tmp_path: Path,
) -> None:
    add_supplier(tmp_path, "feed")

    view = update_supplier_step_mode(
        tmp_path,
        "feed",
        "llm_step",
        StepMode.MANUAL,
        config=_CONFIG,
        target=7,
        refill_at=3,
        now=_NOW,
    )

    assert view.profile_id == _OWNER
    assert view.step == "llm_step"
    assert (view.mode, view.target, view.refill_at) == (StepMode.MANUAL, 7, 3)

    second = update_supplier_step_mode(
        tmp_path,
        "feed",
        "llm_step",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )

    assert second.mode is StepMode.AUTO
    assert second.target == 7
    assert second.refill_at == 3

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        stored = read_step_settings(connection, _OWNER, "llm_step", _CONFIG, "llm")
        assert (stored.mode, stored.target, stored.refill_at) == (StepMode.AUTO, 7, 3)
        profile_rows = connection.execute("SELECT COUNT(*) FROM profiles").fetchone()
        assert profile_rows is not None and profile_rows[0] == 0
        step_settings = connection.execute(
            "SELECT COUNT(*) FROM step_settings WHERE profile_id = ?",
            ("dating/profile_1",),
        ).fetchone()
        assert step_settings is not None and step_settings[0] == 0
    finally:
        connection.close()


def test_update_llm_and_local_supplier_steps_keep_auto_defaults(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")

    llm_view = update_supplier_step_mode(
        tmp_path,
        "feed",
        "llm_step",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )
    local_view = update_supplier_step_mode(
        tmp_path,
        "feed",
        "local_step",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )

    assert (llm_view.profile_id, llm_view.mode, llm_view.limit) == (_OWNER, StepMode.MANUAL, 5)
    assert (local_view.profile_id, local_view.mode, local_view.limit) == (_OWNER, StepMode.AUTO, 5)


def test_update_supplier_generate_step_defaults_manual_limit_one(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", variants=_gen_variants())

    view = update_supplier_step_mode(
        tmp_path,
        "feed",
        "gen_step",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )

    assert (view.mode, view.limit, view.target, view.refill_at) == (StepMode.MANUAL, 1, 0, 0)


def test_update_supplier_step_mode_rejects_unknown_step(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")

    with pytest.raises(SupplierError):
        update_supplier_step_mode(
            tmp_path,
            "feed",
            "unknown",
            StepMode.AUTO,
            config=_CONFIG,
            now=_NOW,
        )


def test_reset_supplier_step_clears_guard_and_restores_default(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    update_supplier_step_mode(
        tmp_path,
        "feed",
        "llm_step",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            _OWNER,
            "llm_step",
            StepState(3, 6, _NOW_TEXT, None, None, _NOW_TEXT, "стоп"),
            _NOW_TEXT,
        )
        connection.commit()
    finally:
        connection.close()

    view = reset_supplier_step(tmp_path, "feed", "llm_step", config=_CONFIG, now=_NOW)

    assert view.profile_id == _OWNER
    assert view.step == "llm_step"
    assert view.mode is StepMode.AUTO
    assert (view.error_streak, view.idle_ticks, view.trip_reason) == (0, 0, None)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert get_state(connection, _OWNER, "llm_step") == EMPTY_STATE
        stored = connection.execute(
            "SELECT mode FROM step_settings WHERE profile_id = ? AND step = ?",
            (_OWNER, "llm_step"),
        ).fetchone()
        assert stored is not None and stored[0] == StepMode.AUTO.value
    finally:
        connection.close()


def test_reset_supplier_generation_returns_to_auto_with_its_default_limit(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed", variants=_gen_variants())
    update_supplier_step_mode(
        tmp_path,
        "feed",
        "gen_step",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
        target=4,
    )

    view = reset_supplier_step(tmp_path, "feed", "gen_step", config=_CONFIG, now=_NOW)

    assert view.mode is StepMode.AUTO
    assert view.step == "gen_step"
    assert view.limit == 1
    assert view.profile_id == _OWNER


def test_supplier_step_stored_settings_are_not_shared_with_profiles(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    update_supplier_step_mode(
        tmp_path,
        "feed",
        "llm_step",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )

    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        rows = connection.execute(
            "SELECT profile_id, step, mode FROM step_settings ORDER BY profile_id, step"
        ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [(_OWNER, "llm_step", "manual")]
    finally:
        connection.close()


def test_supplier_step_settings_default_row_is_not_persisted_on_read(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        settings = read_step_settings(connection, _OWNER, "llm_step", _CONFIG, "llm")
        assert isinstance(settings, StepSettings)
        assert settings.mode is StepMode.AUTO
        assert settings.limit == 5
        rows = connection.execute("SELECT COUNT(*) FROM step_settings").fetchone()
        assert rows is not None and rows[0] == 0
    finally:
        connection.close()
