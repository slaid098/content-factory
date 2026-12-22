"""Fixture programmatic supplier: video and photo recipes fill the raw pool."""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import pytest
from PIL import Image

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.services.cubes import ItemStatePort
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.steps import build_supplier_cube_context, supplier_work_dir
from content_factory.services.steps.supplier_tick import run_supplier_tick
from content_factory.services.suppliers.registry import get_supplier

_FIXTURE = Path(__file__).parent / "fixtures" / "suppliers" / "programmatic"
_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=20, refill_at=2)


def _install_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose the bundled ffmpeg binary as ``ffmpeg`` on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg").symlink_to(imageio_ffmpeg.get_ffmpeg_exe())
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def _connection(tmp_path: Path) -> Any:
    return connect(tmp_path / DB_DIR / DB_FILENAME)


def test_fixture_programmatic_supplier_runs_video_and_photo_to_raw_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_ffmpeg(tmp_path, monkeypatch)
    shutil.copytree(_FIXTURE, tmp_path / "suppliers" / "programmatic")
    supplier = get_supplier(tmp_path, "programmatic")
    assert supplier.target == 4 and supplier.refill_at == 1
    assert [variant.id for variant in supplier.variants.values()] == ["video", "photo"]
    assert supplier.variants["video"].type.value == "video"
    assert supplier.variants["photo"].type.value == "photo"
    assert [step.cube for step in supplier.variants["video"].steps] == [
        "background",
        "procedural_video",
        "stash",
    ]
    assert [step.cube for step in supplier.variants["photo"].steps] == [
        "background",
        "stash",
    ]

    connection = _connection(tmp_path)
    try:
        enqueue_items(
            connection,
            "supplier/programmatic",
            list(supplier.variants.values()),
            [EnqueueItem(item_key="item-1", inputs={})],
            _NOW,
            selected_variants=["video", "photo"],
        )
        state = ItemStatePort()
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LOCAL,
            config=_CONFIG,
            scheduled=False,
            supplier="programmatic",
            now=_NOW,
            context_factory=lambda info: build_supplier_cube_context(tmp_path, info, state),
        )
        assert report.code() == "done"
        rows = queue.list_items(connection, "supplier/programmatic")
        assert len(rows) == 5
        assert {row.status for row in rows} == {queue.STATUS_DONE}
        raw_items = raw_pool_db.list_raw_items(connection)
        assert len(raw_items) == 2
        by_type = {item.content_type: item for item in raw_items}
        assert set(by_type) == {"video", "photo"}
        work_dir = supplier_work_dir(tmp_path, "programmatic")
        video_background = work_dir / "background" / "video.png"
        photo_background = work_dir / "background" / "photo.png"
        assert video_background.is_file() and photo_background.is_file()
        assert video_background.read_bytes() != photo_background.read_bytes()
        solid = ((20, 20), (20, 20), (20, 20))
        with Image.open(photo_background) as image:
            assert image.convert("RGB").getextrema() == solid
        with Image.open(video_background) as image:
            video_extrema = image.convert("RGB").getextrema()
        assert any(low != high for low, high in video_extrema)
        assert video_extrema != solid
        for content_type, item in by_type.items():
            assert item.supplier_id == "programmatic"
            assert item.variant_id == content_type
            assert item.path.startswith(f"raw/programmatic/{content_type}/")
            media = tmp_path / item.path
            assert media.is_file()
            if content_type == "photo":
                assert media.suffix == ".png"
                with Image.open(media) as image:
                    assert image.size == (180, 320)
                    assert image.convert("RGB").getextrema() == solid
            else:
                assert media.suffix == ".mp4"
                assert media.read_bytes()[4:8] == b"ftyp"
                reader = imageio_ffmpeg.read_frames(str(media))
                meta = next(reader)
                frames = list(reader)
                assert meta["source_size"] == (180, 320)
                assert frames
                frame = Image.frombytes("RGB", meta["source_size"], frames[-1])
                frame_extrema = frame.getextrema()
                assert any(low != high for low, high in frame_extrema)
                assert frame_extrema != solid
    finally:
        connection.close()
