"""Profile service: partial refill updates and broken storage handling."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import (
    add_profile,
    add_profile_photo,
    add_profile_video,
    add_recipe_profile,
    set_profile_step,
)

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import OperationalError
from content_factory.db.steps import upsert_settings, upsert_state
from content_factory.exceptions.errors import (
    ProfileStorageError,
    ProfileValidationError,
)
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.api import (
    LanguageOption,
    ProfileResponse,
    ProfileUpdateRequest,
)
from content_factory.schemas.profiles.preview import ProfilePreview
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    StepState,
)
from content_factory.services.profiles import service as profiles_service
from content_factory.services.profiles import settings as profile_settings
from content_factory.services.profiles.registry import get_profile

_GLOBAL = GeneratorConfig(target=20, refill_at=2)
_MOMENT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _update(
    data_dir: Path,
    payload: ProfileUpdateRequest,
) -> ProfileResponse:
    return profiles_service.update_profile_settings(
        data_dir,
        "dating/profile_1",
        payload,
        output_dir=data_dir / "generated",
        global_config=_GLOBAL,
        now=_MOMENT,
    )


def _add_recipe_uniq_profile(data_dir: Path) -> Path:
    """Create a recipe-only uniqueization profile without legacy fields."""
    return add_recipe_profile(
        data_dir,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["uniq", "qc", "assembly"],
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "uniq_step", "cube": "uniq"},
                    {"id": "qc_step", "cube": "uniq_qc"},
                ],
            }
        },
    )


def _write_looks(directory: Path, payload: object) -> None:
    (directory / "looks.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True),
        encoding="utf-8",
    )


def _set_step(
    data_dir: Path,
    profile_id: str,
    step: StepName,
    mode: StepMode,
) -> None:
    """Persist one step row with project defaults and the requested mode."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step=step,
                mode=mode,
                target=20,
                refill_at=2,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _MOMENT.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def _trip_step(
    data_dir: Path,
    profile_id: str,
    step: StepName,
    reason: str,
    *,
    tripped_at: str = _MOMENT.isoformat(),
) -> None:
    """Persist a tripped guard state of one step."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            profile_id,
            step,
            StepState(3, 6, tripped_at, None, None, tripped_at, reason),
            tripped_at,
        )
        connection.commit()
    finally:
        connection.close()


def _views(data_dir: Path) -> tuple[ProfileResponse, ...]:
    return profiles_service.list_profile_views(
        data_dir,
        output_dir=data_dir / "generated",
        global_config=_GLOBAL,
    )


def test_list_profile_views_without_profiles_is_empty(tmp_path: Path) -> None:
    assert (
        profiles_service.list_profile_views(
            tmp_path,
            output_dir=tmp_path / "generated",
            global_config=_GLOBAL,
        )
        == ()
    )


def test_list_profile_views_filters_by_language(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="de")
    add_profile(tmp_path, "dating", "profile_2", language="en")
    add_profile(tmp_path, "auto", "profile_3", language="de", niche="auto")

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="de",
    )

    assert [view.id for view in views] == ["profile_3", "profile_1"]
    assert all(view.language_label == "Немецкий" for view in views)


def test_list_profile_views_filters_by_niche(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1", niche="dating")
    add_profile(tmp_path, "dating", "profile_2", niche="overlay")
    add_profile(tmp_path, "auto", "profile_3", niche="dating")

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        niche="dating",
    )

    assert [view.id for view in views] == ["profile_3", "profile_1"]


def test_list_profile_views_combines_language_and_niche(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="de", niche="dating")
    add_profile(tmp_path, "dating", "profile_2", language="de", niche="overlay")
    add_profile(tmp_path, "auto", "profile_3", language="en", niche="dating")

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="de",
        niche="dating",
    )

    assert [view.id for view in views] == ["profile_1"]


def test_list_profile_views_returns_empty_for_an_unknown_language(tmp_path: Path) -> None:
    add_profile(tmp_path, language="de")

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="ka",
    )

    assert views == ()


def test_list_profile_views_counts_stock_only_for_matching_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="de")
    add_profile(tmp_path, "dating", "profile_2", language="en")
    counted: list[str] = []

    def _count(
        _connection: Connection,
        _db_path: Path,
        profile_id: str,
        **_kwargs: object,
    ) -> int:
        counted.append(profile_id)
        return 0

    monkeypatch.setattr(profiles_service, "count_ready", _count)

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="de",
    )

    assert [view.id for view in views] == ["profile_1"]
    assert counted and set(counted) == {"dating/profile_1"}


def test_list_profiles_response_counts_stock_only_for_matching_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="de")
    add_profile(tmp_path, "dating", "profile_2", language="en")
    counted: list[str] = []

    def _count(
        _connection: Connection,
        _db_path: Path,
        profile_id: str,
        **_kwargs: object,
    ) -> int:
        counted.append(profile_id)
        return 0

    monkeypatch.setattr(profiles_service, "count_ready", _count)

    response = profiles_service.list_profiles_response(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="de",
    )

    assert [profile.id for profile in response.profiles] == ["profile_1"]
    assert counted and set(counted) == {"dating/profile_1"}
    assert response.total == 2


def test_list_profiles_response_counts_before_filter(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="de", niche="dating")
    add_profile(tmp_path, "dating", "profile_2", language="en", niche="overlay")
    add_profile(tmp_path, "auto", "profile_3", language="en", niche="dating")

    response = profiles_service.list_profiles_response(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
        language="de",
        niche="dating",
    )

    assert [profile.id for profile in response.profiles] == ["profile_1"]
    assert response.total == 3
    assert response.niches == ("dating", "overlay")
    assert [(option.code, option.label) for option in response.languages] == [
        ("en", "Английский"),
        ("de", "Немецкий"),
    ]


def test_list_profiles_response_adds_an_unknown_profile_language(tmp_path: Path) -> None:
    add_profile(tmp_path, language="kaz")

    response = profiles_service.list_profiles_response(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert response.profiles[0].language_label == "KAZ"
    assert LanguageOption(code="kaz", label="KAZ") in response.languages
    codes = [option.code for option in response.languages]
    assert len(set(codes)) == len(codes)


def test_list_profiles_response_without_profiles_returns_the_catalog(
    tmp_path: Path,
) -> None:
    response = profiles_service.list_profiles_response(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert response.profiles == ()
    assert response.total == 0
    assert response.niches == ()
    assert response.languages == ()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ([{"age": 30}, {"age": 40}], 2),
        ({"looks": []}, 0),
        ({"looks": [{"age": 30}]}, 1),
        ("возраст", None),
        ({"cards": [{"age": 30}]}, None),
    ],
)
def test_list_profile_views_reports_the_card_count(
    tmp_path: Path,
    payload: object,
    expected: int | None,
) -> None:
    directory = add_profile(tmp_path)
    _write_looks(directory, payload)

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert views[0].cards == expected


def test_list_profile_views_without_looks_yaml_reports_no_cards(tmp_path: Path) -> None:
    add_profile(tmp_path)

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert [view.id for view in views] == ["profile_1"]
    assert views[0].cards is None


def test_list_profile_views_keeps_a_profile_with_broken_looks_yaml(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    directory = add_profile(tmp_path)
    (directory / "looks.yaml").write_text("looks: [\n", encoding="utf-8")

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert [view.id for view in views] == ["profile_1"]
    assert views[0].cards is None
    assert any(
        record["level"].name == "WARNING" and "looks.yaml" in record["message"]
        for record in log_records
    )


def test_update_returns_the_card_count(tmp_path: Path) -> None:
    directory = add_profile(tmp_path)
    _write_looks(directory, {"looks": [{"age": 30}]})

    view = _update(tmp_path, ProfileUpdateRequest(mode=StepMode.AUTO))

    assert view.cards == 1


def test_update_rejects_oversized_stored_target(tmp_path: Path) -> None:
    add_profile(tmp_path)
    set_profile_step(tmp_path, "dating/profile_1", target=2000, refill_at=1)

    with pytest.raises(ProfileValidationError, match="target"):
        _update(tmp_path, ProfileUpdateRequest(mode=StepMode.AUTO))


def test_read_error_maps_to_storage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)

    def _fail(
        _connection: Connection,
        _profile_id: str,
        _step: StepName,
        _config: object,
    ) -> object:
        raise OperationalError("schema is locked")

    monkeypatch.setattr(profile_settings, "read_stored_settings", _fail)

    with pytest.raises(ProfileStorageError, match="прочитать"):
        _update(tmp_path, ProfileUpdateRequest(mode=StepMode.AUTO))


def test_write_connect_error_maps_to_storage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)
    original_connect = profile_settings.connect
    calls = 0

    def _connect(path: Path) -> Connection:
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_connect(path)
        raise OperationalError("cannot open")

    monkeypatch.setattr(profile_settings, "connect", _connect)

    with pytest.raises(ProfileStorageError, match="сохранить"):
        _update(tmp_path, ProfileUpdateRequest(mode=StepMode.AUTO))


def test_write_error_maps_to_storage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)

    def _fail(*args: object, **kwargs: object) -> None:
        raise OperationalError("disk is full")

    monkeypatch.setattr(profile_settings, "upsert_settings", _fail)

    with pytest.raises(ProfileStorageError, match="сохранить"):
        _update(tmp_path, ProfileUpdateRequest(mode=StepMode.AUTO))


def test_counters_fall_back_when_connect_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)

    def _fail(_path: Path) -> Connection:
        raise OperationalError("cannot open")

    monkeypatch.setattr(profiles_service, "sync_stock", lambda _data_dir: 0)
    monkeypatch.setattr(profiles_service, "connect", _fail)

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert views[0].stock == 0
    assert views[0].target == 20
    assert views[0].mode is StepMode.MANUAL
    assert views[0].trip_reason is None


def test_counters_fall_back_when_read_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)

    def _fail(
        _connection: Connection,
        _db_path: Path,
        _profile_id: str,
        **_kwargs: object,
    ) -> int:
        raise OperationalError("table is locked")

    monkeypatch.setattr(profiles_service, "count_ready", _fail)

    views = profiles_service.list_profile_views(
        tmp_path,
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert views[0].stock == 0


def test_profile_mode_requires_every_pipeline_step_to_be_auto(tmp_path: Path) -> None:
    add_profile(tmp_path)

    assert _views(tmp_path)[0].mode is StepMode.MANUAL

    _set_step(tmp_path, "dating/profile_1", StepName.GENERATION, StepMode.AUTO)
    assert _views(tmp_path)[0].mode is StepMode.AUTO

    _set_step(tmp_path, "dating/profile_1", StepName.TEXT, StepMode.MANUAL)
    assert _views(tmp_path)[0].mode is StepMode.MANUAL


def test_uniq_profile_mode_aggregates_uniq_qc_and_assembly(tmp_path: Path) -> None:
    _add_recipe_uniq_profile(tmp_path)

    view = _views(tmp_path)[0]
    assert view.mode is StepMode.MANUAL

    for step in (StepName.UNIQ, StepName.UNIQ_QC, StepName.ASSEMBLY):
        _set_step(tmp_path, "uniq/shorts_ru", step, StepMode.AUTO)
    assert _views(tmp_path)[0].mode is StepMode.AUTO

    _set_step(tmp_path, "uniq/shorts_ru", StepName.UNIQ_QC, StepMode.MANUAL)
    assert _views(tmp_path)[0].mode is StepMode.MANUAL


def test_profile_trip_reason_comes_from_any_pipeline_step(tmp_path: Path) -> None:
    add_profile(tmp_path)
    _set_step(tmp_path, "dating/profile_1", StepName.GENERATION, StepMode.AUTO)
    _set_step(tmp_path, "dating/profile_1", StepName.TEXT, StepMode.AUTO)
    _set_step(tmp_path, "dating/profile_1", StepName.ASSEMBLY, StepMode.MANUAL)
    _trip_step(
        tmp_path,
        "dating/profile_1",
        StepName.TEXT,
        "текст упал",
        tripped_at="2026-05-01T12:00:00+00:00",
    )
    _trip_step(
        tmp_path,
        "dating/profile_1",
        StepName.ASSEMBLY,
        "сборка упала",
        tripped_at="2026-05-01T13:00:00+00:00",
    )

    view = _views(tmp_path)[0]

    assert view.mode is StepMode.MANUAL
    assert view.trip_reason == "сборка упала"


def test_preview_for_profile_delegates_to_preview_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)
    seen: list[str] = []
    expected = ProfilePreview(tmp_path / "preview.jpg", "image/jpeg")

    def _preview(_data_dir: Path, profile: object) -> ProfilePreview:
        seen.append(str(profile))
        return expected

    monkeypatch.setattr(profiles_service, "profile_preview", _preview)

    assert profiles_service.preview_for_profile(tmp_path, "dating/profile_1") == expected
    assert seen == [str(get_profile(tmp_path, "dating/profile_1"))]


def test_get_profile_view_counts_video_stock(tmp_path: Path) -> None:
    add_profile(tmp_path)
    add_profile_video(tmp_path, filename="dating_profile_1_001.mp4")
    add_profile_video(tmp_path, filename="dating_profile_1_002.mp4")
    db_path = tmp_path / DB_DIR / DB_FILENAME
    add_title(db_path, "dating_profile_1_001", "Первое название")
    add_title(db_path, "dating_profile_1_002", "Второе название")
    set_profile_step(tmp_path, "dating/profile_1", target=7, refill_at=3)

    view = profiles_service.get_profile_view(
        tmp_path,
        "dating/profile_1",
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert view.stock == 2
    assert view.profile_type == "shorts"
    assert view.outputs == (ContentType.VIDEO,)
    assert view.target == 7
    assert view.refill_at == 3
    assert view.mode is StepMode.AUTO


def test_get_profile_view_counts_photo_stock_of_a_posts_profile(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    add_profile_photo(tmp_path)
    set_profile_step(tmp_path, "dating/profile_1", target=7, refill_at=3)

    view = profiles_service.get_profile_view(
        tmp_path,
        "dating/profile_1",
        output_dir=tmp_path / "generated",
        global_config=_GLOBAL,
    )

    assert view.stock == 1
    assert view.profile_type == "posts"
    assert view.outputs == (ContentType.PHOTO,)
    assert view.target == 7


def test_update_stores_the_step_pair(tmp_path: Path) -> None:
    add_profile(tmp_path)

    view = _update(tmp_path, ProfileUpdateRequest(target=10, refill_at=4))

    assert view.target == 10
    assert view.refill_at == 4


def test_recipe_uniqueization_view_has_no_legacy_uniq_fields(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    _add_recipe_uniq_profile(tmp_path)

    views = _views(tmp_path)

    assert len(views) == 2
    by_method = {view.method.value: view for view in views}
    uniq = by_method["uniqueization"]
    assert uniq.audio is False
    assert "content_id" not in uniq.model_dump()
    assert "engine_profile" not in uniq.model_dump()
    assert "uniq_output_dir" not in uniq.model_dump()
