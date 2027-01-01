"""Consumer claim cube: one raw item per profile and variant."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.services.cubes.raw_pool import ClaimCube

_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


class _FakePort:
    """State port bound to a DB connection for direct cube tests."""

    def __init__(self, connection: Any) -> None:
        """Remember the connection and timestamp of the test pass."""
        self.connection = connection
        self.now = _NOW
        self.checkpoints: list[tuple[str, dict[str, Any]]] = []

    def checkpoint(
        self,
        item_key: str,
        state: dict[str, Any],
        **_: Any,
    ) -> bool:
        """Record one saved state without touching production rows."""
        self.checkpoints.append((item_key, dict(state)))
        return True


def _connection(tmp_path: Path) -> Any:
    return connect(tmp_path / "data" / "db" / "db.sqlite3")


def _raw(tmp_path: Path, raw_id: str = "raw-1") -> str:
    """Insert one raw file under ``data/raw`` and return its stored path."""
    relative = f"raw/{raw_id}.mp4"
    target = tmp_path / "data" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"raw-video")
    return relative


def _context(
    tmp_path: Path, *, variant_id: str = "main", owner: str = "dating/profile_1"
) -> CubeContext:
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    return CubeContext(
        data_dir=tmp_path / "data",
        work_dir=work_dir,
        variant_id=variant_id,
        owner_id=owner,
        content_type="video",
    )


def _claim(
    cube: ClaimCube,
    context: CubeContext,
    port: _FakePort,
    key: str,
    state: dict[str, Any] | None = None,
) -> Any:
    bound = context.model_copy(update={"state": port})
    item = CubeItem(key=key, state=state or {})
    return cube.run([item], {"supplier": "sup-1"}, context=bound).outcomes[0]


def test_claim_empty_pool_returns_retry(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        outcome = _claim(ClaimCube(), _context(tmp_path), _FakePort(connection), "item-1")

        assert outcome.status.value == "retry"
        assert outcome.reason == "no raw items for supplier sup-1"
    finally:
        connection.close()


def test_claim_reuses_raw_across_profiles_and_variants(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        relative = _raw(tmp_path)
        raw_pool_db.insert_raw_item(
            connection,
            raw_id="raw-1",
            supplier_id="sup-1",
            variant_id="supplier-variant",
            content_type="video",
            path=relative,
            now=_NOW,
        )
        connection.commit()
        cube = ClaimCube()
        port = _FakePort(connection)

        first = _claim(cube, _context(tmp_path), port, "item-1")
        assert first.status.value == "ok"
        assert first.outputs["raw_id"] == "raw-1"
        assert first.outputs["supplier_id"] == "sup-1"
        assert first.outputs["variant_id"] == "supplier-variant"
        assert first.outputs["type"] == "video"
        assert Path(first.outputs["media"]).is_file()
        assert first.outputs["claim_index"] == 1
        assert raw_pool_db.count_claims(connection, "raw-1") == 1
        assert port.checkpoints == [
            (
                "item-1",
                {
                    "claim": {
                        "raw_id": "raw-1",
                        "supplier_id": "sup-1",
                        "claim_index": 1,
                    }
                },
            )
        ]

        same_variant = _claim(cube, _context(tmp_path), port, "item-2")
        assert same_variant.status.value == "retry"
        assert same_variant.reason
        assert raw_pool_db.count_claims(connection, "raw-1") == 1

        other_variant = _claim(cube, _context(tmp_path, variant_id="second"), port, "item-1")
        assert other_variant.status.value == "ok"
        assert other_variant.outputs["claim_index"] == 2

        other_profile = _claim(
            cube,
            _context(tmp_path, owner="dating/profile_2"),
            port,
            "item-1",
        )
        assert other_profile.status.value == "ok"
        assert other_profile.outputs["claim_index"] == 3

        restored = _claim(cube, _context(tmp_path), port, "item-1", port.checkpoints[0][1])
        assert restored.status.value == "ok"
        assert restored.outputs["raw_id"] == "raw-1"
        assert restored.outputs["claim_index"] == 1
    finally:
        connection.close()


@pytest.mark.parametrize(
    "config",
    [{}, {"supplier": "bad/id"}, {"supplier": "sup-1", "unknown": 1}],
)
def test_claim_rejects_invalid_config(tmp_path: Path, config: dict[str, Any]) -> None:
    connection = _connection(tmp_path)
    try:
        context = _context(tmp_path).model_copy(update={"state": _FakePort(connection)})
        with pytest.raises(CubePermanentError):
            ClaimCube().run([CubeItem(key="item-1")], config, context=context)
    finally:
        connection.close()
