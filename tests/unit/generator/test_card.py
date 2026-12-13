"""Card producer: the photo background source only."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from tests.unit.generator.helpers import make_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import GeneratorError, OverlayError
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.services.production.card import CardProducer

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_RUN_ID = "20260101T000000Z"
_SLUG = "dating_profile_2"


def _background(profile: Any) -> Image.Image:
    return Image.new("RGB", (profile.width, profile.height), profile.style.text_bg_color)


def _settings(tmp_path: Path) -> GeneratorSettings:
    return GeneratorSettings(output_dir=tmp_path / "generated", safety_enabled=False)


def _producer(background: Any = _background) -> CardProducer:
    return CardProducer(background=background)


def _photo_profile(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )


def _run_dir(tmp_path: Path) -> Path:
    return tmp_path / "generated" / "ru" / _SLUG / _RUN_ID


def _stock_dir(tmp_path: Path) -> Path:
    return tmp_path / "content" / "dating" / "ru"


def _post_name(seq: int) -> str:
    return f"{_SLUG}_{_RUN_ID}_{seq:03d}"


def _layer(*checks: str) -> Layer:
    return Layer("card", "card", (), ArtifactKind.PHOTO, checks or ("image",))


def _context(tmp_path: Path, count: int = 1) -> PipelineContext:
    return PipelineContext(
        profiles=(SimpleNamespace(name="dating/profile_2"),),
        count=count,
        data_dir=tmp_path,
        settings=_settings(tmp_path),
        run_id=_RUN_ID,
        now=_NOW,
    )


def _produce(
    tmp_path: Path,
    *,
    count: int = 1,
    producer: CardProducer | None = None,
    layer: Layer | None = None,
) -> tuple[Artifact, ...]:
    return (producer or _producer()).produce_layer(layer or _layer(), (), _context(tmp_path, count))


def test_card_produces_two_background_sources_without_text_or_stock(tmp_path: Path) -> None:
    _photo_profile(tmp_path)

    artifacts = _produce(tmp_path, count=2)

    assert [artifact.meta["status"] for artifact in artifacts] == ["downloaded", "downloaded"]
    for seq, artifact in zip((1, 2), artifacts, strict=True):
        name = f"{_post_name(seq)}.jpg"
        source = _run_dir(tmp_path) / "source" / name
        assert artifact.item == name
        assert artifact.profile == "dating/profile_2"
        assert artifact.kind is ArtifactKind.PHOTO
        assert artifact.path == source
        assert source.is_file()
        with Image.open(source) as image:
            assert image.format == "JPEG"
            assert image.size == (544, 960)
            assert image.getpixel((0, 0)) == pytest.approx((255, 241, 220), abs=3)
    assert not list((tmp_path / "generated").rglob("text/*.json"))
    assert not list((tmp_path / "generated").rglob("final/*"))
    assert not _stock_dir(tmp_path).exists()


def test_card_plans_two_photo_names_without_a_background_render(tmp_path: Path) -> None:
    _photo_profile(tmp_path)

    artifacts = _producer().plan_layer(_layer(), _context(tmp_path, 2))

    assert [artifact.item for artifact in artifacts] == [
        f"{_post_name(1)}.jpg",
        f"{_post_name(2)}.jpg",
    ]
    assert all(artifact.path.parent.name == "source" for artifact in artifacts)
    assert [artifact.meta["status"] for artifact in artifacts] == ["planned", "planned"]
    assert not list((tmp_path / "generated").rglob("source/*"))


@pytest.mark.parametrize("count", [0, -1])
def test_invalid_count_fails_before_the_background_render(tmp_path: Path, count: int) -> None:
    _photo_profile(tmp_path)
    renders: list[str] = []

    def background(profile: Any) -> Image.Image:
        renders.append("render")
        return Image.new("RGB", (profile.width, profile.height))

    with pytest.raises(GeneratorError, match="count"):
        _produce(tmp_path, count=count, producer=_producer(background))

    assert renders == []


def test_background_failure_marks_the_item_failed_without_stock(tmp_path: Path) -> None:
    _photo_profile(tmp_path)

    def background(profile: Any) -> Image.Image:
        del profile
        raise OverlayError("фон не нарисовался")

    artifacts = _produce(tmp_path, producer=_producer(background))

    assert artifacts[0].meta["status"] == "failed"
    assert "фон не нарисовался" in str(artifacts[0].meta["error"])
    assert not _stock_dir(tmp_path).exists()
    assert not (_run_dir(tmp_path) / "source" / f"{_post_name(1)}.jpg").exists()


def test_profile_without_a_background_is_downloaded_without_a_source(tmp_path: Path) -> None:
    _photo_profile(tmp_path)

    def background(profile: Any) -> None:
        del profile
        return None

    artifacts = _produce(tmp_path, producer=_producer(background))

    assert artifacts[0].meta["status"] == "downloaded"
    assert artifacts[0].meta["bytes"] == 0
    assert not (_run_dir(tmp_path) / "source" / f"{_post_name(1)}.jpg").exists()
    assert not _stock_dir(tmp_path).exists()


def test_card_reuses_an_existing_source_without_rendering_again(tmp_path: Path) -> None:
    _photo_profile(tmp_path)
    calls: list[Any] = []

    def background(profile: Any) -> Image.Image:
        calls.append(profile)
        return _background(profile)

    first = _produce(tmp_path, producer=_producer(background))
    second = _produce(tmp_path, producer=_producer(background))

    assert [item.meta["status"] for item in first + second] == ["downloaded", "downloaded"]
    assert len(calls) == 1


def test_background_of_another_size_marks_the_item_failed(tmp_path: Path) -> None:
    _photo_profile(tmp_path)

    def background(profile: Any) -> Image.Image:
        del profile
        return Image.new("RGB", (10, 10), "white")

    artifacts = _produce(tmp_path, producer=_producer(background))

    assert artifacts[0].meta["status"] == "failed"
    assert "не совпадает" in str(artifacts[0].meta["error"])
    assert not _stock_dir(tmp_path).exists()
