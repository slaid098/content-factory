"""Asset provenance: chain, payload, reading, publication and retention."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import make_programmatic_profile

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.schemas.cubes.contract import CubeContext, CubeItem, CubeOutcomeStatus
from content_factory.services.cubes import PublishCube
from content_factory.services.provenance import (
    PROVENANCE_RETENTION_DAYS,
    get_provenance,
    purge_provenance,
    record_provenance,
)

_NOW = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Any]:
    """Open a migrated empty operational database."""
    database = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        yield database
    finally:
        database.close()


def _seed_generation(database: Any, raw_id: str = "raw-1", key: str = "gen-1") -> None:
    """Insert one raw item, one planned video and its rented server."""
    database.execute(
        """
        INSERT INTO raw_items
            (raw_id, supplier_id, variant_id, content_type, path, meta, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            raw_id,
            "h3_video",
            "attractive",
            "video",
            f"raw/h3_video/attractive/{raw_id}.mp4",
            json.dumps({"prompt": "девушка на закате", "model": "h3", "graph": "g1"}),
            _NOW.isoformat(),
        ),
    )
    database.execute(
        """
        INSERT INTO gen_servers (id, gpu, status, rented_at, price_per_hour, ip)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("srv-1", "RTX 5090", "killed", (_NOW - timedelta(hours=2)).isoformat(), 1.0, "10.0.0.1"),
    )
    database.execute(
        """
        INSERT INTO gen_videos
            (key, order_id, supplier_id, variant_id, prompt_key, seed, length_frames,
             status, attempts, server_id, raw_id, created_at, submitted_at,
             generation_started_at, generation_finished_at, downloaded_at, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            "order-1",
            "h3_video",
            "attractive",
            "attractive",
            424242,
            120,
            "checked_ok",
            1,
            "srv-1",
            raw_id,
            (_NOW - timedelta(hours=2)).isoformat(),
            (_NOW - timedelta(minutes=90)).isoformat(),
            (_NOW - timedelta(minutes=80)).isoformat(),
            (_NOW - timedelta(minutes=70)).isoformat(),
            (_NOW - timedelta(minutes=60)).isoformat(),
            (_NOW - timedelta(minutes=50)).isoformat(),
        ),
    )


def test_record_stores_the_full_chain_and_extension_payload(connection: Any) -> None:
    _seed_generation(connection)

    record = record_provenance(
        connection,
        asset_id="asset-1",
        raw_id="raw-1",
        payload={
            "text": "надпись на ролике",
            "profile_id": "dating/profile_1",
            "profile_type": "shorts",
            "method": "generation",
            "extra": {"style": "soft", "music": "loop_1"},
        },
        now=_NOW,
    )

    assert record.asset_id == "asset-1"
    assert record.raw_id == "raw-1"
    assert record.generation_key == "gen-1"
    assert record.supplier_id == "h3_video"
    assert record.variant_id == "attractive"
    assert record.created_at == _NOW.isoformat()
    assert record.payload["prompt"] == "девушка на закате"
    assert record.payload["seed"] == 424242
    assert record.payload["length_frames"] == 120
    assert record.payload["model"] == "h3"
    assert record.payload["graph"] == "g1"
    assert record.payload["gpu"] == "RTX 5090"
    assert record.payload["server_id"] == "srv-1"
    assert record.payload["generation_started_at"].startswith("2026-08-01T10:40")
    assert record.payload["generation_finished_at"].startswith("2026-08-01T10:50")
    assert record.payload["profile_id"] == "dating/profile_1"
    assert record.payload["profile_type"] == "shorts"
    assert record.payload["method"] == "generation"
    assert record.payload["text"] == "надпись на ролике"
    assert record.payload["extra"] == {"style": "soft", "music": "loop_1"}


def test_record_is_idempotent_and_keeps_the_first_created_at(connection: Any) -> None:
    later = _NOW + timedelta(days=2)
    first = record_provenance(
        connection,
        asset_id="asset-1",
        raw_id="raw-1",
        payload={"text": "старый"},
        now=_NOW,
    )
    second = record_provenance(
        connection,
        asset_id="asset-1",
        raw_id="raw-1",
        payload={"text": "новый"},
        now=later,
    )

    assert second.created_at == first.created_at
    assert second.payload["text"] == "новый"
    assert get_provenance(connection, "asset-1") == second
    rows = connection.execute(
        "SELECT COUNT(*) FROM asset_provenance WHERE asset_id = ?", ("asset-1",)
    ).fetchone()
    assert rows is not None and rows[0] == 1


def test_get_provenance_returns_none_for_an_unknown_asset(connection: Any) -> None:
    assert get_provenance(connection, "missing") is None


def test_purge_removes_only_rows_older_than_180_days(connection: Any) -> None:
    old = _NOW - timedelta(days=PROVENANCE_RETENTION_DAYS + 1)
    fresh = _NOW - timedelta(days=PROVENANCE_RETENTION_DAYS - 1)
    record_provenance(connection, asset_id="old", payload={"text": "old"}, now=old)
    record_provenance(connection, asset_id="fresh", payload={"text": "fresh"}, now=fresh)

    removed = purge_provenance(connection, now=_NOW)

    assert removed == 1
    assert get_provenance(connection, "old") is None
    assert get_provenance(connection, "fresh") is not None


def test_purge_rejects_a_non_positive_retention(connection: Any) -> None:
    with pytest.raises(ValueError, match="больше нуля"):
        purge_provenance(connection, now=_NOW, days=0)


def _context(tmp_path: Path) -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir()
    data.mkdir()
    return CubeContext(data_dir=data, work_dir=work)


def _media_pair(context: CubeContext) -> tuple[Path, Path]:
    media = context.work_dir / "clip.mp4"
    media.write_bytes(b"video bytes")
    sidecar = media.with_suffix(".json")
    sidecar.write_text(
        json.dumps(
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
                "meta": {"prompt": "закат", "judge": {"score": 91}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return media, sidecar


def test_publish_writes_provenance_without_an_extra_json_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    make_programmatic_profile(context.data_dir, "dating", "profile_1")
    database = connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        _seed_generation(database)
        database.commit()
    finally:
        database.close()
    media, sidecar = _media_pair(context)
    item = CubeItem(
        key="item-1",
        inputs={"media": media, "sidecar": sidecar},
        state={"claim": {"raw_id": "raw-1", "supplier_id": "h3_video", "claim_index": 1}},
    )
    config = {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = PublishCube().run([item], config, context=context).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK
    stock_dir = context.data_dir / "content" / "dating" / "ru"
    assert sorted(path.name for path in stock_dir.iterdir()) == ["clip.json", "clip.mp4"]
    with closing(sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)) as database:
        database.row_factory = sqlite3.Row
        row = database.execute(
            "SELECT p.* FROM asset_provenance p JOIN stock_items s "
            "ON s.asset_id = p.asset_id WHERE s.path = ?",
            ("content/dating/ru/clip.mp4",),
        ).fetchone()
    assert row is not None
    payload = json.loads(row["payload"])
    assert row["asset_id"]
    assert row["raw_id"] == "raw-1"
    assert row["generation_key"] == "gen-1"
    assert row["supplier_id"] == "h3_video"
    assert row["variant_id"] == "attractive"
    assert payload["prompt"] == "закат"
    assert payload["seed"] == 424242
    assert payload["length_frames"] == 120
    assert payload["model"] == "h3"
    assert payload["graph"] == "g1"
    assert payload["gpu"] == "RTX 5090"
    assert payload["server_id"] == "srv-1"
    assert payload["generation_started_at"].startswith("2026-08-01T10:40")
    assert payload["generation_finished_at"].startswith("2026-08-01T10:50")
    assert payload["profile_id"] == "dating/profile_1"
    assert payload["profile_type"] == "shorts"
    assert payload["method"] == "programmatic"
    assert payload["title"] == "Красивый вечерний закат над морем"
