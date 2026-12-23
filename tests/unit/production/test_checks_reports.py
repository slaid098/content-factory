"""Retained layer checks of the production capsule."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import QaError
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    CheckResult,
    Layer,
    PipelineContext,
)
from content_factory.services.generator.qa import check_image
from content_factory.services.production import checks as checks_module

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_RUN_ID = "20260101T000000Z"


def _settings(tmp_path: Path) -> GeneratorSettings:
    return GeneratorSettings(output_dir=tmp_path / "generated", safety_enabled=False)


def _context(tmp_path: Path, count: int = 1) -> PipelineContext:
    return PipelineContext(
        profiles=(SimpleNamespace(name="dating/profile_2"),),
        count=count,
        data_dir=tmp_path,
        settings=_settings(tmp_path),
        run_id=_RUN_ID,
        now=_NOW,
    )


def _layer(kind: ArtifactKind = ArtifactKind.VIDEO, producer: str = "producer") -> Layer:
    return Layer("layer", producer, (), kind)


def _artifact(
    tmp_path: Path,
    *,
    kind: ArtifactKind = ArtifactKind.VIDEO,
    status: str = "done",
    error: str | None = None,
    meta: dict[str, object] | None = None,
) -> Artifact:
    path = tmp_path / f"item.{kind.value}"
    payload = {"status": status, "error": error, **(meta or {})}
    return Artifact("item", "dating/profile_2", kind, path, None, payload)


def test_layer_checks_report_a_producer_failure(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path, status="failed", error="сервер не ответил")
    layer = Layer("vast", "vast", (), ArtifactKind.VIDEO, ("mp4", "clef"))
    context = _context(tmp_path)

    for check in (
        checks_module.ArtifactCheck(checks_module.mp4_reason),
        checks_module.ArtifactCheck(checks_module.source_reason),
    ):
        assert check.check(layer, artifact, context) == CheckResult(False, "сервер не ответил")


def test_image_check_reports_a_producer_failure(tmp_path: Path) -> None:
    artifact = _artifact(
        tmp_path,
        kind=ArtifactKind.PHOTO,
        status="failed",
        error="модель не ответила",
    )

    result = checks_module.ArtifactCheck(checks_module.image_reason).check(
        _layer(ArtifactKind.PHOTO), artifact, _context(tmp_path)
    )

    assert result == CheckResult(False, "модель не ответила")


def test_image_check_accepts_a_finished_photo(tmp_path: Path) -> None:
    path = tmp_path / "post.jpg"
    Image.new("RGB", (544, 960), "white").save(path, format="JPEG")
    artifact = Artifact(
        "post.jpg",
        "dating/profile_2",
        ArtifactKind.PHOTO,
        path,
        "image/jpeg",
        {"status": "done", "width": 544, "height": 960},
    )

    result = checks_module.ArtifactCheck(checks_module.image_reason).check(
        _layer(ArtifactKind.PHOTO), artifact, _context(tmp_path)
    )

    assert result == CheckResult(True)
    assert check_image(path, 544, 960) is None


def test_image_check_rejects_a_wrong_size_and_a_missing_size(tmp_path: Path) -> None:
    path = tmp_path / "post.jpg"
    Image.new("RGB", (10, 10), "white").save(path, format="JPEG")
    wrong = Artifact(
        "post.jpg",
        "dating/profile_2",
        ArtifactKind.PHOTO,
        path,
        "image/jpeg",
        {"status": "done", "width": 544, "height": 960},
    )
    missing = Artifact(
        "post.jpg",
        "dating/profile_2",
        ArtifactKind.PHOTO,
        path,
        "image/jpeg",
        {"status": "done"},
    )

    result = checks_module.ArtifactCheck(checks_module.image_reason).check(
        _layer(ArtifactKind.PHOTO), wrong, _context(tmp_path)
    )
    absent = checks_module.ArtifactCheck(checks_module.image_reason).check(
        _layer(ArtifactKind.PHOTO), missing, _context(tmp_path)
    )

    assert result.passed is False
    assert "размер" in str(result.reason)
    assert absent == CheckResult(False, "у фото post.jpg нет размера профиля")


def test_mp4_check_accepts_a_downloaded_source_and_requires_duration(tmp_path: Path) -> None:
    source = _artifact(tmp_path, status="downloaded")
    no_duration = _artifact(tmp_path, meta={"expected_seconds": 0})

    assert checks_module.mp4_reason(source) is None
    assert checks_module.mp4_reason(no_duration) == "у ролика item нет ожидаемой длительности"


def test_mp4_check_reports_a_qa_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(tmp_path, meta={"expected_seconds": 5.0})

    def _reject(*args: object, **kwargs: object) -> None:
        raise QaError("битый mp4")

    monkeypatch.setattr("content_factory.services.generator.check_video", _reject)

    assert checks_module.mp4_reason(artifact) == "битый mp4"
