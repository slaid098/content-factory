from __future__ import annotations

import json
from pathlib import Path

from tests.unit.supplier.supplier_helpers import make_metadata, make_video

from content_factory.db.connection import connect
from content_factory.schemas.supplier.results import FilterDecision
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_REJECTED,
    DownloadedVideo,
    Video,
)
from content_factory.services.supplier.repository import Repository


def _repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "app_data" / "db" / "db.sqlite3")


def _approved(
    repo: Repository,
    *,
    video_id: str = "1",
    author: str = "author",
    description: str = "описание",
    duration: int | None = 10,
) -> Video:
    video = make_video(video_id, author)
    assert repo.add_found(video)
    repo.save_decision(
        video,
        make_metadata(video, description=description, duration=duration),
        FilterDecision(True),
    )
    return video


def _download(repo: Repository, video: Video) -> None:
    repo.save_download(
        DownloadedVideo(
            video=video,
            path=str(repo.db_path.parent.parent / "content" / f"{video.video_id}.mp4"),
            sha256=f"sha-{video.video_id}",
            size=5,
        )
    )


def _row(repo: Repository, video_id: str) -> dict[str, object]:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            "SELECT status, reject_reason FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return {"status": row["status"], "reject_reason": row["reject_reason"]}


def _downloads(repo: Repository) -> int:
    connection = connect(repo.db_path)
    try:
        row = connection.execute("SELECT COUNT(*) AS count FROM downloads").fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["count"])


def _description(repo: Repository, video_id: str) -> str:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            "SELECT description FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["description"])


def test_list_videos_reads_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _approved(repo, description="описание из страницы")

    videos = repo.list_videos(STATUS_APPROVED, language="ru")

    assert [video.description for video in videos] == ["описание из страницы"]


def test_video_duration_returns_the_stored_value(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _approved(repo, duration=42)

    assert repo.video_duration("1") == 42


def test_video_duration_is_none_when_unknown(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _approved(repo, duration=None)

    assert repo.video_duration("1") is None
    assert repo.video_duration("missing") is None


def test_remove_download_deletes_the_row_and_rejects_the_video(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo)
    _download(repo, video)
    assert repo.downloaded_count("ru") == 1
    assert _downloads(repo) == 1

    repo.remove_download("1", "frame_children")

    assert _downloads(repo) == 0
    assert repo.downloaded_count("ru") == 0
    assert _row(repo, "1") == {
        "status": STATUS_REJECTED,
        "reject_reason": "frame_children",
    }


def test_remove_download_keeps_the_video_hash_free(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo)
    _download(repo, video)

    repo.remove_download("1", "frame_check_unavailable")

    assert repo.has_sha256("sha-1") is False
    assert _row(repo, "1")["status"] == STATUS_REJECTED


def test_save_download_marks_the_video_downloaded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo)

    _download(repo, video)

    assert _row(repo, "1")["status"] == STATUS_DOWNLOADED
    assert repo.list_videos(STATUS_DOWNLOADED)[0].description == "описание"


def test_approved_decision_keeps_the_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    _approved(repo, description="описание")

    assert _description(repo, "1") == "описание"


def test_rejected_decision_clears_the_description_immediately(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "author")
    assert repo.add_found(video)

    repo.save_decision(
        video,
        make_metadata(video, description="ненужное описание"),
        FilterDecision(False, "views"),
    )

    assert _description(repo, "1") == ""
    assert _row(repo, "1") == {"status": STATUS_REJECTED, "reject_reason": "views"}


def test_save_rejection_clears_the_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo, description="описание")

    repo.save_rejection(video, "frame_children")

    assert _description(repo, "1") == ""
    assert _row(repo, "1")["status"] == STATUS_REJECTED


def test_save_failure_clears_the_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo, description="описание")

    repo.save_failure(video, "download_failed")

    assert _description(repo, "1") == ""
    assert _row(repo, "1")["status"] == STATUS_FAILED


def test_remove_download_rejection_clears_the_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo, description="описание")
    _download(repo, video)

    repo.remove_download("1", "frame_children")

    assert _description(repo, "1") == ""


def test_remove_download_requeue_keeps_the_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo, description="описание")
    _download(repo, video)

    repo.remove_download("1", None, status=STATUS_APPROVED)

    assert _description(repo, "1") == "описание"
    assert _row(repo, "1")["status"] == STATUS_APPROVED


def test_author_rejection_clears_the_sibling_description(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _approved(repo, video_id="1", author="alice", description="первое")
    _approved(repo, video_id="2", author="alice", description="второе")

    _download(repo, first)

    assert _row(repo, "2")["status"] == STATUS_REJECTED
    assert _description(repo, "2") == ""


def _manifest(repo: Repository, path: str) -> dict[str, object]:
    connection = connect(repo.db_path)
    try:
        row = connection.execute(
            """
            SELECT content_id, asset_sha256, profile_id, profile_type, method, theme,
                   language, content_type, origin, created_at, expires_at, data
            FROM content_manifest WHERE path = ?
            """,
            (path,),
        ).fetchone()
        assert row is not None
        return {
            "content_id": str(row["content_id"]),
            "asset_sha256": str(row["asset_sha256"]),
            "profile_id": row["profile_id"],
            "profile_type": row["profile_type"],
            "method": row["method"],
            "theme": str(row["theme"]),
            "language": str(row["language"]),
            "content_type": str(row["content_type"]),
            "origin": str(row["origin"]),
            "created_at": str(row["created_at"]),
            "expires_at": str(row["expires_at"]),
            "data": json.loads(str(row["data"])),
        }
    finally:
        connection.close()


def test_save_download_writes_the_general_manifest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo)

    _download(repo, video)

    manifest = _manifest(repo, "content/1.mp4")
    assert manifest["asset_sha256"] == "sha-1"
    assert manifest["profile_id"] is None
    assert manifest["profile_type"] is None
    assert manifest["method"] is None
    assert manifest["theme"] == "general"
    assert manifest["language"] == "ru"
    assert manifest["content_type"] == "video"
    assert manifest["origin"] == "general"
    assert manifest["data"] == {
        "video_id": "1",
        "url": "https://www.tiktok.com/@author/video/1",
        "author": "author",
        "query": "query",
        "is_aigc": False,
        "download_sha256": "sha-1",
    }


def test_save_download_marks_aigc_from_the_video_row(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = make_video("1", "author")
    assert repo.add_found(video)
    repo.save_decision(
        video,
        make_metadata(video, is_aigc=True),
        FilterDecision(True),
    )

    _download(repo, video)

    assert _manifest(repo, "content/1.mp4")["data"]["is_aigc"] is True


def test_repeated_save_download_keeps_the_manifest_identity(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    video = _approved(repo)
    item = DownloadedVideo(
        video=video,
        path=str(repo.db_path.parent.parent / "content" / f"{video.video_id}.mp4"),
        sha256=f"sha-{video.video_id}",
        size=5,
    )

    repo.save_download(item)
    first = _manifest(repo, "content/1.mp4")
    repo.save_download(item)
    second = _manifest(repo, "content/1.mp4")

    assert _downloads(repo) == 1
    assert second["content_id"] == first["content_id"]
    assert second["created_at"] == first["created_at"]
