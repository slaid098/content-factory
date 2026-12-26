"""Dynamic recipe step ids: defaults by work type, DB and service controls."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.unit.common.profile_helpers import add_profile, add_recipe_profile

from content_factory.db.connection import connect
from content_factory.db.steps import (
    get_settings,
    get_state,
    list_settings,
    reset_state,
    upsert_settings,
    upsert_state,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.api import StepRunResponse
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
    TickOutcome,
    default_settings,
    is_safe_step_id,
    require_step_id,
)
from content_factory.services.steps import (
    list_step_views,
    record_tick,
    reset_profile,
    reset_step,
    update_profile_mode,
    update_step_mode,
)
from content_factory.services.steps import service as step_service
from content_factory.services.steps.catalog import profile_step_bindings

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW_TEXT = _NOW.isoformat()


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    yield connection
    connection.close()


@pytest.mark.parametrize(
    ("work_type", "mode", "limit"),
    [
        (WorkType.GENERATE, StepMode.MANUAL, 1),
        (WorkType.LLM, StepMode.AUTO, 5),
        (WorkType.LOCAL, StepMode.AUTO, 5),
        ("generate", StepMode.MANUAL, 1),
        ("llm", StepMode.AUTO, 5),
        ("local", StepMode.AUTO, 5),
    ],
)
def test_default_settings_follow_cube_work_type(
    work_type: WorkType | str,
    mode: StepMode,
    limit: int,
) -> None:
    settings = default_settings("dating/profile_1", "render_step", _CONFIG, work_type)

    assert settings == StepSettings(
        profile_id="dating/profile_1",
        step="render_step",
        mode=mode,
        target=0,
        refill_at=0,
        limit=limit,
        max_errors=3,
        max_idle_ticks=6,
    )


@pytest.mark.parametrize(
    ("step", "mode", "target", "refill_at", "limit"),
    [
        (StepName.GENERATION, StepMode.MANUAL, 20, 2, 1),
        (StepName.TEXT, StepMode.AUTO, 20, 2, 5),
        (StepName.ASSEMBLY, StepMode.AUTO, 20, 2, 5),
    ],
)
def test_default_settings_keep_legacy_steps(
    step: StepName,
    mode: StepMode,
    target: int,
    refill_at: int,
    limit: int,
) -> None:
    settings = default_settings("dating/profile_1", step, _CONFIG)

    assert settings.step is step
    assert settings.mode is mode
    assert settings.target == target
    assert settings.refill_at == refill_at
    assert settings.limit == limit
    assert settings.max_errors == 3
    assert settings.max_idle_ticks == 6


@pytest.mark.parametrize(
    "step",
    ["", "two words", "a/b", "..", "UPPER", "bad.id", "-leading", "a" * 65],
)
def test_step_ids_are_validated_before_sql(step: str) -> None:
    assert is_safe_step_id(step) is False
    with pytest.raises(ValueError, match="id шага"):
        require_step_id(step)


def test_safe_step_ids_accept_slug_bounded_length() -> None:
    assert is_safe_step_id("render_step-2")
    assert require_step_id("render_step-2") == "render_step-2"
    longest = "a" * 64
    assert require_step_id(longest) == longest


def test_db_roundtrip_of_dynamic_step_settings_and_state(connection: Connection) -> None:
    missing = get_settings(
        connection,
        "dating/profile_1",
        "llm_step",
        _CONFIG,
        WorkType.LLM,
    )
    assert missing.step == "llm_step"
    assert missing.mode is StepMode.AUTO
    assert missing.limit == 5
    assert missing.target == 0
    assert missing.refill_at == 0
    assert get_state(connection, "dating/profile_1", "llm_step") == EMPTY_STATE

    custom = StepSettings(
        profile_id="dating/profile_1",
        step="llm_step",
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=3,
        max_errors=2,
        max_idle_ticks=4,
    )
    upsert_settings(connection, custom, _NOW_TEXT)
    connection.commit()
    assert get_settings(connection, "dating/profile_1", "llm_step", _CONFIG, "llm") == custom
    assert (
        list_settings(
            connection,
            ["dating/profile_1", "dating/profile_2"],
            "llm_step",
            _CONFIG,
            "llm",
        )["dating/profile_1"]
        == custom
    )

    state = StepState(2, 1, _NOW_TEXT, None, None, _NOW_TEXT, "stop")
    upsert_state(connection, "dating/profile_1", "llm_step", state, _NOW_TEXT)
    connection.commit()
    assert get_state(connection, "dating/profile_1", "llm_step") == state
    reset_state(connection, "dating/profile_1", "llm_step")
    connection.commit()
    assert get_state(connection, "dating/profile_1", "llm_step") == EMPTY_STATE


def test_db_rejects_unsafe_dynamic_step_before_sql(connection: Connection) -> None:
    with pytest.raises(ValueError):
        get_settings(connection, "dating/profile_1", "bad/id", _CONFIG, WorkType.LLM)
    with pytest.raises(ValueError):
        get_state(connection, "dating/profile_1", "bad id")
    with pytest.raises(ValueError):
        upsert_settings(
            connection,
            StepSettings(
                profile_id="dating/profile_1",
                step="../escape",
                mode=StepMode.AUTO,
                target=0,
                refill_at=0,
                limit=5,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW_TEXT,
        )


def test_catalog_unions_recipe_steps_in_first_appearance_order(tmp_path: Path) -> None:
    add_recipe_profile(
        tmp_path,
        variants={
            "second": {
                "type": "video",
                "steps": [
                    {"id": "first", "cube": "llm"},
                    {"id": "second", "cube": "prompts"},
                ],
            },
            "first": {
                "type": "photo",
                "steps": [
                    {"id": "first", "cube": "llm"},
                    {"id": "third", "cube": "llm"},
                ],
            },
        },
    )
    from content_factory.services.profiles import get_profile

    bindings = profile_step_bindings(get_profile(tmp_path, "dating/profile_1"))

    assert [(binding.id, binding.work_type) for binding in bindings] == [
        ("first", WorkType.LLM),
        ("second", WorkType.LOCAL),
        ("third", WorkType.LLM),
    ]
    assert [entry.variant.id for entry in bindings[0].entries] == ["second", "first"]


def test_list_step_views_returns_recipe_steps_of_each_profile(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)
    add_profile(tmp_path, "dating", "profile_2")

    views = list_step_views(tmp_path, _CONFIG)

    recipe = [view for view in views if view.profile_id == "profile_1"]
    generation = [view for view in views if view.profile_id == "profile_2"]
    assert [view.step for view in recipe] == ["llm_step", "local_step", "generation"]
    assert [(view.mode, view.limit, view.target, view.refill_at) for view in recipe] == [
        (StepMode.AUTO, 5, 0, 0),
        (StepMode.AUTO, 5, 0, 0),
        (StepMode.MANUAL, 1, 20, 2),
    ]
    assert [view.step for view in generation] == ["vast", "clef", "mp4", "generation"]


def test_update_and_reset_dynamic_step_controls(tmp_path: Path) -> None:
    add_recipe_profile(tmp_path)

    updated = update_step_mode(
        tmp_path,
        "dating/profile_1",
        "llm_step",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )
    assert updated.step == "llm_step"
    assert updated.mode is StepMode.MANUAL

    updated_all = update_profile_mode(
        tmp_path,
        "dating/profile_1",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )
    assert [view.step for view in updated_all] == ["llm_step", "local_step", "generation"]
    assert all(view.mode is StepMode.AUTO for view in updated_all)

    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        upsert_state(
            connection,
            "dating/profile_1",
            "llm_step",
            StepState(3, 6, _NOW_TEXT, None, None, _NOW_TEXT, "стоп"),
            _NOW_TEXT,
        )
        connection.commit()
    finally:
        connection.close()

    reset_one = reset_step(
        tmp_path,
        "dating/profile_1",
        "llm_step",
        config=_CONFIG,
        now=_NOW,
    )
    assert reset_one.mode is StepMode.AUTO
    assert reset_one.error_streak == 0
    assert reset_one.idle_ticks == 0
    assert reset_one.trip_reason is None

    reset_all = reset_profile(tmp_path, "dating/profile_1", config=_CONFIG, now=_NOW)
    assert [view.step for view in reset_all] == ["llm_step", "local_step", "generation"]
    assert all(view.mode is StepMode.AUTO for view in reset_all)


def test_record_tick_trips_and_alerts_a_dynamic_step(
    connection: Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        step_service,
        "_send_trip_alert",
        lambda _connection, text, now: sent.append(text) or now,
    )
    monkeypatch.setattr(step_service, "save_alert_time", lambda *_args, **_kwargs: None)
    settings = StepSettings(
        profile_id="dating/profile_1",
        step="llm_step",
        mode=StepMode.AUTO,
        target=0,
        refill_at=0,
        limit=5,
        max_errors=1,
        max_idle_ticks=6,
    )
    upsert_settings(connection, settings, _NOW_TEXT)
    connection.commit()

    verdict = record_tick(connection, settings, TickOutcome.FAILED, now=_NOW, error="boom")

    assert verdict.reason is not None
    stored = get_settings(connection, "dating/profile_1", "llm_step", _CONFIG, "llm")
    state = get_state(connection, "dating/profile_1", "llm_step")
    assert stored.mode is StepMode.MANUAL
    assert state.tripped_at == _NOW_TEXT
    assert state.trip_reason == verdict.reason
    assert sent and "llm_step" in sent[0]


def test_step_run_response_is_frozen() -> None:
    response = StepRunResponse(profile_id="profile_1", step="llm_step")

    assert response.status == "started"
    assert response.flow_run_id is None
    with pytest.raises(ValidationError):
        response.status = "started"  # type: ignore[misc]


def test_list_step_views_logs_and_skips_a_broken_recipe_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(tmp_path, name="profile_1")
    add_recipe_profile(tmp_path, name="profile_2")
    (tmp_path / "profiles" / "dating" / "profile_2" / "profile.yaml").write_text(
        "recipe: broken\n",
        encoding="utf-8",
    )

    views = list_step_views(tmp_path, _CONFIG)

    assert [(view.profile_id, view.step) for view in views] == [
        ("profile_1", "llm_step"),
        ("profile_1", "local_step"),
        ("profile_1", "generation"),
    ]


def test_long_recipe_step_id_is_rejected_as_a_broken_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(tmp_path, name="profile_1")
    add_recipe_profile(tmp_path, name="profile_2")
    long_id = "a" * 65
    (tmp_path / "profiles" / "dating" / "profile_2" / "profile.yaml").write_text(
        "profile_type: shorts\n"
        "method: generation\n"
        "pipeline: [generation, assembly]\n"
        "language: ru\n"
        "niche: dating\n"
        "recipe:\n"
        "  variants:\n"
        "    main:\n"
        "      type: video\n"
        "      steps:\n"
        f"        - id: {long_id}\n"
        "          cube: llm\n",
        encoding="utf-8",
    )
    from content_factory.services.profiles import get_profile

    with pytest.raises(ProfileError):
        get_profile(tmp_path, "dating/profile_2")
    views = list_step_views(tmp_path, _CONFIG)

    assert [(view.profile_id, view.step) for view in views] == [
        ("profile_1", "llm_step"),
        ("profile_1", "local_step"),
        ("profile_1", "generation"),
    ]


def test_bindings_for_variants_rejects_an_overlong_step_id() -> None:
    from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
    from content_factory.services.steps.catalog import bindings_for_variants

    variants = (
        RecipeVariant(
            id="main",
            type="video",
            steps=(RecipeStep(id="a" * 65, cube="llm"),),
        ),
    )

    with pytest.raises(ProfileError, match="id шага"):
        bindings_for_variants(variants)


def test_recipe_step_ids_matching_legacy_names_keep_recipe_controls(tmp_path: Path) -> None:
    add_recipe_profile(
        tmp_path,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "generation", "cube": "prompts"},
                    {"id": "text", "cube": "llm"},
                    {"id": "uniq", "cube": "prompts"},
                    {"id": "uniq_qc", "cube": "llm"},
                ],
            }
        },
    )

    views = list_step_views(tmp_path, _CONFIG)

    assert [view.step for view in views] == ["generation", "text", "uniq", "uniq_qc"]
    assert all(not isinstance(view.step, StepName) for view in views)
    assert [(view.mode, view.limit, view.target) for view in views] == [
        (StepMode.AUTO, 5, 0),
        (StepMode.AUTO, 5, 0),
        (StepMode.AUTO, 5, 0),
        (StepMode.AUTO, 5, 0),
    ]

    updated = update_step_mode(
        tmp_path,
        "dating/profile_1",
        "uniq",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )
    assert updated.step == "uniq"
    assert not isinstance(updated.step, StepName)
    assert updated.mode is StepMode.AUTO
    assert updated.target == 0

    paused = update_profile_mode(
        tmp_path,
        "dating/profile_1",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )
    assert all(view.mode is StepMode.MANUAL for view in paused)
    resumed = update_profile_mode(
        tmp_path,
        "dating/profile_1",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )
    assert all(view.mode is StepMode.AUTO for view in resumed)
    assert all(view.target == 0 for view in resumed)

    reset_uniq = reset_step(
        tmp_path,
        "dating/profile_1",
        "uniq",
        config=_CONFIG,
        now=_NOW,
    )
    reset_qc = reset_step(
        tmp_path,
        "dating/profile_1",
        "uniq_qc",
        config=_CONFIG,
        now=_NOW,
    )
    assert reset_uniq.mode is StepMode.AUTO
    assert reset_qc.mode is StepMode.AUTO
    reset_all = reset_profile(tmp_path, "dating/profile_1", config=_CONFIG, now=_NOW)
    assert all(view.mode is StepMode.AUTO for view in reset_all)
