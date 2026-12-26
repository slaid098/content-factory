"""HTTP tests of the partner delivery page served by the API.

The page source lives in ``frontend/`` and is covered by Vitest/Playwright;
here only the served page and its static assets are checked.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from content_factory.api.app import create_app

_UI_DIR = Path(__file__).resolve().parents[3] / "src" / "content_factory" / "api" / "ui"
_ASSETS = ("app.css", "app.js")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    """Build the app against an empty data directory."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    return TestClient(create_app())


def test_root_returns_partner_page(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert 'lang="ru"' in html
    assert 'name="viewport"' in html
    assert 'class="cf" id="cf"' in html
    assert 'id="topics"' not in html
    assert 'id="archives"' not in html
    assert 'id="delivery-form"' not in html


def test_root_page_matches_the_approved_mockup_shell(client: TestClient) -> None:
    html = client.get("/").text

    assert '<div class="brand">CONTENT FACTORY</div>' in html
    assert '<h1 id="page-title">Профили</h1>' in html
    assert re.findall(r'data-nav="([a-z]+)"', html) == [
        "profiles",
        "suppliers",
        "delivery",
        "settings",
    ]
    assert re.findall(r'id="view-([a-z]+)"', html) == [
        "profiles",
        "suppliers",
        "delivery",
        "settings",
    ]
    for control_id in (
        "profile-search",
        "filters-toggle",
        "filters-panel",
        "profile-count",
        "profile-list",
        "detail",
        "back",
        "d-tabs",
        "d-mode",
        "d-mode-label",
        "d-trip",
        "d-trip-text",
        "d-reset",
        "pane-overview",
        "pane-prompts",
        "pane-pipeline",
        "supplier-list",
        "delivery-lang",
        "delivery-profile",
        "delivery-count",
        "build-zip",
        "archive-rows",
        "toast",
    ):
        assert f'id="{control_id}"' in html
    assert 'role="tablist"' not in html
    assert 'id="tab-queries"' not in html
    assert 'id="panel-queries"' not in html
    assert 'id="profile-view"' not in html
    assert 'id="settings-overview"' not in html


def test_root_page_has_six_read_only_settings_groups(client: TestClient) -> None:
    html = client.get("/").text

    assert html.count('<details class="set-group"') == 6
    summaries = re.findall(r"<summary>(.*?)</summary>", html)
    assert summaries == [
        'Производство <span class="sum-src"></span>',
        'Выдача и доступ <span class="sum-src"></span>',
        'Генератор и QA <span class="sum-src"></span>',
        'Шаги и предохранитель <span class="sum-src"></span>',
        'Расписания Prefect <span class="sum-src"></span>',
        'Секреты и LLM <span class="sum-src"></span>',
    ]
    assert "Только чтение." in html
    assert 'id="view-delivery"' in html
    assert "Готовые архивы" in html
    assert "Собрать ZIP" in html


def test_root_page_has_no_hero_or_footer(client: TestClient) -> None:
    html = client.get("/").text

    assert "<footer" not in html
    assert 'class="lead"' not in html
    assert 'class="eyebrow"' not in html


def test_profiles_view_is_open_by_default(client: TestClient) -> None:
    html = client.get("/").text

    profiles = re.search(r'<section[^>]*id="view-profiles"[^>]*>', html)
    assert profiles is not None
    assert "hidden" not in profiles.group(0)
    for name in ("suppliers", "delivery", "settings"):
        panel = re.search(rf'<section[^>]*id="view-{name}"[^>]*>', html)
        assert panel is not None
        assert "hidden" in panel.group(0)
    assert re.search(r'<div id="detail"[^>]*class="hidden"', html) is not None


def test_profile_deep_link_serves_the_same_page(client: TestClient) -> None:
    page = client.get("/?profile=profile_1")
    root = client.get("/")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.text == root.text


def test_root_page_does_not_require_token(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "secret-delivery-token")

    response = client.get("/")

    assert response.status_code == 200
    assert "secret-delivery-token" not in response.text


@pytest.mark.parametrize("name", _ASSETS)
def test_static_assets_are_served_with_correct_content_type(
    client: TestClient,
    name: str,
) -> None:
    response = client.get(f"/ui/{name}")

    assert response.status_code == 200
    content_type = response.headers["content-type"].split(";")[0]
    if name.endswith(".css"):
        assert content_type == "text/css"
    else:
        assert content_type in {"text/javascript", "application/javascript"}


def test_page_references_only_served_assets(client: TestClient) -> None:
    html = client.get("/").text

    assert 'href="/ui/app.css"' in html
    assert 'src="/ui/app.js"' in html
    for name in _ASSETS:
        assert client.get(f"/ui/{name}").status_code == 200


def test_unknown_ui_asset_returns_404(client: TestClient) -> None:
    assert client.get("/ui/missing.css").status_code == 404


def test_ui_dir_contains_the_page_and_assets() -> None:
    names = {path.name for path in _UI_DIR.iterdir() if path.is_file()}

    assert {"index.html", *_ASSETS} <= names


def test_page_does_not_break_api_and_docs(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    assert "/api/v1/stock" in schema.json()["paths"]

    stock = client.get("/api/v1/stock")
    assert stock.status_code == 200
    assert stock.headers["content-type"].startswith("application/json")
