"""Profile view helpers: raw YAML fallbacks, recipe QA, flow and facts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import PASS_SCORE
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.services.profiles import views


def _write_profile(tmp_path: Path, payload: str) -> SimpleNamespace:
    (tmp_path / "profile.yaml").write_text(payload, encoding="utf-8")
    return SimpleNamespace(dir=tmp_path)


def test_profile_steps_prefers_recipe_ids_of_uniqueization(tmp_path: Path) -> None:
    profile = _write_profile(
        tmp_path,
        """
recipe:
  variants:
    main:
      steps:
        - id: uniq
          cube: uniq
        - id: uniq_qc
          cube: uniq_qc
""",
    )
    profile.method = ProductionMethod.UNIQUEIZATION
    profile.pipeline = (PipelineBlock.GENERATION,)

    assert views.profile_steps(profile) == ("uniq", "uniq_qc", "generation")


def test_profile_steps_keeps_explicit_generation_and_falls_back(tmp_path: Path) -> None:
    profile = _write_profile(
        tmp_path,
        """
recipe:
  variants:
    main:
      steps:
        - id: generation
          cube: vast
        - id: uniq
          cube: uniq
""",
    )
    profile.method = ProductionMethod.UNIQUEIZATION
    profile.pipeline = (PipelineBlock.GENERATION,)

    assert views.profile_steps(profile) == ("generation", "uniq")

    (tmp_path / "profile.yaml").write_bytes(b"\xff\xfe")
    assert views.profile_steps(profile) == ("generation",)


def test_profile_steps_adds_the_virtual_generation_goal() -> None:
    profile = SimpleNamespace(
        method=ProductionMethod.PROGRAMMATIC,
        pipeline=(PipelineBlock.TEXT,),
        dir=Path("/missing"),
    )

    assert views.profile_steps(profile) == ("text", "generation")


def test_raw_profile_data_returns_empty_for_broken_documents(tmp_path: Path) -> None:
    profile = SimpleNamespace(dir=tmp_path)
    assert views._raw_profile_data(profile) == {}

    (tmp_path / "profile.yaml").write_bytes(b"\xff\xfe")
    assert views._raw_profile_data(profile) == {}

    (tmp_path / "profile.yaml").write_text("- a\n", encoding="utf-8")
    assert views._raw_profile_data(profile) == {}

    (tmp_path / "profile.yaml").write_text("type: shorts\n", encoding="utf-8")
    assert views._raw_profile_data(profile) == {"type": "shorts"}


def test_recipe_steps_and_checks_skip_broken_shapes() -> None:
    broken = {
        "recipe": {
            "variants": {
                "plain": "not a mapping",
                "nosteps": {"steps": "not a list"},
                "main": {
                    "steps": [
                        "not a mapping",
                        {"cube": "clef", "config": {"kind": "video"}},
                        {"cube": "check", "config": {"kind": "video"}},
                        {"cube": "check", "config": {"kind": "image"}},
                        {"cube": "check", "config": {}},
                        {"cube": "other", "config": {}},
                    ]
                },
            }
        }
    }

    assert views._recipe_steps(broken) == (
        {"cube": "clef", "config": {"kind": "video"}},
        {"cube": "check", "config": {"kind": "video"}},
        {"cube": "check", "config": {"kind": "image"}},
        {"cube": "check", "config": {}},
        {"cube": "other", "config": {}},
    )
    assert views._raw_recipe_checks(broken) == ("clef", "mp4", "image")

    assert views._recipe_steps({}) == ()
    assert views._recipe_steps({"recipe": []}) == ()
    assert views._raw_recipe_checks({}) == ()
    assert views._raw_recipe_checks({"recipe": []}) == ()


def test_raw_jade_sanitizes_pass_score_and_floors() -> None:
    assert views._raw_jade({}) is None
    assert views._raw_jade({"jade": "x"}) is None

    broken = views._raw_jade({"jade": {"pass_score": True, "floors": ["hook"]}})
    assert broken.pass_score == PASS_SCORE
    assert broken.floors == {}

    valid = views._raw_jade({"jade": {"pass_score": 55, "floors": {"hook": 6}}})
    assert valid.pass_score == 55
    assert valid.floors == {"hook": 6}


def test_stored_declared_checks_returns_empty_on_database_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = SimpleNamespace(
        dir=tmp_path / "profiles" / "dating" / "profile_1",
        canonical_id="profile_1",
    )

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("no database")

    monkeypatch.setattr(views, "load_profile_checks", _fail)

    assert views._stored_declared_checks(profile) == ()


def test_layer_contract_resolves_or_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        views.production.qa,
        "resolve",
        lambda name: SimpleNamespace(stage="video"),
    )
    monkeypatch.setattr(
        views.production.metadata,
        "check_contract",
        lambda canonical, **_kwargs: SimpleNamespace(id=canonical, name="Contract"),
    )
    assert views._layer_contract("mp4", None) == ("check_video", "Contract", "video")

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise ProfileError("unknown check")

    monkeypatch.setattr(views.production.qa, "resolve", _fail)
    assert views._layer_contract("mp4", None) is None


def test_jade_threshold_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args: object, **_kwargs: object) -> object:
        raise ProfileError("broken jade")

    monkeypatch.setattr(views.production.metadata, "check_contract", _fail)
    assert views._jade_threshold(None) == PASS_SCORE

    monkeypatch.setattr(
        views.production.metadata,
        "check_contract",
        lambda *_args, **_kwargs: SimpleNamespace(pass_score=None),
    )
    assert views._jade_threshold(None) == PASS_SCORE

    monkeypatch.setattr(
        views.production.metadata,
        "check_contract",
        lambda *_args, **_kwargs: SimpleNamespace(pass_score=88),
    )
    assert views._jade_threshold(None) == 88


def test_short_contract_names_are_compact() -> None:
    assert views._short_contract_name("clef", "Clef frame check") == "Clef"
    assert views._short_contract_name("jade", "Jade rubric") == "Jade"
    assert views._short_contract_name("other", "Contract") == "Contract"


def test_source_check_labels_merge_recipe_and_declared_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        views,
        "_layer_contract",
        lambda name, _jade: {
            "video": ("check_video", "check_video", views.production.qa.QA_SOURCE),
            "text": ("jade", "Jade", views.production.qa.QA_FINAL),
            "missing": None,
        }[name],
    )
    monkeypatch.setattr(
        views.production.metadata,
        "check_block_for_stage",
        lambda stage: PipelineBlock.GENERATION if stage == "generation" else PipelineBlock.TEXT,
    )
    context = views._CheckContext(
        layer_qa=("video", "text", "missing"),
        checks=(
            views._DeclaredCheck("a", "same", "clef", "generation"),
            views._DeclaredCheck("b", "same", "clef", "generation"),
            views._DeclaredCheck("c", "", "clef", "text"),
        ),
        jade=None,
    )

    assert views._source_check_labels(context) == ["check_video", "same"]


def test_has_photo_check_and_flow_for_video_and_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(views, "_layer_contract", lambda _name, _jade: None)
    context = views._CheckContext(layer_qa=(), checks=(), jade=None)
    posts = SimpleNamespace(
        pipeline=(PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
        profile_type=ProfileType.POSTS,
        delivery=SimpleNamespace(title=SimpleNamespace(mode=TitleMode.NONE)),
    )
    assert views._has_photo_check(context) is False
    assert views._flow(posts, context) == ("Карточка", "Сборка поста")

    monkeypatch.setattr(
        views,
        "_layer_contract",
        lambda name, _jade: ("check_image", "check_image", "image") if name == "image" else None,
    )
    photo_context = views._CheckContext(layer_qa=("image",), checks=(), jade=None)
    assert views._has_photo_check(photo_context) is True
    assert views._flow(posts, photo_context) == ("Карточка", "QA изображения", "Сборка поста")

    video = SimpleNamespace(
        pipeline=(PipelineBlock.GENERATION, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY),
        profile_type=ProfileType.SHORTS,
        delivery=SimpleNamespace(title=SimpleNamespace(mode=TitleMode.GENERATED)),
    )
    assert views._flow(video, context) == (
        "Генерация",
        "Текст",
        "QA текста (Jade)",
        "Сборка",
        "Названия",
    )


def test_method_fact_names_the_recipe_engine() -> None:
    assert (
        views._method_fact(SimpleNamespace(method=ProductionMethod.GENERATION), {}) == "Генерация"
    )
    assert (
        views._method_fact(
            SimpleNamespace(method=ProductionMethod.PROGRAMMATIC, profile_type=ProfileType.POSTS),
            {},
        )
        == "Программная · card/photo"
    )
    script = {"recipe": {"variants": {"main": {"steps": [{"cube": "procedural_video"}]}}}}
    assert (
        views._method_fact(
            SimpleNamespace(
                method=ProductionMethod.PROGRAMMATIC,
                profile_type=ProfileType.SHORTS,
            ),
            script,
        )
        == "Программная · script"
    )
    assert (
        views._method_fact(
            SimpleNamespace(
                method=ProductionMethod.PROGRAMMATIC,
                profile_type=ProfileType.SHORTS,
            ),
            {},
        )
        == "Программная"
    )
