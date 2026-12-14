"""Prefect flow: dry run and the single-run generator lock."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.unit.generator.helpers import make_profile, make_programmatic_profile

from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.db.stock import count_ready
from content_factory.exceptions.generator import GeneratorBusyError
from content_factory.flows.assembly_batch.flow import assembly_batch
from content_factory.flows.generate_batch.flow import generate_batch
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.services.generator import load_profile, postprocess, profile_slug
from content_factory.services.production import registry
from content_factory.services.stock import sync_stock
from content_factory.utils.run_id import profile_run_dir

_ENV_NAMES = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "VAST_API_TOKEN",
    "GENERATOR_MODEL",
    "GENERATOR_MAX_COST_PER_HOUR",
    "GENERATOR_VIDEOS_PER_SERVER",
    "GENERATOR_MAX_SERVERS",
    "GENERATOR_OUTPUT_DIR",
)


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the flow at an isolated data directory."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))


def test_flow_is_callable_and_named() -> None:
    assert callable(generate_batch)
    assert generate_batch.name == "generate_batch"


def test_dry_run_writes_report_without_network(tmp_path: Path) -> None:
    make_profile(tmp_path / "profiles")

    outcome = generate_batch.fn(profiles="dating/profile_2", count=2, dry_run=True)

    assert "status=dry_run" in outcome
    assert "generated=0" in outcome
    reports = list((tmp_path / "generated").rglob("run.json"))
    assert len(reports) == 1
    assert '"status": "dry_run"' in reports[0].read_text(encoding="utf-8")
    assert not list((tmp_path / "generated").rglob("rotation.json"))


def test_dry_run_keeps_all_split_videos_in_plan_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GENERATOR_VIDEOS_PER_SERVER", "7")
    monkeypatch.setenv("GENERATOR_MAX_SERVERS", "4")
    make_profile(tmp_path / "profiles")

    outcome = generate_batch.fn(profiles="dating/profile_2", count=14, dry_run=True)

    assert "status=dry_run" in outcome
    report_path = next((tmp_path / "generated").rglob("run.json"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [item["file"] for item in report["items"]] == [
        f"dating_profile_2_{report['run_id']}_{seq:03d}.mp4" for seq in range(1, 15)
    ]
    assert [item["status"] for item in report["items"]] == ["dry_run"] * 14


def test_second_run_is_rejected_while_lock_is_held(tmp_path: Path) -> None:
    lock = try_acquire(lock_path(tmp_path / "db", GENERATOR_LOCK))
    assert lock is not None
    try:
        with pytest.raises(GeneratorBusyError, match="уже запущен"):
            generate_batch.fn(profiles="dating/profile_2", dry_run=True)
    finally:
        lock.release()


class _FakeVideoProducer:
    """Write one silent source and journal it like the built-in producers."""

    supported_outputs = frozenset({ArtifactKind.VIDEO})

    def plan_layer(self, layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
        """Return the planned source of every item."""
        del layer
        return self._artifacts(context)

    def produce_layer(
        self,
        layer: Layer,
        inputs: tuple[Artifact, ...],
        context: PipelineContext,
    ) -> tuple[Artifact, ...]:
        """Write a fake source and journal it as downloaded."""
        del layer, inputs
        produced: list[Artifact] = []
        for artifact in self._artifacts(context):
            artifact.path.parent.mkdir(parents=True, exist_ok=True)
            artifact.path.write_bytes(b"source")
            profile = load_profile(artifact.profile, context.data_dir / PROFILES_DIR)
            if context.journal is not None:
                context.journal.downloaded(
                    context.run_id,
                    artifact.profile,
                    artifact.item,
                    str(artifact.path),
                    frames=119,
                    text_ready=PipelineBlock.TEXT not in profile.pipeline,
                )
            produced.append(replace(artifact, meta={**artifact.meta, "status": "downloaded"}))
        return tuple(produced)

    def _artifacts(self, context: PipelineContext) -> tuple[Artifact, ...]:
        profile = context.profiles[0]
        loaded = load_profile(profile.name, context.data_dir / PROFILES_DIR)
        slug = profile_slug(loaded)
        run_dir = profile_run_dir(
            context.settings.output_dir,
            loaded.language,
            slug,
            context.run_id,
        )
        return tuple(
            Artifact(
                item=f"{slug}_{context.run_id}_{seq:03d}.mp4",
                profile=loaded.name,
                kind=ArtifactKind.VIDEO,
                path=run_dir / "source" / f"{slug}_{context.run_id}_{seq:03d}.mp4",
                media_type="video/mp4",
                meta={"look_id": "c01", "seed": seq, "frames": 119, "status": "planned"},
            )
            for seq in range(1, context.count + 1)
        )


@pytest.mark.parametrize(
    ("method", "producer", "profile_id"),
    [
        ("generation", "vast", "dating/profile_2"),
        ("programmatic", "script", "script/shorts_ru"),
    ],
)
def test_no_text_pipeline_reaches_stock_after_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    producer: str,
    profile_id: str,
) -> None:
    root = tmp_path / "profiles"
    if method == "generation":
        make_profile(
            root,
            pipeline=["generation", "assembly"],
            production=[{"producer": "vast", "type": "video", "qa": ["mp4"]}],
        )
    else:
        make_programmatic_profile(root, name=profile_id, pipeline=["generation", "assembly"])
    (root / profile_id / "text_prompt.txt").unlink()
    fake = _FakeVideoProducer()
    registry.register(producer, lambda: fake)
    try:
        outcome = generate_batch.fn(profiles=profile_id, count=1)
    finally:
        registry.reset()

    assert re.search(r"status=done generated=1 failed=0", outcome)
    match = re.search(r"run=(\S+)", outcome)
    assert match is not None
    run_id = match.group(1)
    db_path = tmp_path / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        item = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    assert item.status == generator_runs.TEXT_READY

    audios: list[Path | None] = []

    def mix_music(source: Path, output: Path, audio: Path | None) -> None:
        del source
        audios.append(audio)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"final")

    def check(path: Path, expected: float, expect_audio: bool = False) -> SimpleNamespace:
        del expected, expect_audio
        return SimpleNamespace(duration=119 / 24, path=path)

    monkeypatch.setattr(postprocess.overlay, "mix_music", mix_music)
    monkeypatch.setattr(postprocess.qa, "check_video", check)

    assert assembly_batch.fn("generation", "vast,script,card", scheduled_tick=False) == "done:1"

    run_dir = profile_run_dir(
        tmp_path / "generated",
        "ru",
        profile_id.replace("/", "_"),
        run_id,
    )
    assert not (run_dir / "text" / f"{Path(item.file).stem}.json").exists()
    published = tmp_path / CONTENT_DIR / "dating" / "ru" / item.file
    assert published.is_file()
    sync_stock(tmp_path)
    connection = connect(db_path)
    try:
        assert count_ready(connection, db_path, profile_id, needs_title=False) == 1
        done = generator_runs.list_items(connection, run_id)[0]
    finally:
        connection.close()
    loaded = load_profile(profile_id, root)
    assert audios == [loaded.audio_tracks[0]]
    assert done.status == generator_runs.ITEM_DONE
    assert done.final_path == str(run_dir / "final" / item.file)
