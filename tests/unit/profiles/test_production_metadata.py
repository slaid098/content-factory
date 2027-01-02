"""Metadata of pipeline stages, producers and checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.profile_text_helpers import profile_db_id, seed_check
from tests.unit.generator.helpers import make_profile

from content_factory.config.runtime import default_config
from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import CRITERIA, FLOORS, PASS_SCORE
from content_factory.schemas.profiles.pipeline import PipelineCheckContract
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.schemas.steps.settings import StepMode
from content_factory.services.production import metadata
from content_factory.services.production import qa as production_qa
from content_factory.services.production import registry as producer_registry
from content_factory.services.profiles.registry import get_profile
from content_factory.services.profiles.service import get_profile_detail


class _FakeProducer:
    """Minimal producer accepted by the process registry."""

    @property
    def supported_outputs(self) -> frozenset[Any]:
        from content_factory.schemas.generator.pipeline import ArtifactKind

        return frozenset({ArtifactKind.VIDEO})

    def plan_layer(self, layer: Any, context: Any) -> tuple[Any, ...]:
        del layer, context
        return ()

    def produce_layer(self, layer: Any, inputs: Any, context: Any) -> tuple[Any, ...]:
        del layer, inputs, context
        return ()


def _assert_complete_check_metadata(check_id: str, check: PipelineCheckContract) -> None:
    """Assert every public field of a registered check metadata is filled."""
    assert check.id == check_id
    assert check.name
    assert check.description
    assert check.flow
    assert check.mode is not None
    if check.schedule_status == "known":
        assert check.schedule
        assert check.tick
    else:
        assert check.schedule is None
        assert check.tick is None
    assert check.engine
    assert check.rules
    assert check.thresholds
    assert isinstance(check.prompt_links, tuple)
    assert isinstance(check.rubric_links, tuple)


def _assert_complete_producer_metadata(
    producer_id: str,
    producer: PipelineCheckContract,
) -> None:
    """Assert explicit producer metadata has the required fields."""
    assert producer.id == producer_id
    assert producer.name
    assert producer.description
    assert producer.kind == "producer"
    assert producer.engine
    assert producer.outputs
    assert producer.rules
    assert isinstance(producer.prompts, tuple)


def _uniq_recipe_profile(
    data_dir: Path,
    *,
    checks: list[dict[str, Any]] | None = None,
) -> Path:
    """Create a recipe-only uniqueization profile for metadata tests."""
    return add_recipe_profile(
        data_dir,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        checks=checks,
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "uniq_step", "cube": "uniq"},
                        {"id": "qc_step", "cube": "uniq_qc"},
                    ],
                }
            }
        },
    )


def test_every_registered_check_and_producer_has_metadata() -> None:
    checks = metadata.all_checks_metadata()
    producers = metadata.all_producers_metadata()

    for name in production_qa.available():
        assert name in checks
    for name in production_qa.default_checks().available():
        assert name in checks
    for name in set(producer_registry.available()) - {"uniq"}:
        assert name in producers
    for name in ("clef", "jade", "check_video", "check_image", "titles", "sidecar"):
        check = checks[name]
        assert check.id == name
        assert check.name
        assert check.description
        assert check.kind in {"check", "gate", "artifact"}
    for name in ("vast", "script", "card"):
        producer = producers[name]
        assert producer.id == name
        assert producer.name
        assert producer.description
        assert producer.kind == "producer"


def test_retired_uniq_metadata_is_not_exposed() -> None:
    producers = metadata.all_producers_metadata()
    checks = metadata.all_checks_metadata()

    assert "uniq" not in producers
    assert "uniq_qc" not in checks
    with pytest.raises(ProfileError, match="нет метаданных producer 'uniq'"):
        metadata.producer_contract("uniq")
    with pytest.raises(ProfileError, match="нет метаданных проверки 'uniq_qc'"):
        metadata.check_contract("uniq_qc")
    assert "uniq" not in producer_registry.available()


def test_clef_metadata_matches_the_frame_checker_source() -> None:
    clef = metadata.check_contract("clef")

    assert clef.name == "Clef FrameChecker"
    assert clef.vision is True
    assert clef.preflight is True
    assert clef.question_ids == ("back", "short_skirt", "cleavage", "all_skin", "nude")
    assert set(clef.questions) == set(clef.question_ids)
    assert clef.frames == clef.frame_count == 12
    assert clef.frame_range["start_percent"] == 2
    assert clef.frame_range["end_percent"] == 98
    assert clef.frame_range["last_frame"] is True
    assert clef.thresholds["default"] == 0.5
    assert clef.thresholds["nude"] == 0.3
    assert clef.threshold == 0.5
    assert clef.nude_threshold == 0.3


def test_jade_metadata_matches_the_rubric_schema() -> None:
    jade = metadata.check_contract("jade")

    assert jade.criteria == CRITERIA
    assert jade.pass_score == PASS_SCORE == 80
    assert jade.floors == dict(FLOORS)
    assert jade.floors == {
        "hook": 6,
        "scene": 6,
        "punch": 6,
        "voice": 5,
        "audience": 5,
        "variety": 5,
        "format": 7,
    }
    assert jade.attempts == 4
    assert jade.temperature == 0
    assert jade.prompts == ("text_prompt.txt", "jade.rubric")
    assert jade.prompt_links == jade.prompts
    assert jade.rubric_links
    assert jade.rubric_links[0].endswith("generator.jade:_RUBRIC")


def test_media_checks_metadata_matches_generator_qa() -> None:
    video = metadata.check_contract("check_video")
    image = metadata.check_contract("check_image")

    assert video.name == "check_video"
    assert video.min_bytes == 10 * 1024
    assert video.min_kib == 10
    assert video.require_video is True
    assert video.require_audio == "if_profile_audio"
    assert video.exact_size is True
    assert video.duration_tolerance["min_seconds"] == 0.75
    assert video.duration_tolerance["ratio"] == 0.15
    assert video.duration_tolerance["formula"] == "max(min_seconds, expected_seconds * ratio)"

    assert image.name == "check_image"
    assert image.jpeg is True
    assert image.non_empty is True
    assert image.exact_size is True
    assert image.vision is False
    assert image.vision_checks is False


def test_titles_and_sidecar_metadata() -> None:
    titles = metadata.check_contract("titles")
    sidecar = metadata.check_contract("sidecar")
    card = metadata.producer_contract("card")

    assert titles.min_length == titles.min_chars == 15
    assert titles.max_length == titles.max_chars == 70
    assert titles.min_words == 2
    assert titles.max_words == 7
    assert titles.engine == "llm-vision"
    assert titles.vision is True
    assert titles.sidecar is True
    assert titles.flow == "titles"
    assert titles.prefect_deployment == "titles"
    assert titles.mode is StepMode.AUTO
    assert titles.schedule == titles.tick == "*/10 * * * *"
    assert titles.schedule_status == "known"
    assert titles.active is True
    assert sidecar.sidecar is True
    assert sidecar.kind == "artifact"
    assert sidecar.format == "json"

    assert card.engine == "PIL"
    assert card.outputs == ("photo",)
    assert card.prompts == ()
    assert any("vision" in rule for rule in card.rules)


def test_missing_check_metadata_fails_explicitly() -> None:
    try:
        production_qa.register("new_check", production_qa.QA_SOURCE)

        with pytest.raises(ProfileError, match="нет метаданных проверки 'new_check'"):
            metadata.check_contract("new_check")
        with pytest.raises(ProfileError, match="нет метаданных проверки 'new_check'"):
            metadata.all_checks_metadata()
    finally:
        production_qa.reset()


def test_missing_producer_metadata_fails_explicitly() -> None:
    try:
        producer_registry.register("new_producer", _FakeProducer)

        with pytest.raises(ProfileError, match="нет метаданных producer 'new_producer'"):
            metadata.all_producers_metadata()
    finally:
        producer_registry.reset()


def test_incomplete_explicit_metadata_fails_explicitly() -> None:
    try:
        production_qa.register("partial_check", production_qa.QA_SOURCE)
        metadata.register_check_metadata(
            "partial_check",
            name="Partial",
            description="",
            stage="source",
            engine="python",
            rules=[],
            thresholds={},
        )
        with pytest.raises(ProfileError, match="неполные метаданные проверки 'partial_check'"):
            metadata.check_contract("partial_check")

        producer_registry.register("partial_producer", _FakeProducer)
        metadata.register_producer_metadata(
            "partial_producer",
            name="Partial",
            description="",
            engine="python",
            outputs=[],
            rules=[],
        )
        with pytest.raises(ProfileError, match="неполные метаданные producer 'partial_producer'"):
            metadata.all_producers_metadata()
    finally:
        production_qa.reset()
        producer_registry.reset()


def test_dynamic_check_and_producer_appear_in_profile_metadata(tmp_path: Path) -> None:
    try:
        production_qa.register("dynamic_check", production_qa.QA_SOURCE)
        metadata.register_check_metadata(
            "dynamic_check",
            name="Dynamic check",
            description="Dynamic QA check metadata",
            stage="source",
            engine="python",
            rules=["проверяет динамический этап"],
            thresholds={"limit": 1},
        )
        producer_registry.register("dynamic_producer", _FakeProducer)
        metadata.register_producer_metadata(
            "dynamic_producer",
            name="Dynamic producer",
            description="Dynamic producer metadata",
            engine="python",
            outputs=["video"],
            rules=["пишет видео"],
            prompts=[],
        )
        checks = metadata.all_checks_metadata()
        producers = metadata.all_producers_metadata()
        assert "dynamic_check" in checks
        assert "dynamic_producer" in producers
        _assert_complete_check_metadata("dynamic_check", checks["dynamic_check"])
        _assert_complete_producer_metadata("dynamic_producer", producers["dynamic_producer"])

        root = tmp_path / PROFILES_DIR
        make_profile(
            root,
            "dating/profile_1",
            audio=False,
            recipe={
                "variants": {
                    "main": {
                        "type": "video",
                        "steps": [
                            {"id": "dynamic_producer", "cube": "background"},
                            {"id": "clef", "cube": "clef"},
                            {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
                            {"id": "dynamic_check", "cube": "clef"},
                        ],
                    }
                }
            },
        )
        info = get_profile(tmp_path, "dating/profile_1")
        loaded = get_profile_detail(
            tmp_path,
            "profile_1",
            output_dir=tmp_path / "generated",
            global_config=default_config().generator,
        )
        assert info.public_id == "profile_1"
        generation = loaded.stages[0]
        assert generation.producer == "dynamic_producer"
        assert generation.producer_metadata is not None
        assert generation.producer_metadata.id == "dynamic_producer"
        assert [check.id for check in generation.checks] == ["clef", "dynamic_check"]
        dynamic_check = generation.checks[1]
        assert dynamic_check.id == "dynamic_check"
        assert dynamic_check.stage == "source"
        assert dynamic_check.flow == generation.flow
        assert dynamic_check.schedule == generation.schedule
        assert dynamic_check.mode == generation.mode
        assert generation.checks[0].schedule_status == generation.schedule_status
        assert dynamic_check.schedule_status == generation.schedule_status
    finally:
        production_qa.reset()
        producer_registry.reset()


def test_static_check_keeps_explicit_unknown_and_none_context() -> None:
    try:
        production_qa.register("static_unknown", production_qa.QA_SOURCE)
        metadata.register_check_metadata(
            "static_unknown",
            name="Static unknown",
            description="Static check with explicit missing schedule",
            stage="source",
            engine="python",
            rules=["keeps explicit unknown schedule"],
            thresholds={"limit": 1},
            flow="titles",
            mode="manual",
            schedule=None,
            cron=None,
            tick=None,
            active=None,
            schedule_active=None,
            schedule_status="unknown",
            prefect_deployment="titles",
        )

        check = metadata.check_contract("static_unknown")

        assert check.flow == "titles"
        assert check.mode is StepMode.MANUAL
        assert check.schedule is None
        assert check.cron is None
        assert check.tick is None
        assert check.active is None
        assert check.schedule_active is None
        assert check.schedule_status == "unknown"
        assert check.prefect_deployment == "titles"
    finally:
        production_qa.reset()


def test_prefect_schedule_reader_handles_manual_missing_and_unknown(tmp_path: Path) -> None:
    deployments = metadata.load_prefect_deployments()
    assert deployments is not None
    assert deployments
    assert deployments["titles"]["schedule"] == "*/10 * * * *"

    known = metadata.deployment_view("titles")
    assert known["schedule_status"] == "known"
    assert known["tick"] == "*/10 * * * *"

    unknown = metadata.deployment_view("absent_deployment")
    assert unknown["schedule_status"] == "unknown"
    assert unknown["active"] is None
    assert unknown["tick"] is None

    missing = metadata.prefect_overview(tmp_path / "missing.yaml")
    assert missing == {
        "available": False,
        "status": "unknown",
        "deployments": {},
        "schedules": {},
    }


def test_static_stage_metadata_covers_every_block() -> None:
    stages = metadata.stage_contracts_metadata()
    assert [stage.id for stage in stages] == [
        PipelineBlock.GENERATION.value,
        PipelineBlock.TEXT.value,
        PipelineBlock.ASSEMBLY.value,
    ]
    assert all(isinstance(stage.checks, tuple) for stage in stages)
    assert all(
        isinstance(check, PipelineCheckContract) for stage in stages for check in stage.checks
    )
    by_block = {stage.id: stage for stage in stages}
    assert [check.id for check in by_block["assembly"].checks] == [
        "check_video",
        "check_image",
        "sidecar",
        "titles",
    ]
    assert by_block["generation"].flow == "generation"
    assert by_block["text"].flow == "text"
    assert by_block["assembly"].flow == "assembly"
    assert all(stage.schedule is None for stage in stages)
    assert all(stage.schedule_status == "unknown" for stage in stages)


def test_every_registered_check_has_complete_static_metadata() -> None:
    for check_id, check in metadata.all_checks_metadata().items():
        _assert_complete_check_metadata(check_id, check)
    for producer_id, producer in metadata.all_producers_metadata().items():
        _assert_complete_producer_metadata(producer_id, producer)


def test_profile_detail_fails_explicitly_when_check_metadata_is_missing(
    tmp_path: Path,
) -> None:
    try:
        production_qa.register("orphan_check", production_qa.QA_FINAL)
        root = tmp_path / PROFILES_DIR
        make_profile(
            root,
            "dating/profile_1",
            audio=False,
            recipe={
                "variants": {
                    "main": {
                        "type": "video",
                        "steps": [
                            {"id": "vast", "cube": "background"},
                            {"id": "clef", "cube": "clef"},
                            {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
                            {"id": "orphan_check", "cube": "clef"},
                        ],
                    }
                }
            },
        )

        with pytest.raises(ProfileError, match="нет метаданных проверки 'orphan_check'"):
            get_profile_detail(
                tmp_path,
                "profile_1",
                output_dir=tmp_path / "generated",
                global_config=default_config().generator,
            )
    finally:
        production_qa.reset()


def test_profile_detail_exposes_selected_declarative_checks_with_full_texts(
    tmp_path: Path,
) -> None:
    _uniq_recipe_profile(
        tmp_path,
        checks=[
            {
                "id": "clef_profile",
                "kind": "clef",
                "stage": "qc",
                "questions": {"glitch": "YAML вопрос"},
                "thresholds": {"glitch": 0.9},
            },
            {
                "id": "judge_profile",
                "kind": "llm",
                "stage": "qc",
                "rubric": "YAML РУБРИКА",
                "criteria": ("clarity",),
            },
        ],
    )
    profile_id = profile_db_id(tmp_path, "uniq/shorts_ru")
    seed_check(
        tmp_path,
        profile_id,
        check_id="clef_profile",
        kind="clef",
        stage="qc",
        position=0,
        name="Профильный Clef",
        description="Профильный Clef",
        model="clef-x",
        reasoning_effort=None,
        prompt="Проверь артефакты кадра.",
        thresholds={"glitch": 0.4},
        frames=6,
        pass_score=None,
    )
    seed_check(
        tmp_path,
        profile_id,
        check_id="judge_profile",
        kind="llm",
        stage="qc",
        position=1,
        name="Судья",
        description="Судья копии",
        model="judge-x",
        reasoning_effort="high",
        prompt="ПОЛНЫЙ ТЕКСТ РУБРИКИ",
        criteria=("clarity", "branding"),
        floors={"clarity": 8},
        pass_score=85,
        artifact="video",
    )

    detail = get_profile_detail(
        tmp_path,
        "uniq/shorts_ru",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )

    stages = {stage.id: stage for stage in detail.stages}
    assembly = stages[PipelineBlock.ASSEMBLY.value]
    assert [check.id for check in assembly.checks] == ["clef_profile", "judge_profile"]
    clef = assembly.checks[0]
    assert clef.questions == {}
    assert clef.prompt == "Проверь артефакты кадра."
    assert clef.thresholds["glitch"] == 0.4
    assert clef.frames == 6 and clef.model == "clef-x"
    assert clef.description == "Профильный Clef"
    assert "profile.yaml#checks.clef_profile.prompt" in clef.prompt_links
    assert clef.vision is True
    judge = assembly.checks[1]
    assert judge.prompt == "ПОЛНЫЙ ТЕКСТ РУБРИКИ"
    assert judge.rubric is None
    assert judge.criteria == ("clarity", "branding")
    assert judge.floors == {"clarity": 8} and judge.pass_score == 85
    assert judge.temperature == 0
    assert judge.model == "judge-x"
    assert judge.reasoning_effort == "high"
    assert judge.artifact == "video"
    assert judge.vision is True
    assert "profile.yaml#checks.judge_profile.prompt" in judge.prompt_links
    assert "profile.yaml#checks.judge_profile.criteria" in judge.prompt_links


def test_profile_check_vision_follows_resolved_artifact(tmp_path: Path) -> None:
    _uniq_recipe_profile(tmp_path)
    uniq_id = profile_db_id(tmp_path, "uniq/shorts_ru")
    seed_check(
        tmp_path,
        uniq_id,
        check_id="clef_profile",
        kind="clef",
        stage="qc",
        position=0,
        prompt="Проверь копию.",
        pass_score=None,
    )
    seed_check(
        tmp_path,
        uniq_id,
        check_id="judge_auto",
        kind="llm",
        stage="qc",
        position=1,
        prompt="Оцени копию.",
    )
    seed_check(
        tmp_path,
        uniq_id,
        check_id="judge_video",
        kind="llm",
        stage="qc",
        position=2,
        prompt="Оцени видео.",
        artifact="video",
    )
    seed_check(
        tmp_path,
        uniq_id,
        check_id="check_declared",
        kind="deterministic",
        stage="qc",
        position=3,
        prompt=None,
        params={"checks": ["mp4"]},
        pass_score=None,
    )
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    dating_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_check(
        tmp_path,
        dating_id,
        check_id="judge_card",
        kind="llm",
        stage="assembly",
        position=0,
        prompt="Оцени карточку.",
    )
    seed_check(
        tmp_path,
        dating_id,
        check_id="judge_text",
        kind="llm",
        stage="assembly",
        position=1,
        prompt="Оцени текст.",
        artifact="text",
    )
    seed_check(
        tmp_path,
        dating_id,
        check_id="check_declared",
        kind="deterministic",
        stage="assembly",
        position=2,
        prompt=None,
        params={"checks": ["mp4"], "expected_seconds": 5.0},
        pass_score=None,
    )

    uniq = get_profile_detail(
        tmp_path,
        "uniq/shorts_ru",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )
    uniq_checks = {
        check.id: check
        for stage in uniq.stages
        for check in stage.checks
        if check.id.startswith(("clef_", "judge_", "check_"))
    }
    assert uniq_checks["clef_profile"].vision is True
    assert uniq_checks["judge_auto"].vision is True
    assert uniq_checks["judge_video"].vision is True
    assert uniq_checks["check_declared"].vision is False

    text = get_profile_detail(
        tmp_path,
        "dating/profile_2",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )
    text_checks = {
        check.id: check
        for stage in text.stages
        for check in stage.checks
        if check.id.startswith(("judge_", "check_"))
    }
    assert text_checks["judge_card"].vision is False
    assert text_checks["judge_text"].vision is False
    assert text_checks["check_declared"].vision is False


def test_profile_detail_keeps_prompt_only_llm_check_out_of_rubric(tmp_path: Path) -> None:
    _uniq_recipe_profile(tmp_path)
    seed_check(
        tmp_path,
        profile_db_id(tmp_path, "uniq/shorts_ru"),
        check_id="judge_prompt",
        kind="llm",
        stage="qc",
        position=0,
        prompt="Оцени только промпт",
        criteria=("clarity",),
        pass_score=70,
    )

    detail = get_profile_detail(
        tmp_path,
        "uniq/shorts_ru",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )

    stages = {stage.id: stage for stage in detail.stages}
    assembly = stages[PipelineBlock.ASSEMBLY.value]
    judge = assembly.checks[0]
    assert judge.rubric is None
    assert judge.rubric_links == ()
    assert judge.prompt == "Оцени только промпт"
    assert "profile.yaml#checks.judge_prompt.prompt" in judge.prompt_links
    assert "profile.yaml#checks.judge_prompt.criteria" in judge.prompt_links


def test_recipe_profile_keeps_its_declared_check_sets(tmp_path: Path) -> None:
    root = tmp_path / PROFILES_DIR
    make_profile(root, "dating/profile_1", audio=False)

    detail = get_profile_detail(
        tmp_path,
        "dating/profile_1",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )

    stages = {stage.id: stage for stage in detail.stages}
    assert [check.id for check in stages["generation"].checks] == ["clef"]
    assert [check.id for check in stages["text"].checks] == []
    assert [check.id for check in stages["assembly"].checks] == ["check_video", "titles"]


def test_recipe_sidecar_step_does_not_break_profile_detail(tmp_path: Path) -> None:
    root = tmp_path / PROFILES_DIR
    make_profile(
        root,
        "dating/profile_1",
        audio=False,
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "vast", "cube": "background"},
                        {"id": "clef", "cube": "clef"},
                        {"id": "mp4", "cube": "check", "config": {"kind": "video"}},
                        {"id": "sidecar", "cube": "sidecar"},
                    ],
                }
            }
        },
    )

    detail = get_profile_detail(
        tmp_path,
        "dating/profile_1",
        output_dir=tmp_path / "generated",
        global_config=default_config().generator,
    )

    stages = {stage.id: stage for stage in detail.stages}
    assert [check.id for check in stages["assembly"].checks] == ["check_video", "titles"]
