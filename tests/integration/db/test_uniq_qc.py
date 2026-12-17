"""Independent QC queue: leases, single-writer transitions and item release."""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db import generator_runs, uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.sources import upsert_source
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ, JournalPlanItem
from content_factory.schemas.generator.uniqueizer import SourceCandidate

_RUN_ID = "20260101T000000Z"
_PROFILE = "dating/profile_2"
_SOURCE = "sources/ru/dating_profile_2/clip_01.mp4"
_ITEM = "clip_01_20260101T000000Z_001_uniq.mp4"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_RESULT = '{"version": 1, "status": "completed"}'
_RESULT_SHA = hashlib.sha256(_RESULT.encode()).hexdigest()
_OUTPUT_SHA = "a" * 64
_PUBLISHED = "uniq/ru/dating_profile_2/20260101T000000Z/source/clip.mp4"
_PUBLISHED_RESULT = _PUBLISHED + ".uniq.json"


def _connect(tmp_path: Path):
    return connect(tmp_path / "db" / "db.sqlite3")


def _seed(tmp_path: Path, *, claim_status: str = uniq.COMPLETED) -> None:
    """Create one source, one run item and its completed uniq claim."""
    connection = _connect(tmp_path)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=_SOURCE,
                language="ru",
                profile_id=_PROFILE,
                sha256="source-hash",
                size=10,
                duration=5.0,
            ),
            _NOW.isoformat(),
        )
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=(_PROFILE,),
            count=1,
            content_type="video",
            now=_NOW.isoformat(),
            run_kind=RUN_KIND_UNIQ,
        )
        generator_runs.insert_plan(
            connection,
            _RUN_ID,
            (
                JournalPlanItem(
                    profile=_PROFILE,
                    file=_ITEM,
                    producer="uniq",
                    type="video",
                    seed=7,
                    frames=119,
                ),
            ),
            _NOW.isoformat(),
        )
        connection.execute(
            """
            INSERT INTO uniq_claims (
                language, profile_id, source_path, copy_index, source_sha256,
                attempt, status, item, run_id, owner, lease_until, journaled,
                published_path, published_result_path, output_sha256, result_json,
                created_at, updated_at
            ) VALUES ('ru', ?, ?, 1, 'source-hash', 1, ?, ?, ?, 'producer',
                      '2099-01-01T00:00:00+00:00', 1, ?, ?, ?, ?, ?, ?)
            """,
            (
                _PROFILE,
                _SOURCE,
                claim_status,
                _ITEM,
                _RUN_ID,
                _PUBLISHED,
                _PUBLISHED_RESULT,
                _OUTPUT_SHA,
                _RESULT,
                _NOW.isoformat(),
                _NOW.isoformat(),
            ),
        )
        generator_runs.mark_qc_pending(
            connection,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=_ITEM,
            source_path=_PUBLISHED,
            frames=119,
            now=_NOW.isoformat(),
        )
        uniq_qc.reset_pending(
            connection,
            profile_id=_PROFILE,
            source_path=_SOURCE,
            copy_index=1,
            result_json=_RESULT,
            output_sha256=_OUTPUT_SHA,
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _claim(tmp_path: Path, owner: str = "qc-1", *, offset: int = 0) -> uniq_qc.UniqQc | None:
    """Claim the seeded row for *owner* at a moment after *offset* seconds."""
    connection = _connect(tmp_path)
    try:
        rows = uniq_qc.claim_due(
            connection,
            owner=owner,
            now=_NOW + timedelta(seconds=offset),
            lease_seconds=60,
            profiles=(_PROFILE,),
        )
    finally:
        connection.close()
    return rows[0] if rows else None


def _qc(tmp_path: Path) -> uniq_qc.UniqQc:
    connection = _connect(tmp_path)
    try:
        row = uniq_qc.read_qc(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert row is not None
    return row


def _claim_row(tmp_path: Path) -> uniq.UniqClaim:
    connection = _connect(tmp_path)
    try:
        row = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert row is not None
    return row


def _item_status(tmp_path: Path) -> str:
    connection = _connect(tmp_path)
    try:
        return generator_runs.list_items(connection, _RUN_ID)[0].status
    finally:
        connection.close()


def _crash_window(tmp_path: Path) -> None:
    """Drop the journal row and lease of the completed-but-unjournaled claim."""
    connection = _connect(tmp_path)
    try:
        connection.execute(
            "DELETE FROM generator_items WHERE run_id = ? AND file = ?",
            (_RUN_ID, _ITEM),
        )
        connection.execute(
            "UPDATE uniq_claims SET journaled = 0, lease_until = ? "
            "WHERE profile_id = ? AND source_path = ? AND copy_index = 1",
            ("2025-12-31T00:00:00+00:00", _PROFILE, _SOURCE),
        )
        connection.commit()
    finally:
        connection.close()


def _adopt_claim(tmp_path: Path, *, run_id: str, item: str) -> None:
    """Simulate a producer tick that adopts the completed claim under a new run."""
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=run_id,
            profiles=(_PROFILE,),
            count=1,
            content_type="video",
            now=_NOW.isoformat(),
            run_kind=RUN_KIND_UNIQ,
        )
        connection.execute(
            "UPDATE uniq_claims SET run_id = ?, item = ?, journaled = 0, updated_at = ? "
            "WHERE profile_id = ? AND source_path = ? AND copy_index = 1",
            (run_id, item, _NOW.isoformat(), _PROFILE, _SOURCE),
        )
        connection.commit()
    finally:
        connection.close()


def _in_flight(tmp_path: Path) -> int:
    connection = _connect(tmp_path)
    try:
        return generator_runs.count_in_flight_items(connection, _PROFILE)
    finally:
        connection.close()


def _release(tmp_path: Path, qc: uniq_qc.UniqQc, *, status: str = "downloaded") -> bool:
    connection = _connect(tmp_path)
    try:
        return uniq_qc.pass_qc(
            connection,
            qc,
            owner=qc.owner,
            output_sha256=_OUTPUT_SHA,
            result_sha256=_RESULT_SHA,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=_ITEM,
            source_path=_PUBLISHED,
            release_status=status,
            frames=119,
            now=_NOW,
        )
    finally:
        connection.close()


def test_reset_pending_replaces_a_previous_pass(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    assert _release(tmp_path, qc)
    assert _qc(tmp_path).status == uniq_qc.PASSED

    connection = _connect(tmp_path)
    try:
        uniq_qc.reset_pending(
            connection,
            profile_id=_PROFILE,
            source_path=_SOURCE,
            copy_index=1,
            result_json='{"version": 2}',
            output_sha256="b" * 64,
            now=_NOW + timedelta(minutes=1),
        )
        connection.commit()
    finally:
        connection.close()

    row = _qc(tmp_path)
    assert row.status == uniq_qc.PENDING
    assert row.attempt == 0
    assert row.reason is None
    assert row.checked_at is None
    assert row.output_sha256 == "b" * 64
    assert row.result_sha256 == hashlib.sha256(b'{"version": 2}').hexdigest()


def test_claim_due_is_single_writer_and_reclaims_an_expired_lease(tmp_path: Path) -> None:
    _seed(tmp_path)

    first = _claim(tmp_path, "qc-1")
    second = _claim(tmp_path, "qc-2")

    assert first is not None and first.owner == "qc-1" and first.attempt == 1
    assert second is None
    assert _qc(tmp_path).owner == "qc-1"

    third = _claim(tmp_path, "qc-2", offset=120)

    assert third is not None and third.owner == "qc-2" and third.attempt == 2


def test_claim_due_skips_rows_whose_producer_claim_is_not_completed(tmp_path: Path) -> None:
    _seed(tmp_path, claim_status=uniq.RETRY)

    assert _claim(tmp_path) is None
    assert _qc(tmp_path).status == uniq_qc.PENDING


def test_pass_qc_releases_the_item_with_the_checked_hashes(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None

    assert _release(tmp_path, qc)
    passed = _qc(tmp_path)

    assert passed.status == uniq_qc.PASSED
    assert passed.output_sha256 == _OUTPUT_SHA
    assert passed.result_sha256 == _RESULT_SHA
    assert passed.checked_at is not None
    assert _item_status(tmp_path) == generator_runs.DOWNLOADED
    assert not _release(tmp_path, replace(qc, status=uniq_qc.RUNNING))


def test_pass_qc_creates_a_missing_item_idempotently(tmp_path: Path) -> None:
    _seed(tmp_path)
    connection = _connect(tmp_path)
    try:
        connection.execute(
            "DELETE FROM generator_items WHERE run_id = ? AND file = ?",
            (_RUN_ID, _ITEM),
        )
        connection.commit()
    finally:
        connection.close()
    qc = _claim(tmp_path)
    assert qc is not None

    assert _release(tmp_path, qc, status=generator_runs.TEXT_READY)

    assert _item_status(tmp_path) == generator_runs.TEXT_READY


def test_pass_qc_refuses_a_stale_item_after_the_producer_adopts_the_claim(
    tmp_path: Path,
) -> None:
    """A producer adoption between QC read and pass must not strand its item."""
    _seed(tmp_path)
    _crash_window(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None

    adopted_run = "20260101T000100Z"
    adopted_item = "clip_01_20260101T000100Z_001_uniq.mp4"
    _adopt_claim(tmp_path, run_id=adopted_run, item=adopted_item)

    assert not _release(tmp_path, qc)
    assert _qc(tmp_path).status == uniq_qc.RUNNING
    connection = _connect(tmp_path)
    try:
        assert generator_runs.list_items(connection, _RUN_ID) == []
        adopted = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert adopted is not None
    assert adopted.run_id == adopted_run and adopted.item == adopted_item
    assert adopted.journaled is False

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_check(
            connection,
            qc,
            owner=qc.owner,
            reason="claim uniq сменил item во время QC",
            now=_NOW,
        )
        generator_runs.mark_qc_pending(
            connection,
            run_id=adopted_run,
            profile=_PROFILE,
            file=adopted_item,
            source_path=_PUBLISHED,
            frames=119,
            now=_NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    next_qc = _claim(tmp_path, "qc-2", offset=120)
    assert next_qc is not None
    connection = _connect(tmp_path)
    try:
        assert uniq_qc.pass_qc(
            connection,
            next_qc,
            owner=next_qc.owner,
            output_sha256=_OUTPUT_SHA,
            result_sha256=_RESULT_SHA,
            run_id=adopted_run,
            profile=_PROFILE,
            file=adopted_item,
            source_path=_PUBLISHED,
            release_status=generator_runs.DOWNLOADED,
            frames=119,
            now=_NOW + timedelta(seconds=120),
        )
        released = generator_runs.list_items(connection, adopted_run)[0]
        claim = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert released.status == generator_runs.DOWNLOADED
    assert claim is not None and claim.journaled is True


def test_retry_quality_after_adoption_moves_the_adopted_item(tmp_path: Path) -> None:
    """A stale retry verdict must not leave the adopted qc_pending item."""
    _seed(tmp_path)
    _crash_window(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    adopted_run = "20260101T000100Z"
    adopted_item = "clip_01_20260101T000100Z_001_uniq.mp4"
    _adopt_claim(tmp_path, run_id=adopted_run, item=adopted_item)

    connection = _connect(tmp_path)
    try:
        assert not uniq_qc.retry_quality(
            connection,
            qc,
            owner=qc.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            reason="QC движка uniq не пройден",
            now=_NOW,
        )
    finally:
        connection.close()
    assert _qc(tmp_path).status == uniq_qc.RUNNING
    assert _claim_row(tmp_path).status == uniq.COMPLETED
    assert _in_flight(tmp_path) == 0

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_check(
            connection,
            qc,
            owner=qc.owner,
            reason="claim uniq сменил item во время QC",
            now=_NOW,
        )
    finally:
        connection.close()
    next_qc = _claim(tmp_path, "qc-2", offset=120)
    assert next_qc is not None

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_quality(
            connection,
            next_qc,
            owner=next_qc.owner,
            claim_run_id=adopted_run,
            claim_profile=_PROFILE,
            claim_item=adopted_item,
            claim_published_path=_PUBLISHED,
            reason="QC движка uniq не пройден",
            now=_NOW + timedelta(seconds=120),
        )
        item = generator_runs.list_items(connection, adopted_run)[0]
        claim = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert item.status == generator_runs.RETRY
    assert claim is not None and claim.status == uniq.RETRY
    assert claim.published_path is None
    assert _in_flight(tmp_path) == 0


def test_fail_qc_after_adoption_closes_the_adopted_item(tmp_path: Path) -> None:
    """A stale permanent verdict must not leave the adopted item in flight."""
    _seed(tmp_path)
    _crash_window(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    adopted_run = "20260101T000100Z"
    adopted_item = "clip_01_20260101T000100Z_001_uniq.mp4"
    _adopt_claim(tmp_path, run_id=adopted_run, item=adopted_item)

    connection = _connect(tmp_path)
    try:
        assert not uniq_qc.fail_qc(
            connection,
            qc,
            owner=qc.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            claim_status=uniq.SOURCE_FAILED,
            reason="источник uniq пропал после render",
            now=_NOW,
        )
    finally:
        connection.close()
    assert _qc(tmp_path).status == uniq_qc.RUNNING
    assert _claim_row(tmp_path).status == uniq.COMPLETED
    assert _in_flight(tmp_path) == 0

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_check(
            connection,
            qc,
            owner=qc.owner,
            reason="claim uniq сменил item во время QC",
            now=_NOW,
        )
    finally:
        connection.close()
    next_qc = _claim(tmp_path, "qc-2", offset=120)
    assert next_qc is not None

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.fail_qc(
            connection,
            next_qc,
            owner=next_qc.owner,
            claim_run_id=adopted_run,
            claim_profile=_PROFILE,
            claim_item=adopted_item,
            claim_published_path=_PUBLISHED,
            claim_status=uniq.SOURCE_FAILED,
            reason="источник uniq пропал после render",
            now=_NOW + timedelta(seconds=120),
        )
        item = generator_runs.list_items(connection, adopted_run)[0]
        claim = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert item.status == generator_runs.ITEM_FAILED
    assert claim is not None and claim.status == uniq.SOURCE_FAILED
    assert _in_flight(tmp_path) == 0


def test_invalidate_claim_closes_the_adopted_qc_pending_item(tmp_path: Path) -> None:
    """A source failure after adoption must release the adopted in-flight item."""
    _seed(tmp_path)
    _crash_window(tmp_path)
    adopted_run = "20260101T000100Z"
    adopted_item = "clip_01_20260101T000100Z_001_uniq.mp4"
    _adopt_claim(tmp_path, run_id=adopted_run, item=adopted_item)
    connection = _connect(tmp_path)
    try:
        generator_runs.mark_qc_pending(
            connection,
            run_id=adopted_run,
            profile=_PROFILE,
            file=adopted_item,
            source_path=_PUBLISHED,
            frames=119,
            now=_NOW.isoformat(),
        )
        connection.commit()
        claim = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert claim is not None
    assert _in_flight(tmp_path) == 1

    connection = _connect(tmp_path)
    try:
        uniq.invalidate_claim(connection, claim, error="output uniq пропал", now=_NOW)
        item = generator_runs.list_items(connection, adopted_run)[0]
        closed = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert closed is not None and closed.status == uniq.SOURCE_FAILED
    assert item.status == generator_runs.ITEM_FAILED
    assert _in_flight(tmp_path) == 0


def test_parallel_pass_qc_keeps_the_three_copy_limit(tmp_path: Path) -> None:
    """Two concurrent passes cannot both accept a third copy of one source."""
    connection = _connect(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=(_PROFILE,),
            count=4,
            content_type="video",
            now=_NOW.isoformat(),
            run_kind=RUN_KIND_UNIQ,
        )
        for copy_index in range(1, 5):
            item = f"clip_{copy_index}.mp4"
            published = f"{_PUBLISHED}.{copy_index}"
            if copy_index <= 2:
                claim_status = uniq.COMPLETED
                journaled = 1
                qc_status = uniq_qc.PASSED
                owner = ""
            else:
                claim_status = uniq.COMPLETED
                journaled = 0
                qc_status = uniq_qc.RUNNING
                owner = f"qc-{copy_index}"
            connection.execute(
                """
                INSERT INTO uniq_claims (
                    language, profile_id, source_path, copy_index, source_sha256,
                    attempt, status, item, run_id, owner, lease_until, journaled,
                    published_path, published_result_path, output_sha256, result_json,
                    created_at, updated_at
                ) VALUES ('ru', ?, ?, ?, 'source-hash', 1, ?, ?, ?, 'producer',
                          '2099-01-01T00:00:00+00:00', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _PROFILE,
                    _SOURCE,
                    copy_index,
                    claim_status,
                    item,
                    _RUN_ID,
                    journaled,
                    published,
                    published + ".json",
                    _OUTPUT_SHA,
                    _RESULT,
                    _NOW.isoformat(),
                    _NOW.isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT INTO uniq_qc (
                    profile_id, source_path, copy_index, status, owner, lease_until,
                    attempt, result_sha256, output_sha256, reason, checked_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '2099-01-01T00:00:00+00:00', 1, ?, ?, NULL,
                          NULL, ?, ?)
                """,
                (
                    _PROFILE,
                    _SOURCE,
                    copy_index,
                    qc_status,
                    owner,
                    _RESULT_SHA,
                    _OUTPUT_SHA,
                    _NOW.isoformat(),
                    _NOW.isoformat(),
                ),
            )
        connection.commit()
    finally:
        connection.close()

    barrier = threading.Barrier(2)

    def pass_copy(copy_index: int) -> bool:
        worker = _connect(tmp_path)
        try:
            qc = uniq_qc.read_qc(worker, _PROFILE, _SOURCE, copy_index)
            assert qc is not None
            barrier.wait()
            return uniq_qc.pass_qc(
                worker,
                qc,
                owner=f"qc-{copy_index}",
                output_sha256=_OUTPUT_SHA,
                result_sha256=_RESULT_SHA,
                run_id=_RUN_ID,
                profile=_PROFILE,
                file=f"clip_{copy_index}.mp4",
                source_path=f"{_PUBLISHED}.{copy_index}",
                release_status=generator_runs.DOWNLOADED,
                frames=119,
                now=_NOW,
                source_sha256="source-hash",
            )
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pass_copy, (3, 4)))

    assert sorted(results) == [False, True]
    connection = _connect(tmp_path)
    try:
        passed = uniq_qc.count_passed(
            connection,
            profile_id=_PROFILE,
            source_path=_SOURCE,
            source_sha256="source-hash",
        )
    finally:
        connection.close()
    assert passed == 3


def test_retry_check_keeps_the_item_at_qc_pending(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_check(
            connection,
            qc,
            owner=qc.owner,
            reason="ffprobe недоступен",
            now=_NOW,
        )
    finally:
        connection.close()

    row = _qc(tmp_path)
    assert row.status == uniq_qc.RETRY
    assert row.reason == "ffprobe недоступен"
    assert _item_status(tmp_path) == generator_runs.QC_PENDING


def test_retry_quality_returns_the_claim_and_item_to_the_producer(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_quality(
            connection,
            qc,
            owner=qc.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            reason="QC движка uniq не пройден",
            now=_NOW,
        )
    finally:
        connection.close()

    assert _qc(tmp_path).status == uniq_qc.RETRY
    claim = _claim_row(tmp_path)
    assert claim.status == uniq.RETRY
    assert claim.published_path is None
    assert claim.published_result_path is None
    assert claim.result_json is None
    assert claim.output_sha256 is None
    assert claim.journaled is False
    assert _item_status(tmp_path) == generator_runs.RETRY
    assert _claim(tmp_path, "qc-2", offset=120) is None


def test_fail_qc_closes_the_claim_and_item_without_a_retry(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.fail_qc(
            connection,
            qc,
            owner=qc.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            claim_status=uniq.SOURCE_FAILED,
            reason="источник uniq пропал после render",
            now=_NOW,
        )
    finally:
        connection.close()

    assert _qc(tmp_path).status == uniq_qc.FAILED
    claim = _claim_row(tmp_path)
    assert claim.status == uniq.SOURCE_FAILED
    assert claim.journaled is True
    assert _item_status(tmp_path) == generator_runs.ITEM_FAILED
    assert _claim(tmp_path, "qc-2", offset=120) is None


def test_reset_for_claim_drops_an_old_pass(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    assert _release(tmp_path, qc)

    connection = _connect(tmp_path)
    try:
        uniq_qc.reset_for_claim(
            connection,
            profile_id=_PROFILE,
            source_path=_SOURCE,
            copy_index=1,
        )
        connection.commit()
    finally:
        connection.close()

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.read_qc(connection, _PROFILE, _SOURCE, 1) is None
    finally:
        connection.close()


def test_fail_qc_closes_a_released_item_after_a_withdrawn_pass(tmp_path: Path) -> None:
    """A permanent verdict must close an item already released by a pass."""
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    assert _release(tmp_path, qc)
    connection = _connect(tmp_path)
    try:
        assert uniq_qc.invalidate_passed(
            connection,
            profile_id=_PROFILE,
            source_path=_SOURCE,
            copy_index=1,
            reason="result uniq заменён после QC",
            now=_NOW,
        )
    finally:
        connection.close()

    retry = _claim(tmp_path, "qc-2", offset=120)
    assert retry is not None
    connection = _connect(tmp_path)
    try:
        assert uniq_qc.fail_qc(
            connection,
            retry,
            owner=retry.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            claim_status=uniq.SOURCE_FAILED,
            reason="источник uniq пропал после render",
            now=_NOW + timedelta(seconds=120),
        )
        item = generator_runs.list_items(connection, _RUN_ID)[0]
        claim = uniq.read_claim(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()

    assert item.status == generator_runs.ITEM_FAILED
    assert claim is not None and claim.status == uniq.SOURCE_FAILED


def test_reused_claim_closes_the_old_qc_pending_item(tmp_path: Path) -> None:
    """A new source version must not leave the old version's item in flight."""
    _seed(tmp_path)
    next_run = "20260102T000000Z"
    next_item = "clip_01_20260102T000000Z_001_uniq.mp4"
    connection = _connect(tmp_path)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=_SOURCE,
                language="ru",
                profile_id=_PROFILE,
                sha256="new-source-hash",
                size=11,
                duration=5.0,
            ),
            (_NOW + timedelta(days=1)).isoformat(),
        )
        connection.commit()
        claim = uniq.claim_next(
            connection,
            language="ru",
            profile_id=_PROFILE,
            owner="producer-2",
            now=_NOW + timedelta(days=1),
            lease_seconds=3600,
            item=next_item,
            run_id=next_run,
            attempt_root=tmp_path / "uniq",
        )
        old_item = generator_runs.list_items(connection, _RUN_ID)[0]
        qc = uniq_qc.read_qc(connection, _PROFILE, _SOURCE, 1)
        in_flight = generator_runs.count_in_flight_items(connection, _PROFILE)
    finally:
        connection.close()

    assert claim is not None
    assert claim.attempt == 1
    assert claim.run_id == next_run
    assert claim.item == next_item
    assert old_item.status == generator_runs.ITEM_FAILED
    assert "заново" in (old_item.error or "")
    assert qc is None
    assert in_flight == 0


def test_check_results_and_reason_are_stored_on_qc_and_attempt_rows(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    results = '[{"id":"clef_profile","kind":"clef","status":"passed"}]'

    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_check(
            connection,
            qc,
            owner=qc.owner,
            reason="проверка clef_profile: Clef недоступен",
            now=_NOW + timedelta(seconds=10),
            check_results=results,
            check_reason="проверка clef_profile: Clef недоступен",
        )
        connection.commit()
    finally:
        connection.close()
    retried = _qc(tmp_path)
    assert retried.check_results == results
    assert retried.check_reason == "проверка clef_profile: Clef недоступен"

    claimed = _claim(tmp_path, "qc-2", offset=120)
    assert claimed is not None
    connection = _connect(tmp_path)
    try:
        assert uniq_qc.retry_quality(
            connection,
            claimed,
            owner=claimed.owner,
            claim_run_id=_RUN_ID,
            claim_profile=_PROFILE,
            claim_item=_ITEM,
            claim_published_path=_PUBLISHED,
            reason="проверка judge_profile: отклонено",
            now=_NOW + timedelta(seconds=130),
            check_results=results,
            check_reason="проверка judge_profile: отклонено",
            attempt=1,
        )
        connection.commit()
    finally:
        connection.close()
    rejected = _qc(tmp_path)
    assert rejected.check_results == results
    assert rejected.check_reason == "проверка judge_profile: отклонено"
    connection = _connect(tmp_path)
    try:
        attempts = uniq_qc.list_attempts(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert attempts and attempts[0].check_results == results
    assert attempts[0].check_reason == "проверка judge_profile: отклонено"


def test_pass_qc_stores_compact_check_results_in_attempt(tmp_path: Path) -> None:
    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    results = '[{"id":"clef_profile","kind":"clef","status":"passed"}]'
    connection = _connect(tmp_path)
    try:
        assert uniq_qc.pass_qc(
            connection,
            qc,
            owner=qc.owner,
            output_sha256=_OUTPUT_SHA,
            result_sha256=_RESULT_SHA,
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=_ITEM,
            source_path=_PUBLISHED,
            release_status=generator_runs.TEXT_READY,
            frames=119,
            now=_NOW + timedelta(seconds=10),
            check_results=results,
            attempt=1,
            attempt_status="passed",
        )
        connection.commit()
        attempts = uniq_qc.list_attempts(connection, _PROFILE, _SOURCE, 1)
    finally:
        connection.close()
    assert _qc(tmp_path).check_results == results
    assert attempts[0].check_results == results


def _service_context(tmp_path: Path):
    from types import SimpleNamespace

    from content_factory.services.production import uniq_qc as service

    return service._CheckContext(
        data_dir=tmp_path,
        profile=SimpleNamespace(),
        config=SimpleNamespace(),
        settings=SimpleNamespace(safety_frames=12, safety_frame_attempts=2),
        allow_unchecked_content_id=False,
    )


def test_uniq_qc_runs_profile_checks_only_after_base_and_content_id(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from content_factory.services.production import uniq_qc as service

    _seed(tmp_path)
    qc = _claim(tmp_path)
    assert qc is not None
    context = _service_context(tmp_path)
    connection = _connect(tmp_path)
    claim = _claim_row(tmp_path)
    try:
        monkeypatch.setattr(
            service, "_claim_check", lambda *args, **kwargs: service._ClaimCheck(claim, None)
        )
        monkeypatch.setattr(service, "_checked_result", lambda *args, **kwargs: (True, _RESULT_SHA))
        order: list[str] = []

        def artifact(*args, **kwargs):
            order.append("artifact")
            return None

        def source(*args, **kwargs):
            order.append("source")
            return None

        def content_gate(*args, **kwargs):
            order.append("content_id")
            return service._ContentIdGate(True, False, "checked", None)

        def content_transition(*args, **kwargs):
            order.append("content_transition")
            return None

        def profile_checks(*args, **kwargs):
            order.append("profile_checks")
            from content_factory.services.production.profile_checks import (
                CheckResult,
                CheckRun,
            )

            run = CheckRun(
                passed=True,
                results=(CheckResult("clef_qc", "clef", "passed"),),
            )
            return run, None

        def finish(*args, **kwargs):
            order.append("finish")
            assert kwargs["check_run"] is not None
            return "passed"

        monkeypatch.setattr(service, "_artifact_gate", artifact)
        monkeypatch.setattr(service, "_source_gate", source)
        monkeypatch.setattr(service.uniq_qc, "count_passed", lambda *args, **kwargs: 0)
        monkeypatch.setattr(service, "_content_id_gate", content_gate)
        monkeypatch.setattr(service, "_content_id_transition", content_transition)
        monkeypatch.setattr(service, "_profile_checks", profile_checks)
        monkeypatch.setattr(service, "_finish_checked", finish)

        assert service._check(connection, context, qc, _NOW) == "passed"
        assert order == [
            "artifact",
            "source",
            "content_id",
            "content_transition",
            "profile_checks",
            "finish",
        ]

        order.clear()
        monkeypatch.setattr(
            service,
            "_artifact_gate",
            lambda *args, **kwargs: order.append("base_failed") or "retry",
        )
        monkeypatch.setattr(
            service, "_profile_checks", lambda *args, **kwargs: order.append("profile_checks")
        )
        assert service._check(connection, context, qc, _NOW) == "retry"
        assert order == ["base_failed", "source"]
        assert "profile_checks" not in order and "content_id" not in order
    finally:
        connection.close()


def test_profile_check_outcomes_persist_and_settle_qc(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.production import uniq_qc as service
    from content_factory.services.production.profile_checks import CheckResult, CheckRun

    profile = SimpleNamespace(
        checks=(ProfileCheck(id="clef_qc", kind="clef", enabled=True, stage="qc"),)
    )
    monkeypatch.setattr(service, "load_uniq_profile", lambda *args, **kwargs: profile)
    gate = service._ContentIdGate(True, False, "checked", None)
    output = tmp_path / "copy.mp4"
    output.write_bytes(b"copy")

    for outcome, expected in (
        ("quality", "retry"),
        ("transient", "retry"),
    ):
        root = tmp_path / outcome
        _seed(root)
        qc = _claim(root)
        assert qc is not None
        claim = _claim_row(root)
        reason = f"проверка clef_qc: {outcome}"
        run = CheckRun(
            passed=False,
            transient=outcome == "transient",
            reason=reason,
            results=(
                CheckResult(
                    "clef_qc", "clef", "error" if outcome == "transient" else "failed", reason
                ),
            ),
        )
        monkeypatch.setattr(service, "run_profile_checks", lambda *args, _run=run, **kwargs: _run)
        connection = _connect(root)
        try:
            check_run, transition = service._profile_checks(
                connection,
                _service_context(root),
                qc,
                claim,
                output=output,
                gate=gate,
                now=_NOW + timedelta(seconds=10),
            )
        finally:
            connection.close()
        assert check_run is run and transition == expected
        row = _qc(root)
        assert row.check_reason == reason
        assert row.check_results is not None and "clef_qc" in row.check_results
        if outcome == "quality":
            assert _claim_row(root).status == uniq.RETRY

    root = tmp_path / "permanent"
    _seed(root)
    qc = _claim(root)
    assert qc is not None
    claim = _claim_row(root)
    reason = "проверка clef_qc: постоянная ошибка"
    run = CheckRun(
        passed=False,
        permanent=True,
        reason=reason,
        results=(CheckResult("clef_qc", "clef", "failed", reason),),
    )
    monkeypatch.setattr(service, "run_profile_checks", lambda *args, _run=run, **kwargs: _run)
    connection = _connect(root)
    try:
        _, transition = service._profile_checks(
            connection,
            _service_context(root),
            qc,
            claim,
            output=output,
            gate=gate,
            now=_NOW + timedelta(seconds=10),
        )
    finally:
        connection.close()
    assert transition == "failed"
    row = _qc(root)
    assert row.status == uniq_qc.FAILED and row.check_reason == reason
    assert _claim_row(root).status == uniq.FAILED
