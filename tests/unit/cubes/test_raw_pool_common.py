"""Shared claim-cube helpers: ids, state port connection and pool paths."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeContext
from content_factory.services.cubes._raw_pool_common import (
    _connection_and_now,
    _parse_id,
    _parse_type,
    _pool_path,
    _validate_variant_id,
)


def _context(tmp_path: Path, **kwargs: object) -> CubeContext:
    data = tmp_path / "data"
    work = tmp_path / "work"
    data.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    return CubeContext(data_dir=data, work_dir=work, **kwargs)


def test_parse_helpers_validate_ids_and_types() -> None:
    assert _parse_id("feed-1", "поставщик") == "feed-1"
    assert _parse_type("photo", "тип") == "photo"

    with pytest.raises(CubePermanentError, match="безопасным id"):
        _parse_id("../feed", "поставщик")
    with pytest.raises(CubePermanentError, match="video или photo"):
        _parse_type("audio", "тип")


def test_connection_and_now_reads_legacy_state_attributes(tmp_path: Path) -> None:
    moment = datetime(2026, 1, 2, tzinfo=UTC)
    context = _context(
        tmp_path,
        state=SimpleNamespace(_connection="db", _now=moment),
    )

    connection, now = _connection_and_now(context)

    assert connection == "db"
    assert now is moment


def test_connection_and_now_defaults_the_timestamp(tmp_path: Path) -> None:
    context = _context(tmp_path, state=SimpleNamespace(connection="db"))

    connection, now = _connection_and_now(context)

    assert connection == "db"
    assert isinstance(now, datetime)
    assert now.tzinfo is not None

    with pytest.raises(CubePermanentError, match="durable state"):
        _connection_and_now(_context(tmp_path))


def test_validate_variant_id_requires_a_safe_value(tmp_path: Path) -> None:
    assert _validate_variant_id(_context(tmp_path, variant_id="main-1")) == "main-1"

    with pytest.raises(CubePermanentError, match="variant_id"):
        _validate_variant_id(_context(tmp_path, variant_id="../main"))


def test_pool_path_keeps_paths_inside_data_dir(tmp_path: Path) -> None:
    context = _context(tmp_path)

    target = _pool_path(context, "raw/clip.mp4")

    assert target == (context.data_dir / "raw" / "clip.mp4").resolve()

    with pytest.raises(CubePermanentError, match="вне data_dir"):
        _pool_path(context, "../outside.mp4")
