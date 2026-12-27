from __future__ import annotations

import base64
import http.client
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.browser import (
    BrowserSession,
    OpenedProfile,
    SessionSnapshot,
)
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.mcp_session import McpSession
from content_factory.services.supplier.search_probe import (
    SEARCH_PROBE_SCRIPT,
    extract_search_cards,
    parse_probe_payload,
)


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _patch_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> list[urllib.request.Request]:
    requests: list[urllib.request.Request] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> FakeResponse:
        requests.append(request)
        return FakeResponse(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return requests


def _body(request: urllib.request.Request) -> dict[str, Any]:
    assert request.data is not None
    decoded: object = json.loads(request.data.decode("utf-8"))
    assert isinstance(decoded, dict)
    return decoded


def _assert_request(
    request: urllib.request.Request,
    method: str,
    path: str,
) -> None:
    assert request.full_url == f"http://mcp{path}"
    assert request.method == method


def _session() -> McpSession:
    return McpClient("http://mcp").session("p")


def test_base_url_is_normalized() -> None:
    client = McpClient("http://127.0.0.1:8765/")
    assert client.base_url == "http://127.0.0.1:8765"


def test_open_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"session_id": "sess"})
    McpClient("http://mcp").open_profile("profile-1", headless=True)
    assert requests[0].full_url == "http://mcp/api/v1/profiles/open"
    assert requests[0].method == "POST"
    assert _body(requests[0]) == {"profile_id": "profile-1", "headless": True}


def test_close_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    McpClient("http://mcp").close_profile("profile-1")
    assert requests[0].full_url == "http://mcp/api/v1/profiles/profile-1/close"
    assert requests[0].method == "POST"


def test_navigate(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().navigate("https://tiktok.com/foryou", timeout_ms=1000)
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/navigate")
    assert _body(requests[0]) == {
        "url": "https://tiktok.com/foryou",
        "wait_until": "domcontentloaded",
        "timeout_ms": 1000,
    }


def test_navigate_without_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().navigate("https://tiktok.com/foryou")
    assert _body(requests[0]) == {
        "url": "https://tiktok.com/foryou",
        "wait_until": "domcontentloaded",
    }


def test_find_by_text_found(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"found": True, "ref": "find_1"})
    assert _session().find_by_text("author") == "find_1"
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/find_by_text")
    assert _body(requests[0]) == {"text": "author", "exact": False}


def test_find_by_text_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"found": False})
    assert _session().find_by_text("author") is None
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/find_by_text")
    assert _body(requests[0]) == {"text": "author", "exact": False}


def test_find_by_text_empty_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"found": True, "ref": ""})
    assert _session().find_by_text("author") is None
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/find_by_text")
    assert _body(requests[0]) == {"text": "author", "exact": False}


def test_click_by_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().click(ref="find_1")
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/click")
    assert _body(requests[0]) == {"ref": "find_1"}


def test_click_by_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().click(selector="#button")
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/click")
    assert _body(requests[0]) == {"selector": "#button"}


def test_click_requires_target() -> None:
    with pytest.raises(ValueError, match="ref or selector"):
        _session().click()


def test_type_text_by_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().type_text("query", selector='input[name="q"]')
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/type")
    assert _body(requests[0]) == {"text": "query", "selector": 'input[name="q"]', "clear": True}


def test_type_text_by_ref_without_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().type_text("query", ref="e1", clear=False)
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/type")
    assert _body(requests[0]) == {"text": "query", "ref": "e1", "clear": False}


def test_type_text_requires_target() -> None:
    with pytest.raises(ValueError, match="ref or selector"):
        _session().type_text("query")


def test_wait_for_selector_raises_when_the_target_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_urlopen(monkeypatch, {"found": False})

    with pytest.raises(SupplierError, match="wait_for_selector"):
        _session().wait_for_selector('input[name="q"]:visible', timeout_ms=2_000)


def test_type_text_raises_when_the_action_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, {"success": False, "text": "query"})

    with pytest.raises(SupplierError, match="MCP type failed"):
        _session().type_text("query", selector='input[name="q"]:visible')


def test_click_raises_when_the_action_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, {"success": False, "target": "#button"})

    with pytest.raises(SupplierError, match="MCP click failed"):
        _session().click(selector="#button")


def test_press_key(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().press_key("Enter")
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/press_key")
    assert _body(requests[0]) == {"key": "Enter"}


def test_text(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"text": "673"})
    assert _session().text("body") == "673"
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/text")
    assert _body(requests[0]) == {"selector": "body"}


def test_text_missing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    assert _session().text("body") == ""
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/text")
    assert _body(requests[0]) == {"selector": "body"}


def test_scroll(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().scroll("up", 400)
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/scroll")
    assert _body(requests[0]) == {"direction": "up", "amount": 400}


def test_human_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().human_idle(2500)
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/human_idle")
    assert _body(requests[0]) == {"duration_ms": 2500}


def test_back(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    _session().back()
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/back")
    assert _body(requests[0])["wait_until"] == "domcontentloaded"


def test_url_and_title(monkeypatch: pytest.MonkeyPatch) -> None:
    client = McpClient("http://mcp")
    url_requests = _patch_urlopen(monkeypatch, {"url": "https://tiktok.com/@user"})
    assert client.session("p").url() == "https://tiktok.com/@user"
    _assert_request(url_requests[0], "GET", "/api/v1/sessions/p/url")
    title_requests = _patch_urlopen(monkeypatch, {"title": "TikTok"})
    assert client.session("p").title() == "TikTok"
    _assert_request(title_requests[0], "GET", "/api/v1/sessions/p/title")


def test_screenshot_returns_the_decoded_png(monkeypatch: pytest.MonkeyPatch) -> None:
    png = b"\x89PNG\r\n\x1a\npayload"
    requests = _patch_urlopen(
        monkeypatch,
        {"base64": base64.b64encode(png).decode("ascii"), "mime_type": "image/png"},
    )

    assert _session().screenshot() == png
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/screenshot")
    assert _body(requests[0]) == {"full_page": False, "ref": None}


def test_screenshot_passes_full_page_and_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    png = b"png"
    requests = _patch_urlopen(
        monkeypatch,
        {"base64": base64.b64encode(png).decode("ascii"), "mime_type": "image/png"},
    )

    assert _session().screenshot(full_page=True, ref="r1") == png
    assert _body(requests[0]) == {"full_page": True, "ref": "r1"}


@pytest.mark.parametrize(
    "payload",
    [
        {"base64": base64.b64encode(b"png").decode("ascii"), "mime_type": "image/jpeg"},
        {"base64": base64.b64encode(b"png").decode("ascii")},
        {"mime_type": "image/png"},
        {"base64": "", "mime_type": "image/png"},
        {"base64": "not base64!!", "mime_type": "image/png"},
    ],
)
def test_screenshot_rejects_an_unusable_payload(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    _patch_urlopen(monkeypatch, payload)

    with pytest.raises(SupplierError, match="screenshot"):
        _session().screenshot()


def test_status(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"alive": True, "url": "https://tiktok.com"})
    assert _session().status() == {"alive": True, "url": "https://tiktok.com"}
    _assert_request(requests[0], "GET", "/api/v1/sessions/p/status")


def test_http_error_includes_url_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise urllib.error.HTTPError(request.full_url, 403, "forbidden", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError, match=r"HTTP 403") as error:
        _session().text("body")
    assert "http://mcp/api/v1/sessions/p/text" in str(error.value)


def test_connection_error_includes_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError, match="connection error") as error:
        _session().url()
    assert "http://mcp/api/v1/sessions/p/url" in str(error.value)


def test_malformed_url_is_wrapped() -> None:
    with pytest.raises(SupplierError, match="invalid request"):
        McpClient("").session("p").title()


def test_http_client_error_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise http.client.HTTPException("broken")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError, match="invalid request"):
        _session().url()


def test_invalid_utf8_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def read(self) -> bytes:
            return b"\xff\xfe"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(SupplierError, match="invalid UTF-8"):
        _session().title()


def test_error_messages_strip_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError) as error:
        McpClient("http://user:secret@mcp:8765").session("p").url()

    message = str(error.value)
    assert "secret" not in message
    assert "user" not in message
    assert "http://mcp:8765/api/v1/sessions/p/url" in message


def test_error_messages_strip_userinfo_without_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError) as error:
        McpClient("http://user:secret@mcp").session("p").url()

    message = str(error.value)
    assert "secret" not in message
    assert "http://mcp/api/v1/sessions/p/url" in message


def test_error_messages_hide_malformed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int = 0) -> object:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SupplierError) as error:
        McpClient("http://user:secret@mcp:bad").session("p").url()

    assert str(error.value).endswith("connection error")
    assert "secret" not in str(error.value)


def test_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def read(self) -> bytes:
            return b"{not-json}"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(SupplierError, match="invalid JSON"):
        _session().title()


def test_unexpected_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, ["not", "an", "object"])
    with pytest.raises(SupplierError, match="unexpected JSON"):
        _session().title()


def test_empty_response_is_empty_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def read(self) -> bytes:
            return b""

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: Response())
    assert _session().status() == {}


def test_no_javascript_method() -> None:
    assert not hasattr(McpClient, "execute_js")


def test_get_dom(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"dom": "<div>tree</div>"})
    assert _session().get_dom(max_depth=12) == "<div>tree</div>"
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/dom")
    body = _body(requests[0])
    assert body["max_depth"] == 12
    assert body["max_children"] == 100
    assert body["max_output_chars"] == 500_000
    assert body["skip_hidden"] is True
    assert body["text_max_length"] == 200


def test_get_dom_missing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {})
    assert _session().get_dom() == ""
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/dom")


def test_get_attribute_by_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"value": "https://tiktok.com/video/1"})
    assert _session().get_attribute("href", ref="r1") == "https://tiktok.com/video/1"
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/attribute")
    assert _body(requests[0]) == {"attribute": "href", "ref": "r1"}


def test_get_attribute_by_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"value": "x"})
    assert _session().get_attribute("href", selector="a") == "x"
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/attribute")
    assert _body(requests[0]) == {"attribute": "href", "selector": "a"}


def test_get_attribute_missing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"value": None})
    assert _session().get_attribute("href", ref="r1") is None
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/attribute")


def test_get_attribute_requires_target() -> None:
    with pytest.raises(ValueError, match="ref or selector"):
        _session().get_attribute("href")


def test_wait_for_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"found": True})
    _session().wait_for_selector("a[href]", timeout_ms=5000)
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/wait_for_selector")
    assert _body(requests[0]) == {"selector": "a[href]", "timeout_ms": 5000}


def test_wait_for_selector_without_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"found": True})
    _session().wait_for_selector("a[href]")
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/wait_for_selector")
    assert _body(requests[0]) == {"selector": "a[href]"}


def test_open_profile_returns_the_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, {"session_id": "sess", "status": "opened"})

    assert McpClient("http://mcp").open_profile("profile-1") == OpenedProfile(
        session_id="sess",
        created=None,
    )


@pytest.mark.parametrize("created", [True, False])
def test_open_profile_reads_the_created_flag(
    monkeypatch: pytest.MonkeyPatch,
    created: bool,
) -> None:
    _patch_urlopen(monkeypatch, {"session_id": "sess", "created": created})

    opened = McpClient("http://mcp").open_profile("profile-1")

    assert opened.created is created


def test_open_profile_rejects_a_malformed_created_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_urlopen(monkeypatch, {"session_id": "sess", "created": "yes"})

    with pytest.raises(SupplierError, match="created"):
        McpClient("http://mcp").open_profile("profile-1")


def test_open_profile_requires_a_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, {"status": "opened"})

    with pytest.raises(SupplierError, match="session_id"):
        McpClient("http://mcp").open_profile("profile-1")


def test_list_sessions_reads_the_open_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(
        monkeypatch,
        {
            "sessions": [
                {
                    "profile_id": "profile-1",
                    "session_id": "sess-1",
                    "last_activity": 1767225600.5,
                    "idle_seconds": 3,
                }
            ],
            "pending_opens": 2,
        },
    )

    snapshot = McpClient("http://mcp").list_sessions()

    _assert_request(requests[0], "GET", "/api/v1/sessions")
    assert snapshot == SessionSnapshot(
        sessions=(
            BrowserSession(
                profile_id="profile-1",
                session_id="sess-1",
                last_activity=1767225600.5,
                idle_seconds=3.0,
            ),
        ),
        pending_opens=2,
    )


def test_list_sessions_tolerates_a_missing_idle_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(
        monkeypatch,
        {"sessions": [{"profile_id": "profile-1", "session_id": "sess-1"}]},
    )

    snapshot = McpClient("http://mcp").list_sessions()

    assert snapshot.pending_opens == 0
    assert snapshot.sessions[0].idle_seconds is None
    assert snapshot.sessions[0].last_activity is None


@pytest.mark.parametrize(
    "payload",
    [
        {"pending_opens": 0},
        {"sessions": "not a list"},
        {"sessions": ["not an object"]},
        {"sessions": [{"profile_id": "profile-1"}]},
        {"sessions": [{"session_id": "sess-1"}]},
        {"sessions": [], "pending_opens": -1},
        {"sessions": [], "pending_opens": "2"},
    ],
)
def test_list_sessions_rejects_a_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    _patch_urlopen(monkeypatch, payload)

    with pytest.raises(SupplierError, match="sessions response"):
        McpClient("http://mcp").list_sessions()


def test_execute_js_runs_the_fixed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _patch_urlopen(monkeypatch, {"result": {"url": "https://tiktok.com"}})

    value = _session().execute_js("probe", timeout_ms=1000)

    assert value == {"url": "https://tiktok.com"}
    _assert_request(requests[0], "POST", "/api/v1/sessions/p/execute_js")
    assert _body(requests[0]) == {"script": "probe", "timeout_ms": 1000}


def test_execute_js_requires_a_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, {"success": True})

    with pytest.raises(SupplierError, match="execute_js returned no result"):
        _session().execute_js("probe")


PROBE_NODE_HARNESS = """
const source = %s;
const makeAnchor = (href, visible) => ({
  href: href,
  tagName: "A",
  getBoundingClientRect: () => ({width: visible ? 100 : 0, height: visible ? 20 : 0}),
  querySelector: () => ({}),
});
const anchors = [
  makeAnchor("https://www.tiktok.com/@alice/video/111?is_from_webapp=1", true),
  makeAnchor("https://www.tiktok.com/@bob/video/222", true),
  makeAnchor("https://www.tiktok.com/@carol/photo/333", false),
];
global.window = {getComputedStyle: () => ({visibility: "visible", display: "block", opacity: "1"})};
global.document = {
  title: "TikTok search",
  querySelectorAll: (selector) => {
    if (selector === "a[href]") return anchors;
    if (selector === '[data-e2e="search_top-item"]') return [anchors[0], anchors[1]];
    return [];
  },
};
global.location = {href: "https://www.tiktok.com/search?q=test"};
process.stdout.write(JSON.stringify(eval(source)));
"""


def test_search_probe_script_snapshots_full_hrefs_and_card_markers(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "probe.js"
    harness.write_text(PROBE_NODE_HARNESS % json.dumps(SEARCH_PROBE_SCRIPT), encoding="utf-8")

    completed = subprocess.run(
        [node, str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    probe = parse_probe_payload(json.loads(completed.stdout))
    cards = extract_search_cards(probe)
    assert [card.ref for card in cards] == ["", ""]
    assert [card.href_prefix for card in cards] == [
        "https://www.tiktok.com/@alice/video/111",
        "https://www.tiktok.com/@bob/video/222",
    ]
    assert [card.is_video for card in cards] == [True, True]
    assert probe.card_markers == 2
    assert probe.truncated is False
