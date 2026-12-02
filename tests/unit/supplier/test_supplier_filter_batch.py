"""Filter tick: leases, deadline and metadata retry."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import (
    make_metadata,
    make_runtime,
    make_supplier_settings,
    make_video,
)

from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import PermanentVideoError
from content_factory.schemas.supplier.results import BatchReport, FilterDecision
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_FOUND,
    STATUS_REJECTED,
    Video,
    VideoMetadata,
)
from content_factory.services.supplier.filter_batch import filter_batch
from content_factory.services.supplier.repository import Repository

_NOW = datetime.now(UTC)


def _repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "app_data" / "db" / "db.sqlite3")


def _probe(
    videos: tuple[Video, ...],
    *,
    error: Exception | None = None,
) -> Callable[[str], VideoMetadata]:
    metadata = {video.url: make_metadata(video) for video in videos}

    def probe(url: str) -> VideoMetadata:
        if error is not None:
            raise error
        return metadata[url]

    return probe


def _run(
    tmp_path: Path,
    *,
    probe: Callable[[str], VideoMetadata],
    deadline: float | None = None,
) -> BatchReport:
    return filter_batch(
        data_dir=tmp_path / "app_data",
        runtime=make_runtime(),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
        owner="filter-tick",
        probe=probe,
        deadline=deadline,
    )


def _row(repo: Repository, video_id: str) -> tuple[str, str | None, str | None]:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            "SELECT status, reject_reason, lease_owner FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["status"]), row["reject_reason"], row["lease_owner"]


def test_filter_batch_approves_claimed_found_rows(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = make_video("1", "alice")
    second = make_video("2", "bob")
    assert repo.add_found(first)
    assert repo.add_found(second)

    report = _run(tmp_path, probe=_probe((first, second)))

    assert report.taken == 2
    assert report.produced == 2
    assert report.failed == 0
    assert _row(repo, "1") == (STATUS_APPROVED, None, None)
    assert _row(repo, "2") == (STATUS_APPROVED, None, None)


def test_filter_batch_takes_at_most_filter_max_rows(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = make_video("1", "alice")
    second = make_video("2", "bob")
    assert repo.add_found(first)
    assert repo.add_found(second)
    runtime = make_runtime()
    runtime = replace(runtime, filter=replace(runtime.filter, max=1))

    report = filter_batch(
        data_dir=tmp_path / "app_data",
        runtime=runtime,
        supplier_settings=make_supplier_settings(),
        now=_NOW,
        owner="filter-tick",
        probe=_probe((first, second)),
    )

    assert report.taken == 1
    assert report.produced == 1
    rows = [_row(repo, "1"), _row(repo, "2")]
    assert sum(1 for status, _, _ in rows if status == STATUS_APPROVED) == 1
    assert sum(1 for status, _, _ in rows if status == STATUS_FOUND) == 1


def test_a_second_tick_does_not_take_a_leased_row(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "alice")
    assert repo.add_found(video)
    repo.claim(STATUS_FOUND, limit=1, owner="other-tick", now=_NOW, ttl=60)

    report = _run(tmp_path, probe=pytest.fail)  # type: ignore[arg-type]

    assert report.taken == 0
    assert _row(repo, "1") == (STATUS_FOUND, None, "other-tick")


def test_expired_deadline_releases_the_whole_batch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = make_video("1", "alice")
    second = make_video("2", "bob")
    assert repo.add_found(first)
    assert repo.add_found(second)

    report = _run(
        tmp_path,
        probe=pytest.fail,  # type: ignore[arg-type]
        deadline=time.monotonic() - 1,
    )

    assert report.taken == 2
    assert report.produced == 0
    assert report.skipped == 2
    assert _row(repo, "1") == (STATUS_FOUND, None, None)
    assert _row(repo, "2") == (STATUS_FOUND, None, None)

    retried = _run(tmp_path, probe=_probe((first, second)))

    assert retried.produced == 2


def test_network_error_keeps_the_row_found_for_the_next_tick(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "alice")
    assert repo.add_found(video)

    report = _run(tmp_path, probe=_probe((video,), error=SupplierError("network")))

    assert report.taken == 1
    assert report.produced == 0
    assert report.skipped == 1
    assert _row(repo, "1") == (STATUS_FOUND, None, None)

    retried = _run(tmp_path, probe=_probe((video,)))

    assert retried.produced == 1
    assert _row(repo, "1")[0] == STATUS_APPROVED


def test_permanent_video_error_rejects_the_row_as_broken_link(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "alice")
    assert repo.add_found(video)

    report = _run(tmp_path, probe=_probe((video,), error=PermanentVideoError("gone")))

    assert report.produced == 1
    assert report.failed == 0
    assert report.broken == 1
    assert report.code() == "done:1"
    assert _row(repo, "1")[:2] == (STATUS_REJECTED, "broken_link")


def test_empty_found_queue_leaves_approved_rows_to_the_download_gate(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "alice")
    assert repo.add_found(video)
    repo.save_decision(
        video,
        make_metadata(video, description="описание"),
        FilterDecision(True),
    )

    report = _run(tmp_path, probe=pytest.fail)  # type: ignore[arg-type]

    assert report.taken == 0
    assert report.produced == 0
    assert _row(repo, "1") == (STATUS_APPROVED, None, None)
