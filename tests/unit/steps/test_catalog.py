"""Steps catalog: profile document errors, empty recipes and invalid ids."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import CubePassport, WorkType
from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
from content_factory.services.steps import catalog


class _Registry:
    """Minimal cube registry returning one local passport."""

    def __init__(self) -> None:
        self.passport = CubePassport(name="text", work_type=WorkType.LOCAL, description="Текст")

    def resolve(self, name: str) -> SimpleNamespace:
        return SimpleNamespace(passport=self.passport)


def test_read_profile_data_rejects_broken_documents(tmp_path: Path) -> None:
    profile = SimpleNamespace(dir=tmp_path)

    with pytest.raises(ProfileError, match="не удалось прочитать"):
        catalog.read_profile_data(profile)

    (tmp_path / "profile.yaml").write_bytes(b"\xff\xfe")
    with pytest.raises(ProfileError, match="не в UTF-8"):
        catalog.read_profile_data(profile)

    (tmp_path / "profile.yaml").write_text("a: [", encoding="utf-8")
    with pytest.raises(ProfileError, match="не удалось разобрать"):
        catalog.read_profile_data(profile)

    (tmp_path / "profile.yaml").write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ProfileError, match="должен быть словарём"):
        catalog.read_profile_data(profile)


def test_read_profile_data_returns_a_mapping(tmp_path: Path) -> None:
    (tmp_path / "profile.yaml").write_text("type: shorts\n", encoding="utf-8")

    assert catalog.read_profile_data(SimpleNamespace(dir=tmp_path)) == {"type": "shorts"}


def test_bindings_for_empty_variants_and_invalid_step_ids() -> None:
    assert catalog.bindings_for_variants(()) == ()

    variant = RecipeVariant(
        id="main",
        type=ContentType.VIDEO,
        steps=(RecipeStep(id="Bad Id", cube="text"),),
    )
    with pytest.raises(ProfileError, match="недопустимый id шага рецепта"):
        catalog.bindings_for_variants((variant,), cubes=_Registry())


def test_bindings_merge_shared_step_ids_across_variants() -> None:
    variants = (
        RecipeVariant(
            id="first",
            type=ContentType.VIDEO,
            steps=(RecipeStep(id="text", cube="text"),),
        ),
        RecipeVariant(
            id="second",
            type=ContentType.VIDEO,
            steps=(RecipeStep(id="text", cube="text"),),
        ),
    )

    bindings = catalog.bindings_for_variants(variants, cubes=_Registry())

    assert [binding.id for binding in bindings] == ["text"]
    assert len(bindings[0].entries) == 2
    assert catalog.find_binding(bindings, "text") is bindings[0]
    assert catalog.find_binding(bindings, "missing") is None
