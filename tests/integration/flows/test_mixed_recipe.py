"""Mixed recipes: one profile cannot combine two content types or methods."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.unit.generator.helpers import make_profile

from content_factory.exceptions.generator import ProfileError
from content_factory.flows.generate_batch.flow import generate_batch

_ENV_NAMES = (
    "OPENAI_API_KEY",
    "VAST_API_TOKEN",
    "GENERATOR_MODEL",
    "GENERATOR_OUTPUT_DIR",
)


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the flow at an isolated data directory."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))


@pytest.mark.parametrize(
    "production",
    [
        [
            {"producer": "vast", "type": "video", "qa": ["mp4"]},
            {"producer": "card", "type": "photo", "qa": ["image"]},
        ],
        [{"producer": "card", "type": "photo", "qa": ["image"]}],
        [{"producer": "script", "type": "video", "qa": ["mp4"]}],
    ],
)
def test_generate_batch_rejects_a_mixed_generation_recipe(
    tmp_path: Path,
    production: list[dict[str, Any]],
) -> None:
    make_profile(
        tmp_path / "profiles",
        pipeline=["generation", "assembly"],
        production=production,
    )

    with pytest.raises(ProfileError, match="неизвестный producer"):
        generate_batch.fn(profiles="dating/profile_2", count=1)


def test_generate_batch_rejects_a_vast_producer_in_a_programmatic_profile(
    tmp_path: Path,
) -> None:
    make_profile(
        tmp_path / "profiles",
        method="programmatic",
        pipeline=["generation", "assembly"],
        production=[{"producer": "vast", "type": "video", "qa": ["mp4"]}],
    )

    with pytest.raises(ProfileError, match="неизвестный producer 'vast'"):
        generate_batch.fn(profiles="dating/profile_2", count=1)
