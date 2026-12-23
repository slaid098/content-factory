"""Retained layer checks and run report of the production capsule."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import GeneratorError, QaError
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    CheckResult,
    ItemFailure,
    Layer,
    LayerOutcome,
    PipelineContext,
    PipelineResult,
)
from content_factory.schemas.generator.run import RunStatus
from content_factory.services.generator.qa import check_image
from content_factory.services.production import checks as checks_module
from content_factory.services.production import reports as reports_module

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


def _result(*outcomes: LayerOutcome) -> PipelineResult:
    artifacts = tuple(artifact for outcome in outcomes for artifact in outcome.artifacts)
    failures = tuple(failure for outcome in outcomes for failure in outcome.failures)
    return PipelineResult(layers=outcomes, artifacts=artifacts, failures=failures)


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


def test_reports_keep_the_old_run_json_fields(tmp_path: Path) -> None:
    artifact = _artifact(
        tmp_path,
        meta={
            "look_id": "c01",
            "seed": 7,
            "frames": 119,
            "duration": 4.96,
            "expected_seconds": 4.96,
            "expect_audio": True,
            "server": {"contract_id": "42"},
        },
    )
    artifact.path.write_bytes(b"video")
    layer = Layer("layer", "vast", (), ArtifactKind.VIDEO, ("mp4", "clef"))
    result = _result(
        LayerOutcome(layer="layer", artifacts=(artifact,), failures=(), produced=(artifact,))
    )

    report = reports_module.build_report(
        SimpleNamespace(name="dating/profile_2"),
        (layer,),
        _context(tmp_path),
        result,
    )

    assert report.run_id == _RUN_ID
    assert report.status is RunStatus.DONE
    assert report.production[0].producer == "vast"
    assert report.production[0].type.value == "video"
    assert report.production[0].qa == ["mp4", "clef"]
    assert report.server is not None
    assert report.server.contract_id == "42"
    assert report.items[0].look_id == "c01"
    assert report.items[0].seed == 7
    assert report.items[0].frames == 119
    assert report.items[0].duration == pytest.approx(4.96)
    assert report.totals.generated == 1
    assert report.totals.bytes == 5
    assert json.loads(report.model_dump_json())["status"] == "done"


def test_reports_keep_the_rented_server_when_every_item_failed(tmp_path: Path) -> None:
    artifact = _artifact(
        tmp_path,
        status="failed",
        error="сервер умер",
        meta={"server": {"contract_id": "42", "ip": "127.0.0.1"}},
    )
    failure = ItemFailure(artifact.item, artifact.profile, "layer", "сервер умер")
    layer = Layer("layer", "vast", (), ArtifactKind.VIDEO, ("mp4", "clef"))
    result = _result(
        LayerOutcome(
            layer="layer",
            artifacts=(),
            failures=(failure,),
            produced=(artifact,),
        )
    )

    report = reports_module.build_report(
        SimpleNamespace(name="dating/profile_2"),
        (layer,),
        _context(tmp_path),
        result,
    )

    assert report.status is RunStatus.FAILED
    assert report.server is not None
    assert report.server.contract_id == "42"
    assert report.totals.generated == 0
    assert report.totals.failed == 1


@pytest.mark.parametrize("producer", ["script", "card"])
def test_local_source_is_reported_downloaded_not_done(tmp_path: Path, producer: str) -> None:
    kind = ArtifactKind.PHOTO if producer == "card" else ArtifactKind.VIDEO
    artifact = _artifact(tmp_path, kind=kind, status="downloaded")
    artifact.path.write_bytes(b"source")
    layer = Layer("layer", producer, (), kind)
    result = _result(
        LayerOutcome(layer="layer", artifacts=(artifact,), failures=(), produced=(artifact,))
    )

    report = reports_module.build_report(
        SimpleNamespace(name="dating/profile_2"),
        (layer,),
        _context(tmp_path),
        result,
    )

    assert report.status is RunStatus.DONE
    assert report.items[0].status is RunStatus.DOWNLOADED
    assert report.totals.generated == 1
    assert report.totals.bytes == 6


def test_reports_mark_retry_and_dry_run_items(tmp_path: Path) -> None:
    retry = _artifact(tmp_path, meta={"status": "retry", "error": "сеть"})
    pending = _artifact(tmp_path, meta={"status": "qc_pending"})
    layer = Layer("layer", "vast", (), ArtifactKind.VIDEO, ())
    context = _context(tmp_path)
    result = _result(
        LayerOutcome(
            layer="layer",
            artifacts=(),
            failures=(),
            produced=(retry, pending),
        )
    )

    real = reports_module.build_report(
        SimpleNamespace(name="dating/profile_2"), (layer,), context, result
    )
    dry = reports_module.build_report(
        SimpleNamespace(name="dating/profile_2"),
        (layer,),
        PipelineContext(
            profiles=context.profiles,
            count=context.count,
            data_dir=context.data_dir,
            settings=context.settings,
            run_id=context.run_id,
            now=context.now,
            dry_run=True,
        ),
        result,
    )

    assert [item.status for item in real.items] == [RunStatus.RETRY, RunStatus.RETRY]
    assert real.items[0].error == "сеть"
    assert real.items[1].error is None
    assert real.totals.generated == 1
    assert dry.status is RunStatus.DRY_RUN
    assert [item.status for item in dry.items] == [RunStatus.DRY_RUN, RunStatus.DRY_RUN]
    assert dry.totals.generated == 0


def test_report_rejects_an_unknown_layer(tmp_path: Path) -> None:
    layer = Layer("known", "vast", (), ArtifactKind.VIDEO, ())
    result = _result(
        LayerOutcome(
            layer="unknown",
            artifacts=(),
            failures=(),
            produced=(),
        )
    )

    with pytest.raises(GeneratorError, match="неизвестный слой"):
        reports_module.build_report(
            SimpleNamespace(name="dating/profile_2"),
            (layer,),
            _context(tmp_path),
            result,
        )
