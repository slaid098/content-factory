"""Pure profile refill decision: modes, targets and edge cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings
from content_factory.services.profiles.refill import decide_refill

_VIDEO = frozenset({ContentType.VIDEO})
_PHOTO = frozenset({ContentType.PHOTO})
_BOTH = frozenset({ContentType.VIDEO, ContentType.PHOTO})


def _profile(
    profile_id: str,
    outputs: frozenset[ContentType] = _VIDEO,
) -> ProfileInfo:
    category, name = profile_id.split("/", 1)
    return ProfileInfo(
        id=profile_id,
        category=category,
        name=name,
        language="ru",
        niche=category,
        width=512,
        height=896,
        audio=True,
        dir=Path("/profiles") / category / name,
        outputs=outputs,
    )


def _settings(
    profile_id: str,
    *,
    mode: StepMode = StepMode.AUTO,
    target: int = 20,
    refill_at: int = 2,
    photo_target: int = 0,
    photo_refill_at: int = 0,
) -> StepSettings:
    return StepSettings(
        profile_id=profile_id,
        step=StepName.GENERATION,
        mode=mode,
        target=target,
        refill_at=refill_at,
        photo_target=photo_target,
        photo_refill_at=photo_refill_at,
        limit=1,
        max_errors=3,
        max_idle_ticks=6,
    )


def test_profile_without_settings_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    assert decide_refill([profile], {}, {"dating/profile_2": 0}, {}) is None


def test_manual_profile_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", mode=StepMode.MANUAL)},
        {"dating/profile_2": 0},
        {},
    )

    assert decision is None


def test_auto_profile_with_zero_target_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=0, refill_at=0)},
        {"dating/profile_2": 0},
        {},
    )

    assert decision is None


def test_enough_stock_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 3},
        {},
    )

    assert decision is None


def test_stock_at_target_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 20},
        {},
    )

    assert decision is None


def test_target_below_stock_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=3, refill_at=1)},
        {"dating/profile_2": 5},
        {},
    )

    assert decision is None


def test_zero_stock_refills_to_the_stored_target() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {},
        {},
    )

    assert decision == RefillDecision(
        profile_id="dating/profile_2",
        count=20,
        target=20,
        refill_at=2,
        content_type=ContentType.VIDEO,
    )


def test_stock_at_threshold_refills_the_deficit() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 2},
        {},
    )

    assert decision is not None
    assert decision.count == 18


def test_stored_target_and_threshold_are_used() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=5, refill_at=0)},
        {"dating/profile_2": 0},
        {},
    )

    assert decision == RefillDecision(
        profile_id="dating/profile_2",
        count=5,
        target=5,
        refill_at=0,
        content_type=ContentType.VIDEO,
    )


def test_first_profile_by_id_is_chosen() -> None:
    profiles = [_profile("z/profile_1"), _profile("b/profile_1"), _profile("a/profile_1")]
    settings = {
        "z/profile_1": _settings("z/profile_1", target=5, refill_at=0),
        "b/profile_1": _settings("b/profile_1", target=4, refill_at=0),
        "a/profile_1": _settings("a/profile_1", target=3, refill_at=0),
    }

    decision = decide_refill(profiles, settings, {}, {})

    assert decision is not None
    assert decision.profile_id == "a/profile_1"
    assert decision.count == 3


def test_profile_with_invalid_settings_is_skipped(
    log_records: list[dict[str, Any]],
) -> None:
    profiles = [_profile("a/profile_1"), _profile("b/profile_1")]
    settings = {
        "a/profile_1": _settings("a/profile_1", target=5, refill_at=5),
        "b/profile_1": _settings("b/profile_1", target=4, refill_at=1),
    }

    decision = decide_refill(profiles, settings, {}, {})

    assert decision is not None
    assert decision.profile_id == "b/profile_1"
    assert any(
        record["level"].name == "WARNING" and "a/profile_1" in record["message"]
        for record in log_records
    )


def test_auto_profile_without_stock_entry_counts_as_zero() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=2, refill_at=1)},
        {"other/profile_1": 100},
        {},
    )

    assert decision is not None
    assert decision.count == 2


def test_photo_deficit_is_filled_when_video_stock_is_full() -> None:
    profile = _profile("dating/profile_2", _BOTH)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=10, photo_refill_at=4)},
        {"dating/profile_2": 20},
        {"dating/profile_2": 4},
    )

    assert decision == RefillDecision(
        profile_id="dating/profile_2",
        count=6,
        target=10,
        refill_at=4,
        content_type=ContentType.PHOTO,
    )


def test_video_is_chosen_before_photo_when_both_are_low() -> None:
    profile = _profile("dating/profile_2", _BOTH)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=10, photo_refill_at=0)},
        {"dating/profile_2": 0},
        {"dating/profile_2": 0},
    )

    assert decision is not None
    assert decision.content_type is ContentType.VIDEO
    assert decision.count == 20


def test_photo_only_profile_never_gets_a_video_batch() -> None:
    profile = _profile("dating/profile_2", _PHOTO)

    decision = decide_refill(
        [profile],
        {
            "dating/profile_2": _settings(
                "dating/profile_2",
                target=5,
                refill_at=0,
                photo_target=10,
                photo_refill_at=0,
            )
        },
        {"dating/profile_2": 0},
        {"dating/profile_2": 0},
    )

    assert decision is not None
    assert decision.content_type is ContentType.PHOTO
    assert decision.count == 10


def test_video_only_profile_never_gets_a_photo_batch() -> None:
    profile = _profile("dating/profile_2", _VIDEO)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=10, photo_refill_at=0)},
        {"dating/profile_2": 20},
        {"dating/profile_2": 0},
    )

    assert decision is None


def test_zero_photo_target_disables_photo_refill() -> None:
    profile = _profile("dating/profile_2", _PHOTO)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {},
        {"dating/profile_2": 0},
    )

    assert decision is None


def test_photo_stock_above_threshold_is_idle() -> None:
    profile = _profile("dating/profile_2", _PHOTO)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=10, photo_refill_at=4)},
        {},
        {"dating/profile_2": 5},
    )

    assert decision is None


def test_photo_threshold_not_below_target_is_skipped(
    log_records: list[dict[str, Any]],
) -> None:
    profile = _profile("dating/profile_2", _PHOTO)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=5, photo_refill_at=5)},
        {},
        {"dating/profile_2": 0},
    )

    assert decision is None
    assert any(
        record["level"].name == "WARNING" and "dating/profile_2" in record["message"]
        for record in log_records
    )


def test_zero_photo_target_with_nonzero_threshold_is_logged(
    log_records: list[dict[str, Any]],
) -> None:
    profile = _profile("dating/profile_2", _PHOTO)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", photo_target=0, photo_refill_at=3)},
        {},
        {"dating/profile_2": 0},
    )

    assert decision is None
    assert any(
        record["level"].name == "WARNING" and "photo" in record["message"] for record in log_records
    )


def test_photo_candidates_follow_profile_id_order() -> None:
    profiles = [_profile("z/profile_1", _PHOTO), _profile("a/profile_1", _PHOTO)]
    settings = {
        "z/profile_1": _settings("z/profile_1", photo_target=10, photo_refill_at=0),
        "a/profile_1": _settings("a/profile_1", photo_target=4, photo_refill_at=0),
    }

    decision = decide_refill(profiles, settings, {}, {})

    assert decision is not None
    assert decision.profile_id == "a/profile_1"
    assert decision.content_type is ContentType.PHOTO
    assert decision.count == 4


def test_photo_is_not_starved_by_video_shortage_of_another_profile() -> None:
    profiles = [_profile("b/profile_1", _BOTH), _profile("a/profile_1", _BOTH)]
    settings = {
        "a/profile_1": _settings("a/profile_1", photo_target=10, photo_refill_at=0),
        "b/profile_1": _settings("b/profile_1", photo_target=10, photo_refill_at=0),
    }
    video = {"a/profile_1": 0, "b/profile_1": 0}
    photo = {"a/profile_1": 0, "b/profile_1": 0}

    first = decide_refill(profiles, settings, video, photo)

    assert first == RefillDecision(
        profile_id="a/profile_1",
        count=20,
        target=20,
        refill_at=2,
        content_type=ContentType.VIDEO,
    )

    filled_video = {"a/profile_1": 20, "b/profile_1": 0}
    second = decide_refill(profiles, settings, filled_video, photo)

    assert second == RefillDecision(
        profile_id="a/profile_1",
        count=10,
        target=10,
        refill_at=0,
        content_type=ContentType.PHOTO,
    )
