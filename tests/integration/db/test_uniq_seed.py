"""Full uint64 uniq seed in the PostgreSQL journal and stock."""

from __future__ import annotations

from pathlib import Path

from content_factory.db import generator_runs, stock
from content_factory.db.connection import connect
from content_factory.db.migrations.runner import applied_versions
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ, JournalPlanItem
from content_factory.schemas.stock.uniqueization import StockUniqueization

_RUN_ID = "20261214T000000Z"
_PROFILE = "uniq/shorts_ru"
_CANARY_SEED = 11146733855662250218
_MAX_SEED = 18446744073709551615
_NOW = "2026-12-14T00:00:00+00:00"
_PUBLISHED = "uniq/ru/uniq_shorts_ru/20261214T000000Z/source/clip.mp4"


def _plan_item(file: str) -> JournalPlanItem:
    """Build one uniq plan item whose seed is not known yet."""
    return JournalPlanItem(profile=_PROFILE, file=file, producer="uniq", type="video")


def test_mark_qc_pending_stores_uint64_seed(pg: Path) -> None:
    planned = "clip_01_20261214T000000Z_001_uniq.mp4"
    inserted = "clip_01_20261214T000000Z_002_uniq.mp4"
    connection = connect(pg)
    try:
        assert "0022" in applied_versions(connection)
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=(_PROFILE,),
            count=2,
            content_type="video",
            now=_NOW,
            run_kind=RUN_KIND_UNIQ,
        )
        generator_runs.insert_plan(connection, _RUN_ID, (_plan_item(planned),), _NOW)
        generator_runs.mark_qc_pending(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=planned,
            source_path=_PUBLISHED,
            frames=119,
            seed=_CANARY_SEED,
            attempt=1,
            now=_NOW,
        )
        generator_runs.mark_qc_pending(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=inserted,
            source_path=_PUBLISHED,
            frames=119,
            seed=_MAX_SEED,
            attempt=1,
            now=_NOW,
        )
        connection.commit()
        rows = {row.file: row for row in generator_runs.list_items(connection, _RUN_ID)}
    finally:
        connection.close()

    assert rows[planned].seed == _CANARY_SEED
    assert rows[planned].status == generator_runs.QC_PENDING
    assert rows[inserted].seed == _MAX_SEED
    assert rows[inserted].status == generator_runs.QC_PENDING


def test_stock_uniqueization_stores_uint64_seed(pg: Path) -> None:
    connection = connect(pg)
    try:
        for index, seed in enumerate((_CANARY_SEED, _MAX_SEED), start=1):
            path = f"content/general/ru/uniq-{index}.mp4"
            stock.upsert_uniqueization(
                connection,
                StockUniqueization(
                    path=path,
                    copy_id=f"{index:064x}",
                    source_sha256="b" * 64,
                    copy_index=index,
                    copy_sha256="c" * 64,
                    engine_version="0.2.0",
                    recipe_version="recipe-1",
                    seed=seed,
                    effects=[{"name": "grain", "opacity": 0.1}],
                    qc={"passed": True, "checks": {"frames": 119}},
                    created_at=_NOW,
                ),
            )
            connection.commit()
            stored = stock.get_uniqueization(connection, path)
            assert stored is not None
            assert stored.seed == seed
            assert stored.sidecar()["seed"] == seed
    finally:
        connection.close()
