"""Generation order planning: round-robin variants, random keys, seeds, validation."""

from __future__ import annotations

import hashlib
import re
import shutil
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.services.generation import order as order_service
from content_factory.services.generation import store
from content_factory.services.generation.supplier_data import load_supplier_data

_ROOT = Path(__file__).parents[3]
_FIXTURE = _ROOT / "tests/integration/flows/fixtures/h3_video"
_SUPPLIER = "h3_video"
_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_KEY_RE = re.compile(r"[0-9a-f]{12}")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Copy the h3_video supplier fixture into a temporary data directory."""
    shutil.copytree(_FIXTURE / "suppliers" / _SUPPLIER, tmp_path / "suppliers" / _SUPPLIER)
    return tmp_path


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    """Open the migrated operational database of one test."""
    opened = connect(tmp_path / "db" / "db.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def _variants(data_dir: Path):
    """Return the fixture variants in declaration order."""
    return load_supplier_data(data_dir, _SUPPLIER).variants


def _plan(
    connection: Connection,
    data_dir: Path,
    *,
    count: int,
    source: str = store.SOURCE_MANUAL,
):
    """Plan one order against the temporary supplier."""
    return order_service.plan_order(
        connection,
        data_dir=data_dir,
        supplier_id=_SUPPLIER,
        count=count,
        source=source,
        now=_NOW,
    )


def _count_rows(connection: Connection, table: str) -> int:
    """Return the number of rows of one table."""
    row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def _supplier_yaml(data_dir: Path) -> Path:
    """Return the temporary supplier YAML path."""
    return data_dir / "suppliers" / _SUPPLIER / "supplier.yaml"


@pytest.mark.parametrize(
    ("count", "expected"),
    ((10, (3, 3, 2, 2)), (15, (4, 4, 4, 3))),
)
def test_plan_videos_spreads_count_round_robin(
    data_dir: Path, count: int, expected: tuple[int, ...]
) -> None:
    """Leftovers go to the first variants and video i takes variant i % V."""
    variants = _variants(data_dir)

    plans = order_service.plan_videos(variants, count)

    assert len(plans) == count
    counts = Counter(plan.variant_id for plan in plans)
    assert tuple(counts[variant.id] for variant in variants) == expected
    for index, plan in enumerate(plans):
        variant = variants[index % len(variants)]
        assert plan.variant_id == variant.id
        assert plan.prompt_key == variant.prompt_key


def test_plan_videos_makes_random_hex_keys_lengths_and_seeds(data_dir: Path) -> None:
    """Every video gets its own 12-hex key, a 108..132 length and a key seed."""
    plans = order_service.plan_videos(_variants(data_dir), 20)

    keys = [plan.key for plan in plans]
    assert all(key is not None and _KEY_RE.fullmatch(key) for key in keys)
    assert len(set(keys)) == len(keys)
    assert all(108 <= plan.length_frames <= 132 for plan in plans)
    assert all(1 <= plan.seed <= 2**48 - 1 for plan in plans)
    assert all(plan.seed == order_service.seed_from_key(plan.key) for plan in plans)


def test_seed_from_key_is_deterministic() -> None:
    """The seed is a stable projection of the key into 1..2**48-1."""
    key = "abc123def456"
    expected = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") % (2**48 - 1) + 1

    assert order_service.seed_from_key(key) == expected
    assert order_service.seed_from_key(key) == expected
    assert 1 <= expected <= 2**48 - 1


@pytest.mark.parametrize("source", (store.SOURCE_MANUAL, store.SOURCE_AUTO))
def test_plan_order_persists_a_running_order_with_queued_videos(
    connection: Connection, data_dir: Path, source: str
) -> None:
    """The order is running with the requested N, its videos are queued."""
    order, videos = _plan(connection, data_dir, count=6, source=source)
    connection.commit()

    assert order == store.GenOrder(
        id=order.id,
        supplier_id=_SUPPLIER,
        requested=6,
        status=store.ORDER_RUNNING,
        source=source,
        stop_reason=None,
        created_at=_NOW.isoformat(),
        stopped_at=None,
    )
    assert store.get_order(connection, order.id) == order
    assert len(videos) == 6
    assert {video.order_id for video in videos} == {order.id}
    assert {video.supplier_id for video in videos} == {_SUPPLIER}
    assert all(video.status == store.VIDEO_QUEUED and video.attempts == 0 for video in videos)
    assert len({video.key for video in videos}) == 6
    counts = Counter(video.variant_id for video in videos)
    assert tuple(counts[variant.id] for variant in _variants(data_dir)) == (2, 2, 1, 1)


@pytest.mark.parametrize("count", (0, -1, True, "3"))
def test_plan_order_rejects_a_non_positive_count(
    connection: Connection, data_dir: Path, count: Any
) -> None:
    """A zero, negative, boolean or non-integer count writes nothing."""
    with pytest.raises(ValueError, match="количество"):
        _plan(connection, data_dir, count=count)

    assert _count_rows(connection, "gen_orders") == 0
    assert _count_rows(connection, "gen_videos") == 0


def test_plan_videos_rejects_a_supplier_without_variants() -> None:
    """An empty variant list is a supplier error, not an empty order."""
    with pytest.raises(SupplierError, match="нет вариантов"):
        order_service.plan_videos((), 3)


def test_plan_order_rejects_a_supplier_without_variants(
    connection: Connection, data_dir: Path
) -> None:
    """A supplier whose YAML declares no variants is rejected before any insert."""
    path = _supplier_yaml(data_dir)
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["variants"] = {}
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")

    with pytest.raises(SupplierError):
        _plan(connection, data_dir, count=3)

    assert _count_rows(connection, "gen_orders") == 0


def test_plan_order_rejects_an_unknown_supplier(connection: Connection, data_dir: Path) -> None:
    """A missing supplier directory is a supplier error and writes nothing."""
    with pytest.raises(SupplierError):
        order_service.plan_order(
            connection,
            data_dir=data_dir,
            supplier_id="missing",
            count=3,
            source=store.SOURCE_MANUAL,
            now=_NOW,
        )

    assert _count_rows(connection, "gen_orders") == 0


def test_plan_order_rejects_an_unknown_source(connection: Connection, data_dir: Path) -> None:
    """A source outside manual/auto is rejected before any insert."""
    with pytest.raises(ValueError, match="source"):
        _plan(connection, data_dir, count=2, source="bogus")

    assert _count_rows(connection, "gen_orders") == 0
