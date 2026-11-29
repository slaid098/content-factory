"""Procedural backgrounds: deterministic, distinct and validated."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from content_factory.exceptions.generator import GeneratorError, ProfileError
from content_factory.services.generator.background import (
    background_style,
    render_background,
    validate_background,
)

_SIZE = (96, 160)


def _look(style: str = "night_glass", **values: object) -> SimpleNamespace:
    return SimpleNamespace(id=style, values={"style": style, **values})


def test_background_is_deterministic_for_the_same_seed() -> None:
    look = _look("velvet")

    first = render_background(_SIZE, look, 42)
    second = render_background(_SIZE, look, 42)

    assert first.tobytes() == second.tobytes()


def test_background_styles_differ() -> None:
    images = [
        render_background(_SIZE, _look(style), 7).tobytes()
        for style in ("night_glass", "velvet", "graphite")
    ]

    assert len(set(images)) == 3


def test_style_falls_back_to_the_look_id() -> None:
    look = SimpleNamespace(id="graphite", values={})

    assert background_style(look) == "graphite"
    validate_background(look)


def test_unknown_style_is_rejected() -> None:
    with pytest.raises(ProfileError, match="style"):
        validate_background(_look("paper"))


def test_bad_colour_is_rejected() -> None:
    with pytest.raises(ProfileError, match="top"):
        validate_background(_look("velvet", top="red"))


def test_bad_size_is_rejected() -> None:
    with pytest.raises(GeneratorError, match="размер"):
        render_background((1, 160), _look(), 1)
