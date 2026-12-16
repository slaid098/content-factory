"""Limit of three QC-passed copies per uniq source version."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db import uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.sources import list_next_sources, upsert_source
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.uniqueizer import SourceCandidate

_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
_STAMP = _NOW.isoformat()
_SHA_A = "a" * 64
_SHA_B = "b" * 64


def _db(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


def _source(
    connection: Connection,
    *,
    profile_id: str,
    name: str,
    sha256: str,
) -> str:
    path = f"sources/ru/{profile_id.replace('/', '_')}/{name}.mp4"
    upsert_source(
        connection,
        SourceCandidate(
            path=path,
            language="ru",
            profile_id=profile_id,
            sha256=sha256,
            size=10,
            duration=5.0,
        ),
        _STAMP,
    )
    return path


def _claim_and_qc(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
    copy_index: int,
    claim_status: str = uniq.COMPLETED,
    qc_status: str = uniq_qc.PASSED,
    content_id_status: str | None = "checked",
) -> None:
    item = f"{profile_id.replace('/', '_')}_{copy_index}.mp4"
    run_id = f"run-{profile_id.replace('/', '_')}-{copy_index}"
    published = f"uniq/ru/{profile_id.replace('/', '_')}/run/source/{item}"
    connection.execute(
        """
        INSERT INTO uniq_claims (
            language, profile_id, source_path, copy_index, source_sha256,
            attempt, status, item, run_id, owner, lease_until, journaled,
            published_path, published_result_path, output_sha256, result_json,
            created_at, updated_at
        ) VALUES ('ru', ?, ?, ?, ?, 1, ?, ?, ?, 'owner',
                  '2099-01-01T00:00:00+00:00', 1, ?, ?, ?, '{}', ?, ?)
        """,
        (
            profile_id,
            source_path,
            copy_index,
            source_sha256,
            claim_status,
            item,
            run_id,
            published,
            published + ".json",
            "c" * 64,
            _STAMP,
            _STAMP,
        ),
    )
    connection.execute(
        """
        INSERT INTO uniq_qc (
            profile_id, source_path, copy_index, status, owner, lease_until,
            attempt, result_sha256, output_sha256, reason, checked_at,
            created_at, updated_at, content_id_status, content_id_reason,
            similarity_original, similarity_max_sibling
        ) VALUES (?, ?, ?, ?, '', '2099-01-01T00:00:00+00:00', 1,
                  'r', 'o', NULL, ?, ?, ?, ?, NULL, 0.1, 0.1)
        """,
        (
            profile_id,
            source_path,
            copy_index,
            qc_status,
            _STAMP,
            _STAMP,
            _STAMP,
            content_id_status,
        ),
    )


def _use_count(connection: Connection, source_path: str, value: int) -> None:
    connection.execute(
        "UPDATE source_items SET use_count = ? WHERE path = ?",
        (value, source_path),
    )


def _claim(
    connection: Connection,
    *,
    profile_id: str,
    tmp_path: Path,
    item: str = "item.mp4",
    run_id: str = "run-new",
) -> uniq.UniqClaim | None:
    return uniq.claim_next(
        connection,
        language="ru",
        profile_id=profile_id,
        owner="producer",
        now=_NOW,
        lease_seconds=3600,
        item=item,
        run_id=run_id,
        attempt_root=tmp_path / "attempts",
    )


def test_three_passed_copies_exhaust_source_only_for_their_profile(tmp_path: Path) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile_a = "uniq/profile_a"
        profile_b = "uniq/profile_b"
        source_a = _source(connection, profile_id=profile_a, name="clip", sha256=_SHA_A)
        source_b = _source(connection, profile_id=profile_b, name="clip", sha256=_SHA_B)
        for copy_index in (1, 2, 3):
            _claim_and_qc(
                connection,
                profile_id=profile_a,
                source_path=source_a,
                source_sha256=_SHA_A,
                copy_index=copy_index,
            )
        # A retry claim of the exhausted source must not be resumed either.
        _claim_and_qc(
            connection,
            profile_id=profile_a,
            source_path=source_a,
            source_sha256=_SHA_A,
            copy_index=4,
            claim_status=uniq.RETRY,
            qc_status=uniq_qc.RETRY,
            content_id_status=None,
        )
        _use_count(connection, source_a, 3)
        _claim_and_qc(
            connection,
            profile_id=profile_b,
            source_path=source_b,
            source_sha256=_SHA_B,
            copy_index=1,
            qc_status=uniq_qc.RETRY,
            content_id_status=None,
        )
        _use_count(connection, source_b, 1)
        connection.commit()

        assert (
            uniq_qc.count_passed(
                connection,
                profile_id=profile_a,
                source_path=source_a,
                source_sha256=_SHA_A,
            )
            == 3
        )
        assert _claim(connection, profile_id=profile_a, tmp_path=tmp_path) is None
        closed = uniq.read_claim(connection, profile_a, source_a, 4)
        closed_qc = uniq_qc.read_qc(connection, profile_a, source_a, 4)
        assert closed is not None and closed.status == uniq.FAILED
        assert closed.error and "исчерпан" in closed.error
        assert closed_qc is not None and closed_qc.status == uniq_qc.FAILED
        # Legacy source selection still sees the source row; only uniq skips it.
        assert [item.path for item in list_next_sources(connection, "ru", profile_a, None, 5)] == [
            source_a
        ]

        claim_b = _claim(connection, profile_id=profile_b, tmp_path=tmp_path)
        assert claim_b is not None
        assert claim_b.profile_id == profile_b
        assert claim_b.source_path == source_b
        assert claim_b.copy_index == 2
    finally:
        connection.close()


def test_only_passed_and_canary_not_checked_copies_consume_the_limit(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_A)
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=1,
        )
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=2,
            qc_status=uniq_qc.RETRY,
            content_id_status="not_checked",
        )
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=3,
            qc_status=uniq_qc.FAILED,
            content_id_status="rejected",
        )
        _use_count(connection, source, 3)
        connection.commit()

        assert (
            uniq_qc.count_passed(
                connection,
                profile_id=profile,
                source_path=source,
                source_sha256=_SHA_A,
            )
            == 1
        )
        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.copy_index == 4

        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=5,
            content_id_status="not_checked",
        )
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=6,
            content_id_status="checked",
        )
        connection.commit()
        assert (
            uniq_qc.count_passed(
                connection,
                profile_id=profile,
                source_path=source,
                source_sha256=_SHA_A,
            )
            == 3
        )
        assert (
            _claim(
                connection,
                profile_id=profile,
                tmp_path=tmp_path,
                item="item-2.mp4",
                run_id="run-new-2",
            )
            is None
        )
    finally:
        connection.close()


def test_old_source_version_passes_do_not_exhaust_a_new_version(tmp_path: Path) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_B)
        for copy_index in (1, 2, 3):
            _claim_and_qc(
                connection,
                profile_id=profile,
                source_path=source,
                source_sha256=_SHA_A,
                copy_index=copy_index,
            )
        connection.commit()

        assert (
            uniq_qc.count_passed(
                connection,
                profile_id=profile,
                source_path=source,
                source_sha256=_SHA_B,
            )
            == 0
        )
        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.source_sha256 == _SHA_B
        assert claim.copy_index == 1
    finally:
        connection.close()


def test_terminal_failed_claim_stops_the_source_in_uniq_layer(tmp_path: Path) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_A)
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=1,
            claim_status=uniq.FAILED,
            qc_status=uniq_qc.FAILED,
            content_id_status="rejected",
        )
        connection.commit()

        assert _claim(connection, profile_id=profile, tmp_path=tmp_path) is None
    finally:
        connection.close()


def _failed_claim(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
    copy_index: int = 1,
) -> None:
    key = source_path.replace("/", "_")
    item = f"{key}_{copy_index}.mp4"
    connection.execute(
        """
        INSERT INTO uniq_claims (
            language, profile_id, source_path, copy_index, source_sha256,
            attempt, status, item, run_id, owner, lease_until, journaled,
            error, created_at, updated_at
        ) VALUES ('ru', ?, ?, ?, ?, 1, ?, ?, ?, 'owner',
                  '2099-01-01T00:00:00+00:00', 1, 'failed', ?, ?)
        """,
        (
            profile_id,
            source_path,
            copy_index,
            source_sha256,
            uniq.FAILED,
            item,
            f"run-{key}-{copy_index}",
            _STAMP,
            _STAMP,
        ),
    )


def _adoptable_completed_claim(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
    copy_index: int,
) -> None:
    _claim_and_qc(
        connection,
        profile_id=profile_id,
        source_path=source_path,
        source_sha256=source_sha256,
        copy_index=copy_index,
        claim_status=uniq.COMPLETED,
        qc_status=uniq_qc.PENDING,
        content_id_status=None,
    )
    connection.execute(
        """
        UPDATE uniq_claims SET journaled = 0, lease_until = ?
        WHERE profile_id = ? AND source_path = ? AND copy_index = ?
        """,
        ("2020-01-01T00:00:00+00:00", profile_id, source_path, copy_index),
    )


def test_claim_next_closes_adoptable_claim_after_third_passed_copy(tmp_path: Path) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_A)
        for copy_index in (1, 2, 3):
            _claim_and_qc(
                connection,
                profile_id=profile,
                source_path=source,
                source_sha256=_SHA_A,
                copy_index=copy_index,
            )
        _adoptable_completed_claim(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=4,
        )
        connection.commit()

        assert _claim(connection, profile_id=profile, tmp_path=tmp_path) is None
        closed = uniq.read_claim(connection, profile, source, 4)
        assert closed is not None and closed.status == uniq.FAILED
        assert closed.journaled is True
        assert closed.error and "исчерпан" in closed.error
        closed_qc = uniq_qc.read_qc(connection, profile, source, 4)
        assert closed_qc is not None and closed_qc.status == uniq_qc.FAILED
    finally:
        connection.close()


def test_claim_next_closes_adoptable_claim_after_terminal_failed_version(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_A)
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=1,
            claim_status=uniq.FAILED,
            qc_status=uniq_qc.FAILED,
            content_id_status="rejected",
        )
        _adoptable_completed_claim(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=2,
        )
        connection.commit()

        assert _claim(connection, profile_id=profile, tmp_path=tmp_path) is None
        closed = uniq.read_claim(connection, profile, source, 2)
        assert closed is not None and closed.status == uniq.FAILED
        assert closed.journaled is True
        assert closed.error and "исчерпан" in closed.error
        closed_qc = uniq_qc.read_qc(connection, profile, source, 2)
        assert closed_qc is not None and closed_qc.status == uniq_qc.FAILED
    finally:
        connection.close()


def test_claim_next_pages_past_more_than_scan_limit_exhausted_sources(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        paths = [
            _source(
                connection,
                profile_id=profile,
                name=f"clip_{index:02d}",
                sha256=hashlib.sha256(f"clip_{index}".encode()).hexdigest(),
            )
            for index in range(55)
        ]
        shas = [hashlib.sha256(f"clip_{index}".encode()).hexdigest() for index in range(55)]
        for path, sha in zip(paths[:52], shas[:52], strict=False):
            _failed_claim(
                connection,
                profile_id=profile,
                source_path=path,
                source_sha256=sha,
            )
        connection.commit()

        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.source_path == paths[52]
        assert claim.copy_index == 1
    finally:
        connection.close()


def test_claim_next_wraps_when_cursor_sits_before_an_exhausted_tail(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        shas = [hashlib.sha256(f"clip_{index}".encode()).hexdigest() for index in range(55)]
        paths = [
            _source(
                connection,
                profile_id=profile,
                name=f"clip_{index:02d}",
                sha256=shas[index],
            )
            for index in range(55)
        ]
        for path, sha in zip(paths[1:], shas[1:], strict=False):
            _failed_claim(
                connection,
                profile_id=profile,
                source_path=path,
                source_sha256=sha,
            )
        connection.execute(
            """
            INSERT INTO uniq_cursors (language, profile_id, last_path, updated_at)
            VALUES ('ru', ?, ?, ?)
            """,
            (profile, paths[1], _STAMP),
        )
        connection.commit()

        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.source_path == paths[0]
    finally:
        connection.close()


def test_new_source_version_clears_old_attempts_and_restarts_attempts(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        source = _source(connection, profile_id=profile, name="clip", sha256=_SHA_A)
        _claim_and_qc(
            connection,
            profile_id=profile,
            source_path=source,
            source_sha256=_SHA_A,
            copy_index=1,
            claim_status=uniq.RETRY,
            qc_status=uniq_qc.RETRY,
            content_id_status="rejected",
        )
        connection.execute("UPDATE uniq_claims SET attempt = 2 WHERE profile_id = ?", (profile,))
        for attempt in (1, 2):
            uniq_qc.record_attempt(
                connection,
                profile_id=profile,
                source_path=source,
                copy_index=1,
                attempt=attempt,
                status="failed",
                reason="old version rejected",
                similarity_original=0.9,
                similarity_max_sibling=None,
                now=_NOW,
            )
        connection.execute(
            "UPDATE source_items SET sha256 = ?, use_count = 0 WHERE path = ?",
            (_SHA_B, source),
        )
        connection.commit()

        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.source_sha256 == _SHA_B
        assert claim.copy_index == 1
        assert claim.attempt == 1
        assert uniq_qc.list_attempts(connection, profile, source, 1) == []
    finally:
        connection.close()


def test_resumable_pages_past_more_than_scan_limit_exhausted_retry_claims(
    tmp_path: Path,
) -> None:
    connection = connect(_db(tmp_path))
    try:
        profile = "uniq/shorts_ru"
        shas = [hashlib.sha256(f"retry_{index}".encode()).hexdigest() for index in range(53)]
        paths = [
            _source(
                connection,
                profile_id=profile,
                name=f"clip_{index:02d}",
                sha256=shas[index],
            )
            for index in range(53)
        ]
        for index, path in enumerate(paths[:52]):
            key = f"retry_{index}"
            item = f"{key}_1.mp4"
            connection.execute(
                """
                INSERT INTO uniq_claims (
                    language, profile_id, source_path, copy_index, source_sha256,
                    attempt, status, item, run_id, owner, lease_until, journaled,
                    created_at, updated_at
                ) VALUES ('ru', ?, ?, 1, ?, 1, ?, ?, ?, 'owner',
                          '2099-01-01T00:00:00+00:00', 1, ?, ?)
                """,
                (
                    profile,
                    path,
                    shas[index],
                    uniq.RETRY,
                    item,
                    f"run-{key}",
                    _STAMP,
                    _STAMP,
                ),
            )
            _failed_claim(
                connection,
                profile_id=profile,
                source_path=path,
                source_sha256=shas[index],
                copy_index=2,
            )
        valid = paths[52]
        later = (_NOW + timedelta(hours=1)).isoformat()
        connection.execute(
            """
            INSERT INTO uniq_claims (
                language, profile_id, source_path, copy_index, source_sha256,
                attempt, status, item, run_id, owner, lease_until, journaled,
                created_at, updated_at
            ) VALUES ('ru', ?, ?, 1, ?, 1, ?, 'valid_1.mp4', 'run-valid',
                      'owner', '2099-01-01T00:00:00+00:00', 1, ?, ?)
            """,
            (profile, valid, shas[52], uniq.RETRY, later, later),
        )
        connection.commit()

        claim = _claim(connection, profile_id=profile, tmp_path=tmp_path)
        assert claim is not None
        assert claim.source_path == valid
        assert claim.copy_index == 1
        assert claim.attempt == 2
        closed = uniq.read_claim(connection, profile, paths[0], 1)
        assert closed is not None and closed.status == uniq.FAILED
        assert closed.error and "исчерпан" in closed.error
    finally:
        connection.close()
