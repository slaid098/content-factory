from __future__ import annotations

import io
import json
import os
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.delivery_helpers import (
    REQUEST_ID,
    REQUEST_ID_TEXT,
    add_downloaded_video,
    add_title,
    touch_mp4,
    touch_photo,
)
from tests.unit.common.profile_helpers import (
    add_profile,
    add_profile_video,
    make_programmatic_profile,
    seed_catalog,
)

from content_factory.api.app import create_app
from content_factory.constants import ARCHIVE_DIR, CONFIG_DIR, CONTENT_DIR
from content_factory.db.connection import connect
from content_factory.db.manifest import (
    ORIGIN_GENERATION,
    ORIGIN_UNIQUEIZATION,
    ContentManifest,
    ensure_asset,
)
from content_factory.exceptions import DeliveryError
from content_factory.schemas.content.delivery import DeliveryJobInfo
from content_factory.services.delivery.scheduler import (
    ARCHIVE_CLEANUP_JOB_ID,
    create_cleanup_scheduler,
)
from content_factory.services.delivery.service import cleanup_expired_archives
from content_factory.services.delivery.sidecars import save_job

_TOKEN = "delivery-secret"
_MOMENT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the app at a temporary data directory and configure a token."""
    monkeypatch.delenv("CONTENT_FACTORY_DATA_DIR", raising=False)
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN", raising=False)
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_RETENTION_HOURS", raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", _TOKEN)
    return tmp_path


@pytest.fixture(autouse=True)
def _general_languages(data_dir: Path) -> None:
    """Stock and topics read the language catalog from the database."""
    seed_catalog(
        data_dir,
        themes=(),
        languages=("ru", "en"),
        targets={"ru": 150, "en": 100},
    )


def _client() -> TestClient:
    return TestClient(create_app())


def _asset_id(data_dir: Path, path: str) -> str:
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        row = connection.execute(
            "SELECT asset_id FROM content_manifest WHERE path = ?",
            (path,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["asset_id"])


def _headers(token: str | None = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token is not None else {}


def _get(
    client: TestClient,
    path: str,
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.get(path, headers=_headers(token))


def _touch_archive(
    data_dir: Path,
    request_id: UUID,
    data: bytes,
    created_at: datetime,
    *,
    language: str = "ru",
) -> Path:
    path = data_dir / ARCHIVE_DIR / language / f"{request_id}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (created_at.timestamp(), created_at.timestamp()))
    return path


def _seed_asset(
    data_dir: Path,
    path: str,
    *,
    origin: str = ORIGIN_GENERATION,
    data: dict[str, object] | None = None,
    created_at: str | None = None,
    asset_sha256: str = "a" * 64,
) -> ContentManifest:
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        manifest = ensure_asset(
            connection,
            path,
            asset_sha256=asset_sha256,
            profile_id="dating/profile_2",
            profile_type="shorts",
            method="generation",
            theme="dating",
            language="ru",
            content_type="video",
            origin=origin,
            data=data,
            created_at=created_at,
        )
        connection.commit()
        return manifest
    finally:
        connection.close()


def _body(*, language: str | None = "ru", **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "count": 1,
        "request_id": REQUEST_ID_TEXT,
    }
    if language is not None:
        body["language"] = language
    body.update(overrides)
    return body


def _write_config(data_dir: Path, text: str) -> None:
    path = data_dir / CONFIG_DIR / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _sidecar(
    data_dir: Path,
    *,
    status: str,
    url: str | None = None,
    size: int = 10,
    files: int = 1,
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> DeliveryJobInfo:
    moment = created_at or datetime.now(UTC)
    job = DeliveryJobInfo(
        request_id=REQUEST_ID,
        language="ru",
        status=status,  # type: ignore[arg-type]
        created_at=moment,
        expires_at=expires_at or moment + timedelta(hours=24),
        size=size,
        files=files,
        url=url,
    )
    save_job(data_dir, job)
    return job


def _post(
    client: TestClient,
    *,
    token: str | None = _TOKEN,
    **overrides: object,
) -> httpx.Response:
    return client.post(
        "/api/v1/content/deliveries",
        json=_body(**overrides),
        headers=_headers(token),
    )


def _wait_job(
    client: TestClient,
    language: str,
    status: str,
    *,
    timeout: float = 10.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = _get(
            client,
            f"/api/v1/content/deliveries/{language}/{REQUEST_ID}",
        )
        assert response.status_code == 200
        body = response.json()
        if body["status"] == status:
            return body
        assert body["status"] == "building", body
        time.sleep(0.01)
    raise AssertionError(f"delivery did not reach {status}")


def test_delivery_without_configured_token_returns_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _post(_client())

    assert response.status_code == 503
    assert _TOKEN not in response.text


def test_delivery_without_authorization_returns_401(data_dir: Path) -> None:
    response = _post(_client(), token=None)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_delivery_with_wrong_token_returns_401(data_dir: Path) -> None:
    response = _post(_client(), token="wrong")

    assert response.status_code == 401


def test_delivery_with_wrong_scheme_returns_401(data_dir: Path) -> None:
    response = _client().post(
        "/api/v1/content/deliveries",
        json=_body(),
        headers={"Authorization": f"Basic {_TOKEN}"},
    )

    assert response.status_code == 401


def test_delivery_with_empty_bearer_returns_401(data_dir: Path) -> None:
    response = _client().post(
        "/api/v1/content/deliveries",
        json=_body(),
        headers={"Authorization": "Bearer   "},
    )

    assert response.status_code == 401


def test_delivery_returns_204_without_mp4(data_dir: Path) -> None:
    response = _post(_client())

    assert response.status_code == 204
    assert response.content == b""


def test_delivery_returns_204_when_mp4_untitled(data_dir: Path) -> None:
    source = touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))

    response = _post(_client())

    assert response.status_code == 204
    assert response.content == b""
    assert source.is_file()
    assert not (data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip").exists()


def test_delivery_returns_zip_after_title_is_added_to_untitled_stock(data_dir: Path) -> None:
    sha256 = "a" * 64
    title = "  Вечернее название  "
    source = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{sha256}.mp4", b"video")
    client = _client()

    first = _post(client)

    assert first.status_code == 204
    assert source.is_file()

    add_title(data_dir / "db" / "db.sqlite3", sha256, title)
    second = _post(client)

    assert second.status_code == 200
    assert second.headers["Content-Type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(second.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/ru/{sha256}.mp4"),
            "title": title,
            "hashtags": [],
        }
    assert not source.exists()


def test_delivery_returns_zip_with_stored_title_and_removes_stock(data_dir: Path) -> None:
    first_hash = "a" * 64
    second_hash = "b" * 64
    first = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{first_hash}.mp4", b"first")
    second = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{second_hash}.mp4", b"second")
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Название из titles")

    response = _post(_client())

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/zip"
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="delivery-{REQUEST_ID}.zip"'
    )
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/ru/{first_hash}.mp4"),
            "title": "Название из titles",
            "hashtags": [],
        }
    assert not first.exists()
    assert second.is_file()
    archive_path = data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip"
    assert archive_path.is_file()

    stock = _client().get("/api/v1/stock").json()
    assert stock["languages"] == [
        {
            "language": "en",
            "label": "Английский",
            "stock": 0,
            "target": 100,
            "deficit": 100,
            "titled": 0,
            "untitled": 0,
            "video_bytes": 0,
        },
        {
            "language": "ru",
            "label": "Русский",
            "stock": 1,
            "target": 150,
            "deficit": 149,
            "titled": 0,
            "untitled": 1,
            "video_bytes": 6,
        },
    ]


def test_delivery_finds_recipe_output_published_by_cube(data_dir: Path) -> None:
    from content_factory.schemas.cubes.contract import (
        CubeContext,
        CubeItem,
        CubeOutcomeStatus,
    )
    from content_factory.services.cubes import PublishCube

    work = data_dir / "work"
    work.mkdir()
    media = work / "recipe-clip.mp4"
    media.write_bytes(b"recipe video")
    sidecar = work / "recipe-clip.json"
    sidecar.write_text(
        json.dumps(
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    context = CubeContext(data_dir=data_dir, work_dir=work)
    outcome = (
        PublishCube()
        .run(
            [CubeItem(key="a", inputs={"media": media, "sidecar": sidecar})],
            {"type": "video", "niche": "general", "language": "ru"},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.OK

    response = _post(_client())

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"recipe video"
        payload = json.loads(archive.read("001.json"))
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        rows = connection.execute("SELECT * FROM content_manifest").fetchall()
        titles = connection.execute("SELECT * FROM titles").fetchall()
    finally:
        connection.close()
    assert len(rows) == 1
    assert rows[0]["origin"] == ORIGIN_GENERATION
    assert "legacy" not in json.loads(rows[0]["data"])
    assert rows[0]["path"] == "content/general/ru/recipe-clip.mp4"
    assert payload["asset_id"] == rows[0]["asset_id"]
    assert payload["title"] == "Красивый вечерний закат над морем"
    assert len(titles) == 1


def test_delivery_finds_recipe_output_published_with_canonical_profile(data_dir: Path) -> None:
    from content_factory.db.stock import count_ready
    from content_factory.schemas.content.delivery import ContentType
    from content_factory.schemas.cubes.contract import (
        CubeContext,
        CubeItem,
        CubeOutcomeStatus,
    )
    from content_factory.services.cubes import PublishCube
    from content_factory.services.profiles.registry import get_profile

    make_programmatic_profile(
        data_dir,
        "dating",
        "profile_1",
        profile_type="posts",
        width=1080,
        height=1350,
    )
    work = data_dir / "work"
    work.mkdir()
    media = work / "recipe-post.jpg"
    media.write_bytes(b"recipe photo")
    sidecar = work / "recipe-post.json"
    sidecar.write_text(
        json.dumps({"type": "photo", "language": "ru", "text": "Текст поста"}),
        encoding="utf-8",
    )
    context = CubeContext(data_dir=data_dir, work_dir=work)
    outcome = (
        PublishCube()
        .run(
            [CubeItem(key="a", inputs={"media": media, "sidecar": sidecar})],
            {
                "type": "photo",
                "niche": "dating",
                "language": "ru",
                "profile_id": "profile_1",
            },
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.OK
    profile = get_profile(data_dir, "profile_1")
    assert profile.id == "dating/profile_1"
    db_path = data_dir / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        assert (
            count_ready(
                connection,
                db_path,
                profile.id,
                needs_title=False,
                content_type=ContentType.PHOTO,
            )
            == 1
        )
        manifest = connection.execute("SELECT * FROM content_manifest").fetchone()
        stock = connection.execute("SELECT * FROM stock_items").fetchone()
    finally:
        connection.close()
    assert manifest["profile_id"] == "dating/profile_1"
    assert manifest["profile_type"] == "posts"
    assert manifest["method"] == "programmatic"
    assert stock["profile_id"] == "dating/profile_1"
    data = json.loads(manifest["data"])
    assert data["file"] == "recipe-post.jpg"
    assert data["width"] == 1080
    assert data["height"] == 1350
    assert "sidecar_sha256" in data

    response = _post(_client(), profile="dating/profile_1", type="photo")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.jpg", "001.json"]
        assert archive.read("001.jpg") == b"recipe photo"
        payload = json.loads(archive.read("001.json"))
    assert payload["asset_id"] == manifest["asset_id"]
    assert payload["text"] == "Текст поста"


def test_stock_reports_general_videos_separately(data_dir: Path) -> None:
    seed_catalog(
        data_dir,
        themes=(),
        languages=("ru", "en"),
        targets={"ru": 10, "en": 5},
    )
    _write_config(
        data_dir,
        """
languages:
  ru:
    enabled: true
    stock_target: 10
  en:
    enabled: true
    stock_target: 5
""",
    )
    add_profile(data_dir)
    add_profile_video(data_dir, filename="dating_profile_1_run_001.mp4")
    touch_mp4(data_dir / CONTENT_DIR / "general" / "ru" / "a.mp4")
    touch_mp4(data_dir / CONTENT_DIR / "general" / "ru" / "b.mp4")
    touch_photo(data_dir / CONTENT_DIR / "general" / "ru" / "post.jpg", text="Текст поста")

    body = _client().get("/api/v1/stock").json()

    assert body["general"] == [
        {"language": "en", "label": "Английский", "stock": 0, "target": 5},
        {"language": "ru", "label": "Русский", "stock": 2, "target": 10},
    ]
    assert [row["language"] for row in body["general"]] == [
        row["language"] for row in body["languages"]
    ]
    assert [(row["language"], row["stock"], row["target"]) for row in body["languages"]] == [
        ("en", 0, 5),
        ("ru", 3, 10),
    ]


def test_delivery_is_idempotent_by_request_id(data_dir: Path) -> None:
    directory = data_dir / CONTENT_DIR / "ru"
    touch_mp4(directory / "a.mp4", b"old")
    add_title(data_dir / "db" / "db.sqlite3", "a", "Старое название")
    client = _client()
    first = _post(client)
    assert first.status_code == 200
    touch_mp4(directory / "0.mp4", b"new")
    add_title(data_dir / "db" / "db.sqlite3", "0", "Новое название")

    second = _post(client)

    assert second.status_code == 200
    assert second.content == first.content
    assert (directory / "0.mp4").is_file()
    assert not (directory / "a.mp4").exists()


def test_delivery_uses_canonical_request_id_in_filename(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / "a.mp4")
    add_title(data_dir / "db" / "db.sqlite3", "a", "Название канонического id")
    uppercase = str(REQUEST_ID).upper()

    response = _post(_client(), request_id=uppercase)

    assert response.status_code == 200
    assert (data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip").is_file()
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="delivery-{REQUEST_ID}.zip"'
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"language": "ru/"},
        {"language": "RU"},
        {"language": "r"},
        {"language": "ru-RU"},
        {"count": 0},
        {"count": 301},
        {"request_id": "not-a-uuid"},
        {"query": ""},
        {"query": "x" * 201},
    ],
)
def test_delivery_rejects_invalid_body(data_dir: Path, overrides: dict[str, object]) -> None:
    response = _post(_client(), **overrides)

    assert response.status_code == 422


def test_delivery_returns_500_when_archive_cannot_be_built(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / "a.mp4")

    def _fail(*args: object, **kwargs: object) -> None:
        raise DeliveryError("boom")

    monkeypatch.setattr("content_factory.api.v1.routes.content.deliver", _fail)

    response = _post(_client())

    assert response.status_code == 500


def test_delivery_rejects_count_above_default_max_count(data_dir: Path) -> None:
    response = _post(_client(), count=101)

    assert response.status_code == 422


def test_delivery_accepts_count_300_with_configured_limit(data_dir: Path) -> None:
    _write_config(data_dir, "delivery:\n  max_count: 300\n")

    response = _post(_client(), count=300)

    assert response.status_code == 204


def test_delivery_rejects_count_above_configured_limit(data_dir: Path) -> None:
    _write_config(data_dir, "delivery:\n  max_count: 5\n")

    response = _post(_client(), count=6)

    assert response.status_code == 422


def test_delivery_link_without_configured_token_returns_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _client().post("/api/v1/content/deliveries/link", json=_body())

    assert response.status_code == 503


def test_delivery_link_without_authorization_returns_401(data_dir: Path) -> None:
    response = _client().post("/api/v1/content/deliveries/link", json=_body())

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_delivery_link_rejects_count_above_limit(data_dir: Path) -> None:
    response = _client().post(
        "/api/v1/content/deliveries/link",
        json=_body(count=101),
        headers=_headers(),
    )

    assert response.status_code == 422


def test_cleanup_scheduler_contract(tmp_path: Path) -> None:
    scheduler = create_cleanup_scheduler(tmp_path, 24)

    job = scheduler.get_job(ARCHIVE_CLEANUP_JOB_ID)

    assert job is not None
    assert job.func is cleanup_expired_archives
    assert job.args == (tmp_path, 24)
    assert job.max_instances == 1
    assert job.coalesce is True
    assert str(job.trigger) == "cron[minute='0']"


def test_lifespan_runs_startup_cleanup(data_dir: Path) -> None:
    directory = data_dir / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    expired = directory / "expired.zip"
    fresh = directory / "fresh.zip"
    expired.write_bytes(b"expired")
    fresh.write_bytes(b"fresh")
    stale = (_MOMENT - timedelta(hours=25)).timestamp()
    os.utime(expired, (stale, stale))

    with TestClient(create_app()) as client:
        assert not expired.exists()
        assert fresh.is_file()
        assert _post(client).status_code == 204


_CONTENT_READ_ROUTES = [
    "/api/v1/content/topics?language=ru",
    "/api/v1/content/archives",
    f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
    f"/api/v1/content/deliveries/ru/{REQUEST_ID}",
    "/api/v1/content/assets/11111111-1111-4111-8111-111111111111",
]


@pytest.mark.parametrize("path", _CONTENT_READ_ROUTES)
def test_content_read_routes_require_token(data_dir: Path, path: str) -> None:
    response = _get(_client(), path, token=None)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("path", _CONTENT_READ_ROUTES)
def test_content_read_routes_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _get(_client(), path)

    assert response.status_code == 503


def test_content_asset_returns_the_manifest_and_generation_data(data_dir: Path) -> None:
    manifest = _seed_asset(
        data_dir,
        "content/dating/ru/scene.mp4",
        data={
            "file": "scene.mp4",
            "run_id": "run-1",
            "scene_prompt": "expanded scene",
            "attempt": 2,
            "attempt_seed": 4242,
            "negative_prompt": "blurry",
        },
    )

    response = _get(_client(), f"/api/v1/content/assets/{manifest.asset_id}")

    assert response.status_code == 200
    assert response.json() == {
        "asset_id": manifest.asset_id,
        "path": manifest.path,
        "asset_sha256": manifest.asset_sha256,
        "profile_id": manifest.profile_id,
        "profile_type": manifest.profile_type,
        "method": manifest.method,
        "theme": manifest.theme,
        "language": manifest.language,
        "content_type": manifest.content_type,
        "origin": manifest.origin,
        "created_at": manifest.created_at,
        "expires_at": manifest.expires_at,
        "data": dict(manifest.data),
    }


def test_content_asset_uniq_returns_the_source_generation_data(data_dir: Path) -> None:
    source = _seed_asset(
        data_dir,
        "content/dating/ru/source.mp4",
        data={"file": "source.mp4", "scene_prompt": "source scene", "attempt_seed": 7},
    )
    uniq = _seed_asset(
        data_dir,
        "content/dating/ru/uniq.mp4",
        origin=ORIGIN_UNIQUEIZATION,
        data={"copy_id": "c" * 64, "source_asset_id": source.asset_id},
    )

    response = _get(_client(), f"/api/v1/content/assets/{uniq.asset_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["data"] == {"copy_id": "c" * 64, "source_asset_id": source.asset_id}
    assert body["generation"] == dict(source.data)


@pytest.mark.parametrize("source_kind", ["missing", "expired"])
def test_content_asset_uniq_omits_generation_when_the_source_is_unavailable(
    data_dir: Path,
    source_kind: str,
) -> None:
    if source_kind == "missing":
        source_id = str(uuid4())
    else:
        expired = _seed_asset(
            data_dir,
            "content/dating/ru/old-source.mp4",
            created_at=(datetime.now(UTC) - timedelta(days=181)).isoformat(),
        )
        source_id = expired.asset_id
    uniq = _seed_asset(
        data_dir,
        "content/dating/ru/uniq.mp4",
        origin=ORIGIN_UNIQUEIZATION,
        data={"copy_id": "c" * 64, "source_asset_id": source_id},
    )

    response = _get(_client(), f"/api/v1/content/assets/{uniq.asset_id}")

    assert response.status_code == 200
    assert "generation" not in response.json()


def test_content_asset_missing_or_expired_returns_404(data_dir: Path) -> None:
    expired = _seed_asset(
        data_dir,
        "content/dating/ru/expired.mp4",
        created_at=(datetime.now(UTC) - timedelta(days=181)).isoformat(),
    )

    assert _get(_client(), f"/api/v1/content/assets/{uuid4()}").status_code == 404
    assert _get(_client(), f"/api/v1/content/assets/{expired.asset_id}").status_code == 404


@pytest.mark.parametrize("asset_id", ["not-a-uuid", "123", "urn:uuid:bad"])
def test_content_asset_rejects_invalid_uuid(data_dir: Path, asset_id: str) -> None:
    response = _get(_client(), f"/api/v1/content/assets/{asset_id}")

    assert response.status_code == 422


def test_content_asset_with_wrong_token_returns_401(data_dir: Path) -> None:
    response = _get(
        _client(),
        f"/api/v1/content/assets/{uuid4()}",
        token="wrong",
    )

    assert response.status_code == 401


def test_topics_returns_stock_breakdown(data_dir: Path) -> None:
    db_path = data_dir / "db" / "db.sqlite3"
    directory = data_dir / CONTENT_DIR / "ru"
    first_hash = "a" * 64
    second_hash = "b" * 64
    other_hash = "c" * 64
    touch_mp4(directory / f"{first_hash}.mp4")
    touch_mp4(directory / f"{second_hash}.mp4")
    touch_mp4(directory / f"{other_hash}.mp4")
    add_downloaded_video(db_path, first_hash, "Первое", query="курятник")
    add_downloaded_video(db_path, second_hash, "Второе", query="курятник")
    add_downloaded_video(db_path, other_hash, "Третье", query="заправка")
    touch_mp4(directory / ("d" * 64 + ".mp4"))

    response = _get(_client(), "/api/v1/content/topics?language=ru")

    assert response.status_code == 200
    assert response.json() == {
        "language": "ru",
        "topics": [
            {"query": "заправка", "count": 1},
            {"query": "курятник", "count": 2},
        ],
        "unclassified": 1,
    }


def test_topics_counts_only_general_videos(data_dir: Path) -> None:
    db_path = data_dir / "db" / "db.sqlite3"
    general_hash = "a" * 64
    touch_mp4(data_dir / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4")
    touch_mp4(data_dir / CONTENT_DIR / "general" / "ru" / ("b" * 64 + ".mp4"))
    add_downloaded_video(db_path, general_hash, "Первое", query="курятник")
    add_profile(data_dir)
    add_profile_video(data_dir, filename="dating_profile_1_run_001.mp4")
    add_downloaded_video(
        db_path,
        "dating_profile_1_run_001",
        "Профильное",
        query="заправка",
    )
    touch_photo(data_dir / CONTENT_DIR / "general" / "ru" / "post.jpg", text="Текст поста")

    response = _get(_client(), "/api/v1/content/topics?language=ru")

    assert response.status_code == 200
    assert response.json() == {
        "language": "ru",
        "topics": [{"query": "курятник", "count": 1}],
        "unclassified": 1,
    }


def test_topics_without_stock_returns_empty_breakdown(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/topics?language=en")

    assert response.status_code == 200
    assert response.json() == {"language": "en", "topics": [], "unclassified": 0}


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/content/topics?language=RU",
        "/api/v1/content/topics?language=r",
        "/api/v1/content/topics?language=ru-RU",
        "/api/v1/content/topics?language=ru%2F..",
        "/api/v1/content/archives/RU/" + REQUEST_ID_TEXT + ".zip",
        "/api/v1/content/archives/ru/not-a-uuid.zip",
    ],
)
def test_content_read_routes_reject_invalid_path_values(
    data_dir: Path,
    path: str,
) -> None:
    response = _get(_client(), path)

    assert response.status_code == 422


def test_archive_download_path_traversal_returns_404(data_dir: Path) -> None:
    response = _get(
        _client(),
        "/api/v1/content/archives/ru/%2E%2E%2F%2E%2E%2Fdb%2Fdb.sqlite3.zip",
    )

    assert response.status_code in {404, 422}
    assert response.status_code != 200


def test_delivery_with_query_returns_only_matching_file(data_dir: Path) -> None:
    first_hash = "a" * 64
    second_hash = "b" * 64
    first = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{first_hash}.mp4", b"first")
    second = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{second_hash}.mp4", b"second")
    add_downloaded_video(
        data_dir / "db" / "db.sqlite3",
        first_hash,
        "Первое",
        query="курятник",
    )
    add_downloaded_video(
        data_dir / "db" / "db.sqlite3",
        second_hash,
        "Второе",
        query="заправка",
    )
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Первое название")
    add_title(data_dir / "db" / "db.sqlite3", second_hash, "Второе название")

    response = _post(_client(), query="курятник")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/ru/{first_hash}.mp4"),
            "title": "Первое название",
            "hashtags": [],
        }
    assert not first.exists()
    assert second.is_file()


def test_delivery_with_query_without_matches_returns_204(data_dir: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(data_dir / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_downloaded_video(
        data_dir / "db" / "db.sqlite3",
        sha256,
        "Описание",
        query="заправка",
    )
    add_title(data_dir / "db" / "db.sqlite3", sha256, "Название другой темы")

    response = _post(_client(), query="курятник")

    assert response.status_code == 204
    assert source.is_file()


def test_delivery_with_query_and_broken_database_returns_204(data_dir: Path) -> None:
    source = touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    db_path = data_dir / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"not a database")

    response = _post(_client(), query="курятник")

    assert response.status_code == 204
    assert source.is_file()


def test_archives_lists_created_archive_with_expiry(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Название архива")
    assert _post(_client()).status_code == 200
    archive_path = data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip"

    response = _get(_client(), "/api/v1/content/archives")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    item = body[0]
    assert item["language"] == "ru"
    assert item["request_id"] == REQUEST_ID_TEXT
    assert item["type"] is None
    assert item["size"] == archive_path.stat().st_size
    created_at = datetime.fromisoformat(item["created_at"])
    expires_at = datetime.fromisoformat(item["expires_at"])
    assert expires_at - created_at == timedelta(hours=24)


def test_archives_hides_expired_archive(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Название архива")
    assert _post(_client()).status_code == 200
    expired_id = UUID(int=2)
    expired = _touch_archive(
        data_dir,
        expired_id,
        b"expired",
        datetime.now(UTC) - timedelta(hours=25),
    )

    response = _get(_client(), "/api/v1/content/archives")

    assert response.status_code == 200
    assert [item["request_id"] for item in response.json()] == [REQUEST_ID_TEXT]
    assert expired.is_file()


def test_archives_without_directory_returns_empty_list(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/archives")

    assert response.status_code == 200
    assert response.json() == []


def test_archives_lists_remote_sidecar_without_zip(data_dir: Path) -> None:
    url = "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    _sidecar(data_dir, status="ready", url=url, size=303, files=2)

    response = _get(_client(), "/api/v1/content/archives")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["request_id"] == REQUEST_ID_TEXT
    assert body[0]["storage"] == "remote"
    assert body[0]["url"] == url
    assert body[0]["size"] == 303
    assert body[0]["files"] == 2
    assert body[0]["type"] is None
    assert _TOKEN not in response.text


def test_archives_carries_photo_type_from_job_sidecar(data_dir: Path) -> None:
    moment = datetime.now(UTC)
    _touch_archive(data_dir, REQUEST_ID, b"zip", moment)
    save_job(
        data_dir,
        DeliveryJobInfo(
            request_id=REQUEST_ID,
            language="ru",
            status="ready_local",
            created_at=moment,
            expires_at=moment + timedelta(hours=24),
            size=10,
            files=1,
            url=None,
            profile="dating/profile_1",
            type="photo",
        ),
    )

    body = _get(_client(), "/api/v1/content/archives").json()

    assert body[0]["type"] == "photo"
    assert body[0]["profile"] == "dating/profile_1"
    assert datetime.fromisoformat(body[0]["expires_at"]) > moment


def test_archives_lists_legacy_local_archive_as_local(data_dir: Path) -> None:
    _touch_archive(data_dir, REQUEST_ID, b"zip", datetime.now(UTC))

    body = _get(_client(), "/api/v1/content/archives").json()

    assert body[0]["storage"] == "local"
    assert body[0]["url"] is None
    assert body[0]["files"] is None
    assert body[0]["type"] is None


def test_download_remote_archive_redirects_to_filebin(data_dir: Path) -> None:
    url = "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    _sidecar(data_dir, status="ready", url=url, size=303, files=2)

    response = _client().get(
        f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
        headers=_headers(),
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url


def test_download_ready_local_archive_without_zip_returns_404(data_dir: Path) -> None:
    _sidecar(data_dir, status="ready_local", url=None, size=10, files=1)

    response = _get(
        _client(),
        f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
    )

    assert response.status_code == 404


def test_archives_lists_same_request_id_in_two_languages(data_dir: Path) -> None:
    now = datetime.now(UTC)
    _touch_archive(data_dir, REQUEST_ID, b"ru", now, language="ru")
    _touch_archive(data_dir, REQUEST_ID, b"en", now, language="en")

    response = _get(_client(), "/api/v1/content/archives")

    assert response.status_code == 200
    body = response.json()
    assert {item["language"] for item in body} == {"en", "ru"}
    assert {item["request_id"] for item in body} == {REQUEST_ID_TEXT}


def test_download_archive_returns_same_bytes(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"), b"video")
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Название архива")
    assert _post(_client()).status_code == 200
    archive_path = data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip"
    stored = archive_path.read_bytes()

    response = _get(
        _client(),
        f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
    )

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/zip"
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="delivery-{REQUEST_ID}.zip"'
    )
    assert response.content == stored
    assert archive_path.is_file()


def test_download_archive_after_expiry_returns_404(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Название архива")
    assert _post(_client()).status_code == 200
    archive_path = data_dir / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.zip"
    stale = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(archive_path, (stale, stale))

    response = _get(
        _client(),
        f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
    )

    assert response.status_code == 404


def test_download_missing_archive_returns_404(data_dir: Path) -> None:
    response = _get(
        _client(),
        f"/api/v1/content/archives/ru/{REQUEST_ID}.zip",
    )

    assert response.status_code == 404


def test_download_archive_with_uppercase_request_id_uses_canonical_name(
    data_dir: Path,
) -> None:
    now = datetime.now(UTC)
    _touch_archive(data_dir, REQUEST_ID, b"zip", now)

    response = _get(
        _client(),
        f"/api/v1/content/archives/ru/{REQUEST_ID_TEXT.upper()}.zip",
    )

    assert response.status_code == 200
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="delivery-{REQUEST_ID}.zip"'
    )


def test_general_delivery_rejects_missing_language(data_dir: Path) -> None:
    response = _post(_client(), language=None)

    assert response.status_code == 422


def test_general_profile_alias_rejects_missing_language(data_dir: Path) -> None:
    response = _post(_client(), profile="general", language=None)

    assert response.status_code == 422
    assert not (data_dir / ARCHIVE_DIR).exists()


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/content/deliveries",
        "/api/v1/content/deliveries/link",
    ],
)
def test_delivery_rejects_query_with_profile(data_dir: Path, path: str) -> None:
    response = _client().post(
        path,
        json=_body(profile="dating/profile_1", query="курятник"),
        headers=_headers(),
    )

    assert response.status_code == 422


def test_delivery_by_canonical_profile_id_resolves_its_stock(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    first_hash = "dating_profile_1_run_001"
    first = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename=f"{first_hash}.mp4",
        data=b"first",
    )
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Первое")

    response = _post(_client(), language=None, profile="profile_1")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
    assert not first.exists()


def test_delivery_by_profile_returns_only_its_files(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile(data_dir, "dating", "profile_2")
    first_hash = "dating_profile_1_run_001"
    other_hash = "dating_profile_2_run_001"
    first = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename=f"{first_hash}.mp4",
        data=b"first",
    )
    other = add_profile_video(
        data_dir,
        "dating",
        "profile_2",
        filename=f"{other_hash}.mp4",
        data=b"other",
    )
    supplier = touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Первое")
    add_title(data_dir / "db" / "db.sqlite3", other_hash, "Второе")
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Поставщик")

    response = _post(_client(), profile="dating/profile_1")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/dating/ru/{first_hash}.mp4"),
            "title": "Первое",
            "hashtags": [],
        }
    assert not first.exists()
    assert other.is_file()
    assert supplier.is_file()


@pytest.mark.parametrize("language", ["ru", None])
def test_delivery_by_profile_resolves_language(
    data_dir: Path,
    language: str | None,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    first_hash = "dating_profile_1_run_001"
    first = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename=f"{first_hash}.mp4",
        data=b"first",
    )
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Первое")

    response = _post(_client(), profile="dating/profile_1", language=language)

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/dating/ru/{first_hash}.mp4"),
            "title": "Первое",
            "hashtags": [],
        }
    assert not first.exists()


def test_delivery_general_profile_alias_returns_general_stock(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    general_hash = "a" * 64
    general = touch_mp4(
        data_dir / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4",
        b"general",
    )
    profile = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"profile",
    )
    add_title(data_dir / "db" / "db.sqlite3", general_hash, "Общее")
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное")

    response = _post(_client(), profile="general")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"general"
    assert not general.exists()
    assert profile.is_file()


def test_general_delivery_returns_only_general_stock(data_dir: Path) -> None:
    add_profile(data_dir)
    general_hash = "a" * 64
    general = touch_mp4(
        data_dir / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4",
        b"general",
    )
    profile = add_profile_video(
        data_dir,
        filename="dating_profile_1_run_001.mp4",
        data=b"profile",
    )
    unassigned = touch_mp4(
        data_dir / CONTENT_DIR / "dating" / "ru" / "manual.mp4",
        b"manual",
    )
    add_title(data_dir / "db" / "db.sqlite3", general_hash, "Общее")
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное")
    add_title(data_dir / "db" / "db.sqlite3", "manual", "Ручное")

    response = _post(_client())

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"general"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/general/ru/{general_hash}.mp4"),
            "title": "Общее",
            "hashtags": [],
        }
    assert not general.exists()
    assert profile.is_file()
    assert unassigned.is_file()


def test_profile_delivery_uses_profile_language_and_stock(data_dir: Path) -> None:
    add_profile(data_dir, language="en")
    add_profile(data_dir, name="profile_2", language="en")
    first = add_profile_video(
        data_dir,
        language="en",
        filename="dating_profile_1_run_001.mp4",
        data=b"first",
    )
    other = add_profile_video(
        data_dir,
        name="profile_2",
        language="en",
        filename="dating_profile_2_run_001.mp4",
        data=b"other",
    )
    general = touch_mp4(
        data_dir / CONTENT_DIR / "general" / "en" / ("a" * 64 + ".mp4"),
        b"general",
    )
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_1_run_001", "Первое")
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_2_run_001", "Второе")
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Общее")

    response = _post(_client(), language=None, profile="dating/profile_1")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert archive.read("001.mp4") == b"first"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(
                data_dir,
                "content/dating/en/dating_profile_1_run_001.mp4",
            ),
            "title": "Первое",
            "hashtags": [],
        }
    assert not first.exists()
    assert other.is_file()
    assert general.is_file()


def test_link_general_job_returns_only_general_stock(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    general_hash = "a" * 64
    general = touch_mp4(
        data_dir / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4",
        b"general",
    )
    add_title(data_dir / "db" / "db.sqlite3", general_hash, "Общее")
    add_profile(data_dir)
    profile = add_profile_video(
        data_dir,
        filename="dating_profile_1_run_001.mp4",
        data=b"profile",
    )
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное")
    url = "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    monkeypatch.setattr(
        "content_factory.services.delivery.jobs.upload_archive",
        lambda _archive: url,
    )
    client = _client()

    response = client.post(
        "/api/v1/content/deliveries/link",
        json=_body(),
        headers=_headers(),
    )

    assert response.status_code == 202
    started = response.json()
    assert started["request_id"] == REQUEST_ID_TEXT
    assert started["language"] == "ru"
    assert started["status"] == "building"
    assert started["files"] == 0
    assert started["url"] is None
    assert started["error"] is None
    final = _wait_job(client, "ru", "ready")

    assert final["url"] == url
    assert final["files"] == 1
    assert not general.exists()
    assert profile.is_file()


def test_link_profile_job_resolves_language_from_profile(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, language="en")
    first = add_profile_video(
        data_dir,
        language="en",
        filename="dating_profile_1_run_001.mp4",
        data=b"first",
    )
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_1_run_001", "Первое")
    add_profile(data_dir, name="profile_2", language="en")
    other = add_profile_video(
        data_dir,
        name="profile_2",
        language="en",
        filename="dating_profile_2_run_001.mp4",
        data=b"other",
    )
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_2_run_001", "Второе")
    general = touch_mp4(
        data_dir / CONTENT_DIR / "general" / "en" / ("a" * 64 + ".mp4"),
        b"general",
    )
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Общее")
    url = "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    monkeypatch.setattr(
        "content_factory.services.delivery.jobs.upload_archive",
        lambda _archive: url,
    )
    client = _client()

    response = client.post(
        "/api/v1/content/deliveries/link",
        json=_body(language=None, profile="dating/profile_1"),
        headers=_headers(),
    )

    assert response.status_code == 202
    assert response.json()["language"] == "en"
    final = _wait_job(client, "en", "ready")

    assert final["url"] == url
    assert final["files"] == 1
    assert not first.exists()
    assert other.is_file()
    assert general.is_file()


def test_delivery_by_profile_without_stock_returns_204(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    other = add_profile_video(
        data_dir,
        "dating",
        "profile_2",
        filename="dating_profile_2_run_001.mp4",
    )
    add_title(data_dir / "db" / "db.sqlite3", "dating_profile_2_run_001", "Второе")

    response = _post(_client(), profile="dating/profile_1")

    assert response.status_code == 204
    assert other.is_file()


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/content/deliveries",
        "/api/v1/content/deliveries/link",
    ],
)
def test_delivery_rejects_profile_of_another_language(
    data_dir: Path,
    path: str,
) -> None:
    add_profile(data_dir, "dating", "profile_1", language="en")

    response = _client().post(
        path,
        json=_body(profile="dating/profile_1"),
        headers=_headers(),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "profile language does not match language"}
    assert not (data_dir / ARCHIVE_DIR).exists()


@pytest.mark.parametrize(
    ("path", "profile", "status_code", "detail"),
    [
        (
            "/api/v1/content/deliveries",
            "dating/missing",
            404,
            "profile not found",
        ),
        (
            "/api/v1/content/deliveries/link",
            "dating/missing",
            404,
            "profile not found",
        ),
        (
            "/api/v1/content/deliveries",
            "../profile",
            422,
            "unsafe profile id",
        ),
        (
            "/api/v1/content/deliveries/link",
            "../profile",
            422,
            "unsafe profile id",
        ),
    ],
)
def test_profile_delivery_routes_map_profile_errors(
    data_dir: Path,
    path: str,
    profile: str,
    status_code: int,
    detail: str,
) -> None:
    response = _client().post(
        path,
        json=_body(profile=profile),
        headers=_headers(),
    )

    assert response.status_code == status_code
    assert response.json() == {"detail": detail}
    assert not (data_dir / ARCHIVE_DIR).exists()


def test_delivery_by_profile_is_idempotent(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    first_hash = "dating_profile_1_run_001"
    first = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename=f"{first_hash}.mp4",
        data=b"first",
    )
    add_title(data_dir / "db" / "db.sqlite3", first_hash, "Первое")
    client = _client()
    request = {"profile": "dating/profile_1"}

    assert _post(client, **request).status_code == 200
    second_hash = "dating_profile_1_run_002"
    second = add_profile_video(
        data_dir,
        "dating",
        "profile_1",
        filename=f"{second_hash}.mp4",
        data=b"second",
    )
    add_title(data_dir / "db" / "db.sqlite3", second_hash, "Второе")
    repeated = _post(client, **request)

    assert repeated.status_code == 200
    assert not first.exists()
    assert second.is_file()
    with zipfile.ZipFile(io.BytesIO(repeated.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]


def test_delivery_defaults_to_video_type(data_dir: Path) -> None:
    touch_mp4(data_dir / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"), b"video")
    add_title(data_dir / "db" / "db.sqlite3", "a" * 64, "Название видео")

    response = _post(_client())

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.mp4", "001.json"]
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, f"content/ru/{'a' * 64}.mp4"),
            "title": "Название видео",
            "hashtags": [],
        }


def test_delivery_of_photo_with_profile_returns_photo_archive(data_dir: Path) -> None:
    make_programmatic_profile(data_dir, "dating", "profile_1", profile_type="posts")
    photo = touch_photo(
        data_dir / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )

    response = _post(_client(), profile="dating/profile_1", type="photo")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.jpg", "001.json"]
        assert archive.read("001.jpg") == b"photo"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, photo.relative_to(data_dir).as_posix()),
            "text": "Текст поста",
        }
    assert not photo.exists()
    assert not photo.with_suffix(".json").exists()


def test_delivery_of_post_profile_defaults_to_photo(data_dir: Path) -> None:
    make_programmatic_profile(data_dir, "dating", "profile_1", profile_type="posts")
    photo = touch_photo(
        data_dir / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_002.jpg",
        b"photo",
        text="Текст поста",
    )

    response = _post(_client(), profile="dating/profile_1")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.jpg", "001.json"]
        assert archive.read("001.jpg") == b"photo"
        assert json.loads(archive.read("001.json")) == {
            "asset_id": _asset_id(data_dir, photo.relative_to(data_dir).as_posix()),
            "text": "Текст поста",
        }
    assert not photo.exists()
    assert not photo.with_suffix(".json").exists()


@pytest.mark.parametrize(
    ("profile_type", "requested_type"),
    [("posts", "video"), ("shorts", "photo")],
)
def test_delivery_rejects_type_mismatch_with_profile(
    data_dir: Path,
    profile_type: str,
    requested_type: str,
) -> None:
    make_programmatic_profile(
        data_dir,
        "dating",
        "profile_1",
        profile_type=profile_type,
    )

    response = _post(_client(), profile="dating/profile_1", type=requested_type)

    assert response.status_code == 422
    assert response.json() == {"detail": "type does not match profile type"}
    assert not (data_dir / ARCHIVE_DIR).exists()


def test_delivery_rejects_photo_without_profile(data_dir: Path) -> None:
    photo = touch_photo(
        data_dir / CONTENT_DIR / "general" / "ru" / "post.jpg",
        text="Текст поста",
    )

    response = _post(_client(), type="photo")

    assert response.status_code == 422
    assert photo.is_file()
    assert not (data_dir / ARCHIVE_DIR).exists()


def test_delivery_rejects_photo_with_the_general_profile_alias(data_dir: Path) -> None:
    response = _post(_client(), profile="general", type="photo")

    assert response.status_code == 422
    assert not (data_dir / ARCHIVE_DIR).exists()


def test_delivery_rejects_unknown_content_type(data_dir: Path) -> None:
    response = _post(_client(), type="audio")

    assert response.status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/content/deliveries",
        "/api/v1/content/deliveries/link",
    ],
)
def test_delivery_rejects_photo_with_query(data_dir: Path, path: str) -> None:
    response = _client().post(
        path,
        json=_body(profile="dating/profile_1", type="photo", query="курятник"),
        headers=_headers(),
    )

    assert response.status_code == 422
    assert not (data_dir / ARCHIVE_DIR).exists()
