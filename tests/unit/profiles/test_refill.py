"""Pure profile refill decision: modes, targets and lane filters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings
from content_factory.services.profiles.refill import decide_refill

_GENERATION = (PipelineBlock.GENERATION, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY)
_UNIQ = (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.ASSEMBLY)


def _profile(
    profile_id: str,
    *,
    profile_type: ProfileType = ProfileType.SHORTS,
    method: ProductionMethod = ProductionMethod.GENERATION,
    pipeline: tuple[PipelineBlock, ...] = _GENERATION,
) -> ProfileInfo:
    category, name = profile_id.split("/", 1)
    return ProfileInfo(
        id=profile_id,
        category=category,
        name=name,
        language="ru",
        niche=category,
        dir=Path("/profiles") / category / name,
        profile_type=profile_type,
        method=method,
        pipeline=pipeline,
        width=512,
        height=896,
        audio=True,
    )


def _settings(
    profile_id: str,
    *,
    mode: StepMode = StepMode.AUTO,
    target: int = 20,
    refill_at: int = 2,
) -> StepSettings:
    return StepSettings(
        profile_id=profile_id,
        step=StepName.GENERATION,
        mode=mode,
        target=target,
        refill_at=refill_at,
        limit=1,
        max_errors=3,
        max_idle_ticks=6,
    )


def test_profile_without_settings_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    assert decide_refill([profile], {}, {}) is None


def test_manual_profile_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", mode=StepMode.MANUAL)},
        {"dating/profile_2": 0},
    )

    assert decision is None


def test_auto_profile_with_zero_target_is_not_chosen() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=0, refill_at=0)},
        {"dating/profile_2": 0},
    )

    assert decision is None


def test_enough_stock_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 3},
    )

    assert decision is None


def test_stock_at_target_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 20},
    )

    assert decision is None


def test_target_below_stock_is_idle() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=3, refill_at=1)},
        {"dating/profile_2": 5},
    )

    assert decision is None


def test_zero_stock_refills_to_the_stored_target() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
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
    )

    assert decision is not None
    assert decision.count == 18


def test_stored_target_and_threshold_are_used() -> None:
    profile = _profile("dating/profile_2")

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=5, refill_at=0)},
        {"dating/profile_2": 0},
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

    decision = decide_refill(profiles, settings, {})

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

    decision = decide_refill(profiles, settings, {})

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
    )

    assert decision is not None
    assert decision.count == 2


def test_posts_profile_refills_photo_stock() -> None:
    profile = _profile("dating/profile_2", profile_type=ProfileType.POSTS)

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2", target=10, refill_at=4)},
        {"dating/profile_2": 4},
    )

    assert decision == RefillDecision(
        profile_id="dating/profile_2",
        count=6,
        target=10,
        refill_at=4,
        content_type=ContentType.PHOTO,
    )


def test_uniq_profile_never_takes_part_in_generation_refill() -> None:
    profile = _profile(
        "uniq/shorts_ru",
        method=ProductionMethod.UNIQUEIZATION,
        pipeline=_UNIQ,
    )

    decision = decide_refill(
        [profile],
        {"uniq/shorts_ru": _settings("uniq/shorts_ru", target=10, refill_at=4)},
        {"uniq/shorts_ru": 0},
    )

    assert decision is None


def test_profile_without_generation_block_is_skipped() -> None:
    profile = _profile(
        "dating/profile_2",
        pipeline=(PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
    )
    profile = ProfileInfo(
        id=profile.id,
        category=profile.category,
        name=profile.name,
        language=profile.language,
        niche=profile.niche,
        dir=profile.dir,
        profile_type=profile.profile_type,
        method=profile.method,
        pipeline=(PipelineBlock.ASSEMBLY,),
    )

    decision = decide_refill(
        [profile],
        {"dating/profile_2": _settings("dating/profile_2")},
        {"dating/profile_2": 0},
    )

    assert decision is None


def test_programmatic_profile_takes_part_in_refill() -> None:
    profile = _profile(
        "script/shorts_ru",
        method=ProductionMethod.PROGRAMMATIC,
        pipeline=(PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
    )

    decision = decide_refill(
        [profile],
        {"script/shorts_ru": _settings("script/shorts_ru", target=3, refill_at=0)},
        {},
    )

    assert decision is not None
    assert decision.content_type is ContentType.VIDEO
