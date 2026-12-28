from __future__ import annotations

import time
from pathlib import Path

import pytest
from pydantic import SecretStr
from tests.unit.supplier.supplier_helpers import make_config

from content_factory.config.settings import ClassifierSettings
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.captcha import CaptchaKind, CaptchaVerdict
from content_factory.schemas.supplier.collect import QueryOutcome, QueryStopReason
from content_factory.schemas.supplier.progress import QueryStats
from content_factory.schemas.supplier.search import QuerySpec, SearchCard
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import Video
from content_factory.services.supplier.finder import (
    _await_cards,
    _CaptchaDetected,
    _collect_cards,
    _is_captcha_page,
    _looks_like_captcha_url,
    _normalize_url,
    _sleep_human,
    _store_card,
    parse_search_dom,
    parse_video_url,
    run_cycle_query,
)
from content_factory.services.supplier.policy import classify_failure
from content_factory.services.supplier.search_probe import (
    SearchProbeError,
    extract_search_cards,
    parse_probe_payload,
    probe_search_page,
)

VIDEO_URL = "https://www.tiktok.com/@alice/video/111"
SECOND_VIDEO_URL = "https://www.tiktok.com/@bob/video/222"
PHOTO_URL = "https://www.tiktok.com/@carol/photo/333"
TRUNCATED_VIDEO_URL = "https://www.tiktok.com/@_natalia_volobueva_/video/..."
FULL_TRUNCATED_VIDEO_URL = "https://www.tiktok.com/@_natalia_volobueva_/video/7709481000627178773"
PROFILE_URL = "https://www.tiktok.com/@alice"
SEARCH_URL = "https://www.tiktok.com/search?q=test"

SEARCH_DOM = """
<div class="grid" [r1]
  <a class="AVideoContainer" href="https://www.tiktok.com/@alice/video/111..." [r2]
  <strong class="video-count" [r3] "999K"
  <a class="AVideoContainer" href="https://www.tiktok.com/@bob/video/222..." [r4]
  <strong class="video-count" [r5] "5"
  <a class="AVideoContainer" href="https://www.tiktok.com/@carol/photo/333..." [r6]
  <strong class="video-count" [r7] "1"
"""

CURRENT_DOM = """
<div class="grid" [r1]
  <a class="css-106ol4k e1a72kbj4" href="https://www.tiktok.com/@alice/video/111..." [r2]
  <a class="css-106ol4k e1a72kbj4" href="https://www.tiktok.com/@bob/video/222..." [r4]
  <a class="css-106ol4k e1a72kbj4" href="https://www.tiktok.com/@carol/photo/333..." [r6]
"""

CAPTCHA_DOM = """
<div class="captcha" [r1]
  <h2>Verify to continue</h2>
  <p>Please complete the puzzle</p>
"""


def _cfg(**overrides: object) -> SupplierConfig:
    values: dict[str, object] = {
        "profile_id": "profile-1",
        "scrolls": 1,
        "session_queries": 100,
    }
    values.update(overrides)
    return make_config(Path(), **values)


def _query(name: str = "test query") -> QuerySpec:
    return QuerySpec(query=name, language="ru", source=Path("queries/ru.txt"))


_DEADLINE = float("inf")


def _classifier_settings() -> ClassifierSettings:
    return ClassifierSettings(
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
    )


def _fake_classification(
    monkeypatch: pytest.MonkeyPatch,
    verdict: CaptchaVerdict,
) -> list[tuple[str, str, bytes]]:
    calls: list[tuple[str, str, bytes]] = []

    def fake(url: str, dom: str, png: bytes, settings: ClassifierSettings) -> CaptchaVerdict:
        calls.append((url, dom, png))
        return verdict

    monkeypatch.setattr("content_factory.services.supplier.finder.classify_page", fake)
    return calls


def _probe_candidate(href: str, ref: str | None, *, visible: bool = True) -> dict[str, object]:
    return {"href": href, "ref": ref, "tag": "a", "visible": visible}


def _probe_payload(
    candidates: list[dict[str, object]] | None = None,
    *,
    card_markers: int = 3,
    truncated: bool = False,
) -> dict[str, object]:
    if candidates is None:
        candidates = [
            _probe_candidate(VIDEO_URL, "r2"),
            _probe_candidate(SECOND_VIDEO_URL, "r4"),
            _probe_candidate(PHOTO_URL, "r6"),
        ]
    return {
        "url": SEARCH_URL,
        "title": "TikTok search",
        "candidates": candidates,
        "card_markers": card_markers,
        "truncated": truncated,
    }


def _empty_probe() -> dict[str, object]:
    return _probe_payload([], card_markers=0)


class FakeMcp:
    def __init__(
        self,
        doms: list[str] | None = None,
        hrefs: dict[str, str | None] | None = None,
        input_waits: list[Exception | None] | None = None,
        searchbox_errors: list[Exception | None] | None = None,
        card_error: Exception | None = None,
        click_error: Exception | None = None,
        click_errors: list[Exception | None] | None = None,
        type_errors: list[Exception | None] | None = None,
        navigate_error: Exception | None = None,
        dom_errors: list[Exception | None] | None = None,
        scroll_error: Exception | None = None,
        attr_error: Exception | None = None,
        human_error: Exception | None = None,
        url_value: str = "",
        url_error: Exception | None = None,
        visible_input: bool = True,
        screenshot_result: bytes = b"\x89PNG\r\n\x1a\n",
        screenshot_error: Exception | None = None,
        probe_payloads: list[object] | None = None,
    ) -> None:
        self.calls: list[tuple[object, ...]] = []
        self._doms = list(doms or [SEARCH_DOM])
        self._dom_index = 0
        self._hrefs = hrefs or {
            "r2": VIDEO_URL,
            "r4": SECOND_VIDEO_URL,
            "r6": PHOTO_URL,
        }
        self._probes = list(probe_payloads or [_probe_payload()])
        self._probe_index = 0
        self._input_waits = list(input_waits or [])
        self._searchbox_errors = list(searchbox_errors or [])
        self._card_error = card_error
        self._click_error = click_error
        self._click_errors = list(click_errors or [])
        self._type_errors = list(type_errors or [])
        self._navigate_error = navigate_error
        self._dom_errors = list(dom_errors or [])
        self._scroll_error = scroll_error
        self._attr_error = attr_error
        self._human_error = human_error
        self._url = url_value
        self._url_error = url_error
        self._visible_input = visible_input
        self._screenshot_result = screenshot_result
        self._screenshot_error = screenshot_error

    def _next_dom(self) -> str:
        index = min(self._dom_index, len(self._doms) - 1)
        self._dom_index += 1
        return self._doms[index]

    def _next_probe(self) -> object:
        index = min(self._probe_index, len(self._probes) - 1)
        self._probe_index += 1
        return self._probes[index]

    def execute_js(self, script: str, timeout_ms: int | None = None) -> object:
        self.calls.append(("execute_js", len(script), timeout_ms))
        payload = self._next_probe()
        if isinstance(payload, Exception):
            raise payload
        return payload

    def open_profile(self, profile_id: str, headless: bool = False) -> None:
        self.calls.append(("open_profile", profile_id, headless))

    def close_profile(self, profile_id: str) -> None:
        self.calls.append(("close_profile", profile_id))

    def session(self, profile_id: str) -> FakeMcp:
        self.calls.append(("session", profile_id))
        return self

    def navigate(
        self,
        url: str,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
    ) -> None:
        self.calls.append(("navigate", url, wait_until, timeout_ms))
        if self._navigate_error is not None:
            raise self._navigate_error
        if not self._url:
            self._url = url

    def wait_for_selector(
        self,
        selector: str,
        timeout_ms: int | None = None,
    ) -> None:
        self.calls.append(("wait_for_selector", selector, timeout_ms))
        if selector == '[role="searchbox"]' and self._searchbox_errors:
            error = self._searchbox_errors.pop(0)
            if error is not None:
                raise error
        if selector == 'input[name="q"]:visible':
            if self._input_waits:
                error = self._input_waits.pop(0)
                if error is not None:
                    raise error
                self._visible_input = True
            elif not self._visible_input:
                raise SupplierError("search input is hidden")
        if (
            selector == 'a[href*="/video/"]:visible, a[href*="/photo/"]:visible'
            and self._card_error is not None
        ):
            raise self._card_error

    def click(
        self,
        ref: str | None = None,
        selector: str | None = None,
    ) -> None:
        self.calls.append(("click", ref, selector))
        if self._click_errors:
            error = self._click_errors.pop(0)
            if error is not None:
                raise error
        elif self._click_error is not None:
            raise self._click_error
        if selector == '[role="searchbox"]':
            self._visible_input = True

    def type_text(
        self,
        text: str,
        *,
        selector: str | None = None,
        ref: str | None = None,
        clear: bool = True,
    ) -> None:
        self.calls.append(("type_text", text, selector, ref, clear))
        if self._type_errors:
            error = self._type_errors.pop(0)
            if error is not None:
                raise error

    def press_key(self, key: str) -> None:
        self.calls.append(("press_key", key))

    def get_dom(self, **kwargs: object) -> str:
        self.calls.append(("get_dom",))
        if self._dom_errors:
            error = self._dom_errors.pop(0)
            if error is not None:
                raise error
        return self._next_dom()

    def get_attribute(
        self,
        attribute: str,
        ref: str | None = None,
        selector: str | None = None,
    ) -> str | None:
        self.calls.append(("get_attribute", ref, attribute))
        if self._attr_error is not None:
            raise self._attr_error
        if ref is None:
            return None
        return self._hrefs.get(ref)

    def scroll(self, direction: str = "down", amount: int = 700) -> None:
        self.calls.append(("scroll", direction, amount))
        if self._scroll_error is not None:
            raise self._scroll_error

    def human_idle(self, duration_ms: int) -> None:
        self.calls.append(("human_idle", duration_ms))
        if self._human_error is not None:
            raise self._human_error

    def url(self) -> str:
        if self._url_error is not None:
            raise self._url_error
        return self._url

    def screenshot(self, full_page: bool = False, ref: str | None = None) -> bytes:
        self.calls.append(("screenshot", full_page, ref))
        if self._screenshot_error is not None:
            raise self._screenshot_error
        return self._screenshot_result

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)


def test_parse_search_dom_keeps_cards_and_ignores_like_counts() -> None:
    cards = parse_search_dom(SEARCH_DOM)

    assert [card.ref for card in cards] == ["r2", "r4", "r6"]
    assert cards[0].is_video is True
    assert cards[2].is_video is False


def test_parse_search_dom_accepts_hex_element_references() -> None:
    dom = """
    <a class="AVideoContainer" href="/@alice/video/1" [944c15908e28d637fa972b3fd6cc6377]
    <strong class="video-count" [95d01f5357045cd5aa82d52e2d394258] "999K"
    <a class="AVideoContainer" href="/@carol/photo/3" [186cd604a7ae3c7edf4fcecfa7ef8f90]
    <strong class="video-count" [1a61e68a4c9c2e2a653653b6c42f3e2c] "1"
    """
    cards = parse_search_dom(dom)

    assert [card.ref for card in cards] == [
        "944c15908e28d637fa972b3fd6cc6377",
        "186cd604a7ae3c7edf4fcecfa7ef8f90",
    ]
    assert cards[0].is_video is True
    assert cards[1].is_video is False


def test_parse_search_dom_flushes_card_without_count() -> None:
    dom = """
    <a class="AVideoContainer" href="https://www.tiktok.com/@alice/video/111..." [r2]
    <a class="AVideoContainer" href="https://www.tiktok.com/@bob/video/222..." [r4]
    """
    cards = parse_search_dom(dom)

    assert [card.ref for card in cards] == ["r2", "r4"]


def test_parse_search_dom_skips_cards_without_reference() -> None:
    dom = """
    <a class="AVideoContainer" href="https://www.tiktok.com/@alice/video/111..." [e1]
    <a class="AVideoContainer" [r2]
    """

    assert parse_search_dom(dom) == []


def test_parse_video_url_and_normalize_url() -> None:
    assert parse_video_url(VIDEO_URL) == ("alice", "111")
    assert parse_video_url("https://www.tiktok.com/@alice/photo/111") is None
    assert parse_video_url("") is None
    assert _normalize_url("//www.tiktok.com/@alice/video/1") == (
        "https://www.tiktok.com/@alice/video/1"
    )
    assert _normalize_url("/@alice/video/1") == "https://www.tiktok.com/@alice/video/1"
    assert _normalize_url(VIDEO_URL) == VIDEO_URL


def _feed_dom(video_ids: list[str]) -> str:
    lines = ['<div class="grid" [r1]']
    for video_id in video_ids:
        lines.append(
            f'  <a class="AVideoContainer" '
            f'href="https://www.tiktok.com/@author{video_id}/video/{video_id}..." [r{video_id}]'
        )
        lines.append(f'  <strong class="video-count" [c{video_id}] "1"')
    return "\n".join(lines)


def test_sleep_human_falls_back_to_sleep_on_mcp_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)

    _sleep_human(FakeMcp(human_error=SupplierError("idle")), 0.01)

    assert slept


def test_is_captcha_page_uses_url_and_dom() -> None:
    assert _is_captcha_page(FakeMcp(url_value="https://www.tiktok.com/verify")) is True
    assert _is_captcha_page(FakeMcp(doms=[CAPTCHA_DOM])) is True
    assert _is_captcha_page(FakeMcp()) is False


def test_captcha_url_check_ignores_query_text() -> None:
    url = "https://www.tiktok.com/search?q=captcha"

    assert _looks_like_captcha_url(url) is False
    assert _is_captcha_page(FakeMcp(url_value=url)) is False


def test_captcha_url_check_ignores_malformed_url() -> None:
    assert _looks_like_captcha_url("http://[::1") is False


def test_await_cards_returns_the_probe_the_collector_reads() -> None:
    mcp = FakeMcp()

    probe = _await_cards(mcp, _query(), QueryStats(), _classifier_settings())

    assert probe is not None
    assert [card.is_video for card in extract_search_cards(probe)] == [True, True, False]
    assert mcp.count("execute_js") == 1


def test_await_cards_counts_an_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FakeMcp(probe_payloads=[_empty_probe()], doms=["<div>empty</div>"])
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.EMPTY, 0.9))
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is None
    assert stats.empty == 1
    assert stats.unavailable == 0
    assert stats.errors == 0


def test_await_cards_counts_an_unavailable_page(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FakeMcp(probe_payloads=[_empty_probe()], doms=["<div>empty</div>"])
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.4))
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is None
    assert stats.empty == 0
    assert stats.unavailable == 1
    assert stats.errors == 0


def test_await_cards_counts_a_failed_screenshot() -> None:
    mcp = FakeMcp(
        probe_payloads=[_empty_probe()],
        doms=["<div>empty</div>"],
        screenshot_error=SupplierError("screenshot"),
    )
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is None
    assert stats.unavailable == 1
    assert stats.empty == 0
    assert stats.errors == 0
    assert mcp.count("screenshot") == 1


def test_is_captcha_page_handles_url_error() -> None:
    mcp = FakeMcp(doms=[CAPTCHA_DOM], url_error=SupplierError("url"))

    assert _is_captcha_page(mcp) is True


class FakeCycleSink:
    def __init__(self, existing: set[str] | None = None) -> None:
        self.items: list[tuple[Video, int]] = []
        self._existing = set(existing or ())

    def add_collected(self, video: Video, cycle_id: int) -> bool:
        self.items.append((video, cycle_id))
        if video.video_id in self._existing:
            return False
        self._existing.add(video.video_id)
        return True


def _run_cycle(
    mcp: FakeMcp,
    sink: FakeCycleSink,
    *,
    deadline: float = _DEADLINE,
    mcp_seconds: float = 30.0,
    cfg: SupplierConfig | None = None,
) -> QueryOutcome:
    return run_cycle_query(
        cfg if cfg is not None else _cfg(scrolls=0),
        mcp,
        _query(),
        7,
        sink,
        deadline=deadline,
        mcp_seconds=mcp_seconds,
    )


def test_run_cycle_query_stores_cards_with_their_cycle() -> None:
    sink = FakeCycleSink()

    result = _run_cycle(FakeMcp(), sink)

    assert result.stop_reason is QueryStopReason.DONE
    assert result.links == 2
    assert result.stored == 2
    assert result.dups == 0
    assert [cycle_id for _, cycle_id in sink.items] == [7, 7]
    assert [video.query for video, _ in sink.items] == ["test query", "test query"]


def test_run_cycle_query_counts_known_cards_as_duplicates() -> None:
    sink = FakeCycleSink(existing={"111"})

    result = _run_cycle(FakeMcp(), sink)

    assert result.stored == 1
    assert result.dups == 1


def test_run_cycle_query_reports_captcha() -> None:
    mcp = FakeMcp(probe_payloads=[_empty_probe()], doms=[CAPTCHA_DOM])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.CAPTCHA


def test_run_cycle_query_skips_classification_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("content_factory.services.supplier.finder.time.monotonic", lambda: 100.0)
    mcp = FakeMcp(probe_payloads=[_empty_probe()], doms=["<div>empty</div>"])

    result = _run_cycle(mcp, FakeCycleSink(), deadline=110.0, mcp_seconds=30.0)

    assert result.stop_reason is QueryStopReason.DEADLINE
    assert mcp.count("screenshot") == 0


def test_run_cycle_query_reports_an_mcp_error() -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"), dom_errors=[SupplierError("dom")])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR


def test_store_card_keeps_a_network_error_for_the_policy() -> None:
    error = SupplierError(
        "MCP call failed: GET /api/v1/sessions/profile/attribute -> connection error"
    )
    mcp = FakeMcp(attr_error=error)
    stats = QueryStats()

    outcome = _store_card(
        SearchCard(href_prefix=f"{VIDEO_URL}...", ref="r2", is_video=True),
        _query(),
        _cfg(),
        mcp,
        set(),
        lambda video: True,
        stats,
    )

    assert outcome == "error"
    assert stats.error is error
    action = classify_failure(error)
    assert action.pause_seconds == 0.0
    assert action.alert is None


def test_run_cycle_query_uses_the_full_probe_href_without_an_attribute_call() -> None:
    mcp = FakeMcp(attr_error=SupplierError("attribute must not be called"))

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.DONE
    assert result.stored == 2
    assert mcp.count("get_attribute") == 0


def test_run_cycle_query_retries_a_failed_search_click() -> None:
    mcp = FakeMcp(
        visible_input=False,
        click_errors=[SupplierError("MCP click failed: connection"), None],
    )
    sink = FakeCycleSink()

    result = _run_cycle(mcp, sink)

    assert result.stop_reason is QueryStopReason.DONE
    assert result.links == 2
    assert result.stored == 2
    assert mcp.count("click") == 2


def test_run_cycle_query_retries_when_the_search_button_is_not_rendered() -> None:
    mcp = FakeMcp(
        visible_input=False,
        searchbox_errors=[SupplierError("MCP wait_for_selector not found"), None],
    )
    sink = FakeCycleSink()

    result = _run_cycle(mcp, sink)

    assert result.stop_reason is QueryStopReason.DONE
    assert result.stored == 2
    assert mcp.count("click") == 1


def test_run_cycle_query_retries_when_the_click_does_not_open_the_field() -> None:
    mcp = FakeMcp(
        visible_input=False,
        input_waits=[SupplierError("search input is hidden")] * 4,
    )

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
    assert isinstance(result.error, SupplierError)
    assert "поиск недоступен" in str(result.error)
    assert mcp.count("click") == 3


def test_run_cycle_query_reports_search_unavailable_after_three_clicks() -> None:
    mcp = FakeMcp(visible_input=False, click_error=SupplierError("timeout"))

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
    assert isinstance(result.error, SupplierError)
    assert "поиск недоступен" in str(result.error)
    assert "timeout" in str(result.error)
    assert mcp.count("click") == 3
    assert classify_failure(result.error).pause_seconds == 0.0


def test_run_cycle_query_does_not_click_when_search_input_is_visible() -> None:
    mcp = FakeMcp()

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.DONE
    assert mcp.count("click") == 0


def test_run_cycle_query_reports_a_search_input_error() -> None:
    mcp = FakeMcp(visible_input=False, click_error=SupplierError("click"))

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
    assert isinstance(result.error, SupplierError)
    assert "поиск недоступен" in str(result.error)
    assert result.links == 0
    assert result.stored == 0


def test_run_cycle_query_reports_a_dom_error() -> None:
    mcp = FakeMcp(dom_errors=[SupplierError("dom")])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
    assert result.links == 0
    assert result.stored == 0


def test_run_cycle_query_reports_a_scroll_error_with_the_cards_it_stored() -> None:
    mcp = FakeMcp(scroll_error=SupplierError("scroll"))

    result = _run_cycle(mcp, FakeCycleSink(), cfg=_cfg(scrolls=1))

    assert result.stop_reason is QueryStopReason.ERROR
    assert result.links == 2
    assert result.stored == 2


def test_run_cycle_query_keeps_cards_when_the_probe_after_scroll_fails() -> None:
    mcp = FakeMcp(probe_payloads=[_probe_payload(), SupplierError("probe")])

    result = _run_cycle(mcp, FakeCycleSink(), cfg=_cfg(scrolls=1))

    assert result.stop_reason is QueryStopReason.ERROR
    assert result.links == 2
    assert result.stored == 2


def test_parse_search_dom_reads_current_markup_by_url_pattern() -> None:
    cards = parse_search_dom(CURRENT_DOM)

    assert [card.ref for card in cards] == ["r2", "r4", "r6"]
    assert cards[0].is_video is True
    assert cards[2].is_video is False


def test_parse_search_dom_keeps_a_truncated_video_href() -> None:
    cards = parse_search_dom(f'<a class="css-106ol4k e1a72kbj4" href="{TRUNCATED_VIDEO_URL}" [r2]')

    assert [(card.href_prefix, card.ref, card.is_video) for card in cards] == [
        (TRUNCATED_VIDEO_URL, "r2", True)
    ]


def test_collect_cards_saves_a_card_with_a_ref_from_a_truncated_dom() -> None:
    dom = f'<a class="css-106ol4k e1a72kbj4" href="{TRUNCATED_VIDEO_URL}" [r2]'
    payload = _probe_payload([_probe_candidate(FULL_TRUNCATED_VIDEO_URL, None)])
    mcp = FakeMcp(probe_payloads=[payload], doms=[dom])
    probe = probe_search_page(mcp)
    saved: list[Video] = []
    stats = QueryStats()

    _collect_cards(
        probe,
        _cfg(),
        _query(),
        mcp,
        set(),
        lambda video: saved.append(video) or True,
        None,
        stats,
    )

    assert stats.links_seen == 1
    assert stats.found == 1
    assert [video.video_id for video in saved] == ["7709481000627178773"]


def test_extract_search_cards_deduplicates_and_skips_foreign_links() -> None:
    probe = parse_probe_payload(
        _probe_payload(
            [
                _probe_candidate(VIDEO_URL, "r2"),
                _probe_candidate(PROFILE_URL, None),
                _probe_candidate(f"{VIDEO_URL}?is_from_webapp=1", "r9"),
                _probe_candidate(PHOTO_URL, None),
            ]
        )
    )

    cards = extract_search_cards(probe)

    assert [(card.href_prefix, card.ref, card.is_video) for card in cards] == [
        (VIDEO_URL, "r2", True),
        (PHOTO_URL, "", False),
    ]


def test_probe_rejects_a_truncated_href() -> None:
    payload = _probe_payload([_probe_candidate(f"{VIDEO_URL}...", None)])

    with pytest.raises(SearchProbeError, match="обрезанный href"):
        parse_probe_payload(payload)


def test_probe_rejects_a_broken_payload() -> None:
    with pytest.raises(SearchProbeError):
        parse_probe_payload({})
    with pytest.raises(SearchProbeError):
        parse_probe_payload({"url": SEARCH_URL, "candidates": [], "truncated": False})
    with pytest.raises(SearchProbeError):
        parse_probe_payload(
            _probe_payload([_probe_candidate(VIDEO_URL, None), {"href": VIDEO_URL}])
        )


def test_probe_rejects_more_than_the_candidate_limit() -> None:
    candidates = [
        _probe_candidate(f"https://www.tiktok.com/@author{index}/video/{index}", None)
        for index in range(501)
    ]

    with pytest.raises(SearchProbeError, match="лимит"):
        parse_probe_payload(_probe_payload(candidates))


def test_probe_binds_refs_from_a_truncated_and_reordered_dom() -> None:
    middle_truncated = """
    <div class="grid" [r1]
      <a class="css-106ol4k e1a72kbj4" href="https://www.tiktok.com/@ali..e/video/11..." [r2]
    """
    payload = _probe_payload([_probe_candidate(VIDEO_URL, None), _probe_candidate(PHOTO_URL, None)])
    mcp = FakeMcp(probe_payloads=[payload], doms=[middle_truncated + CURRENT_DOM])

    probe = probe_search_page(mcp)

    assert [card.ref for card in extract_search_cards(probe)] == ["r2", "r6"]
    assert mcp.count("get_dom") == 1


def test_collect_cards_skips_a_candidate_without_ref() -> None:
    probe = parse_probe_payload(
        _probe_payload(
            [
                _probe_candidate(VIDEO_URL, None),
                _probe_candidate(SECOND_VIDEO_URL, "r4"),
            ]
        )
    )
    stats = QueryStats()

    _collect_cards(
        probe,
        _cfg(),
        _query(),
        FakeMcp(),
        set(),
        lambda video: True,
        None,
        stats,
    )

    assert stats.links_seen == 1
    assert stats.found == 1


def test_run_cycle_query_reports_a_broken_probe_payload_as_an_error() -> None:
    mcp = FakeMcp(probe_payloads=[{}])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
    assert isinstance(result.error, SearchProbeError)


def test_run_cycle_query_collects_current_markup_through_the_probe() -> None:
    payload = _probe_payload(
        [
            _probe_candidate(VIDEO_URL, None),
            _probe_candidate(SECOND_VIDEO_URL, None),
            _probe_candidate(PHOTO_URL, None),
        ]
    )
    mcp = FakeMcp(probe_payloads=[payload], doms=[CURRENT_DOM])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.DONE
    assert result.links == 2
    assert result.stored == 2


def test_run_cycle_query_reports_drift_when_video_cards_have_no_ref() -> None:
    payload = _probe_payload([_probe_candidate(VIDEO_URL, None)])
    mcp = FakeMcp(probe_payloads=[payload], doms=["<div>no anchors</div>"])
    sink = FakeCycleSink()

    result = _run_cycle(mcp, sink)

    assert result.stop_reason is QueryStopReason.EXTRACTION_DRIFT
    assert result.links == 0
    assert result.stored == 0
    assert result.error is None
    assert result.evidence is not None
    assert result.evidence.url == SEARCH_URL
    assert result.evidence.title == "TikTok search"
    assert result.evidence.visible_cards == 1
    assert result.evidence.extracted_cards == 0
    assert result.evidence.probe["url"] == SEARCH_URL
    assert sink.items == []


def test_run_cycle_query_reports_drift_when_visible_links_extract_no_card() -> None:
    link = "https://www.tiktok.com/@alice/video/111"
    payload = _probe_payload([_probe_candidate(link, None)])
    mcp = FakeMcp(probe_payloads=[payload], doms=["<div>empty</div>"])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.EXTRACTION_DRIFT
    assert result.evidence is not None
    assert result.evidence.visible_cards == 1
    assert result.evidence.probe["candidates"] == [
        {
            "href": link,
            "ref": None,
            "tag": "a",
            "visible": True,
            "type": "video",
        }
    ]


def test_await_cards_uses_the_classifier_captcha_on_a_card_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = FakeMcp(probe_payloads=[_empty_probe()], doms=["<div>empty</div>"])
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.CAPTCHA, 0.9))

    with pytest.raises(_CaptchaDetected):
        _await_cards(mcp, _query(), QueryStats(), _classifier_settings())


def test_links_come_from_the_url_pattern_without_calling_clef(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> CaptchaVerdict:
        raise AssertionError("Clef must not extract links")

    monkeypatch.setattr("content_factory.services.supplier.finder.classify_page", fail)

    result = _run_cycle(FakeMcp(), FakeCycleSink())

    assert result.stop_reason is QueryStopReason.DONE
    assert result.links == 2
    assert result.stored == 2
