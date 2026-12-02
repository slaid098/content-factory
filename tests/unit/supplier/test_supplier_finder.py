from __future__ import annotations

import random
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
from content_factory.schemas.supplier.results import FindResult
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import Video
from content_factory.services.supplier.finder import (
    Finder,
    _await_cards,
    _blocked_until,
    _is_captcha_page,
    _looks_like_captcha_url,
    _normalize_url,
    _sleep_human,
    find_videos,
    parse_search_dom,
    parse_video_url,
    run_cycle_query,
)

VIDEO_URL = "https://www.tiktok.com/@alice/video/111"
SECOND_VIDEO_URL = "https://www.tiktok.com/@bob/video/222"
PHOTO_URL = "https://www.tiktok.com/@carol/photo/333"

SEARCH_DOM = """
<div class="grid" [r1]
  <a class="AVideoContainer" href="https://www.tiktok.com/@alice/video/111..." [r2]
  <strong class="video-count" [r3] "999K"
  <a class="AVideoContainer" href="https://www.tiktok.com/@bob/video/222..." [r4]
  <strong class="video-count" [r5] "5"
  <a class="AVideoContainer" href="https://www.tiktok.com/@carol/photo/333..." [r6]
  <strong class="video-count" [r7] "1"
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


def _find(
    cfg: SupplierConfig,
    queries: list[QuerySpec],
    limit: int,
    sink: FakeSink,
    mcp: FakeMcp,
    *,
    deadline: float = _DEADLINE,
    classifier_settings: ClassifierSettings | None = None,
) -> FindResult:
    """Call the finder with a far deadline unless a test sets its own."""
    return find_videos(
        cfg,
        queries,
        limit,
        sink,
        mcp,
        deadline=deadline,
        classifier_settings=classifier_settings,
    )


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


class FakeSink:
    def __init__(
        self,
        existing: set[str] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.videos: list[Video] = []
        self._existing = set(existing or ())
        self._error = error

    def add_found(self, video: Video) -> bool:
        self.videos.append(video)
        if self._error is not None:
            raise self._error
        if video.video_id in self._existing:
            return False
        self._existing.add(video.video_id)
        return True


class FakeMcp:
    def __init__(
        self,
        doms: list[str] | None = None,
        hrefs: dict[str, str | None] | None = None,
        input_waits: list[Exception | None] | None = None,
        card_error: Exception | None = None,
        click_error: Exception | None = None,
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
    ) -> None:
        self.calls: list[tuple[object, ...]] = []
        self._doms = list(doms or [SEARCH_DOM])
        self._dom_index = 0
        self._hrefs = hrefs or {
            "r2": VIDEO_URL,
            "r4": SECOND_VIDEO_URL,
            "r6": PHOTO_URL,
        }
        self._input_waits = list(input_waits or [])
        self._card_error = card_error
        self._click_error = click_error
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
        if self._click_error is not None:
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


def test_find_videos_requires_profile_id() -> None:
    with pytest.raises(SupplierError, match="SUPPLIER_PROFILE_ID"):
        _find(_cfg(profile_id=""), [_query()], 10, FakeSink(), FakeMcp())


def test_find_videos_zero_limit_and_empty_queries_do_not_call_mcp() -> None:
    mcp = FakeMcp()
    assert _find(_cfg(), [_query()], 0, FakeSink(), mcp) == _find(_cfg(), [], 10, FakeSink(), mcp)
    assert mcp.calls == []


def test_find_videos_opens_home_and_types_the_query() -> None:
    mcp = FakeMcp()
    sink = FakeSink()

    result = _find(_cfg(scrolls=0), [_query()], 10, sink, mcp)

    assert result.found == 2
    assert result.queries_run == 1
    assert result.links_seen == 2
    assert result.duplicates == 0
    assert result.errors == 0
    assert [video.video_id for video in sink.videos] == ["111", "222"]
    assert [video.author for video in sink.videos] == ["alice", "bob"]
    assert sink.videos[0].query == "test query"
    assert sink.videos[0].language == "ru"
    assert mcp.count("open_profile") == 0
    assert mcp.count("close_profile") == 0
    assert mcp.calls[0] == ("session", "profile-1")
    assert mcp.calls[1] == (
        "navigate",
        "https://www.tiktok.com/",
        "domcontentloaded",
        45_000,
    )
    assert (
        "type_text",
        "test query",
        'input[name="q"]:visible',
        None,
        True,
    ) in mcp.calls
    assert ("press_key", "Enter") in mcp.calls
    navigated = [call[1] for call in mcp.calls if call[0] == "navigate"]
    assert len(navigated) == 1
    assert not any("/search?q=" in str(url) for url in navigated)


def test_find_videos_clicks_the_search_box_when_the_input_is_closed() -> None:
    mcp = FakeMcp(input_waits=[SupplierError("closed")])

    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert ("click", None, '[role="searchbox"]') in mcp.calls
    order = [call[0] for call in mcp.calls]
    assert order.index("click") < order.index("type_text") < order.index("press_key")
    assert mcp.calls.index(("press_key", "Enter")) < mcp.calls.index(
        (
            "wait_for_selector",
            'a[href*="/video/"]:visible, a[href*="/photo/"]:visible',
            20_000,
        )
    )


def test_find_videos_opens_the_collapsed_search_before_typing() -> None:
    mcp = FakeMcp(visible_input=False)

    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert result.errors == 0
    waits = [
        call for call in mcp.calls if call[0] == "wait_for_selector" and "input" in str(call[1])
    ]
    assert waits[0] == ("wait_for_selector", 'input[name="q"]:visible', 2_000)
    assert ("click", None, '[role="searchbox"]') in mcp.calls
    assert (
        "type_text",
        "test query",
        'input[name="q"]:visible',
        None,
        True,
    ) in mcp.calls


def test_find_videos_continues_when_the_click_fails_but_the_field_opens() -> None:
    mcp = FakeMcp(
        input_waits=[SupplierError("closed"), None],
        click_error=SupplierError("click"),
    )

    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert result.errors == 0
    assert (
        "type_text",
        "test query",
        'input[name="q"]:visible',
        None,
        True,
    ) in mcp.calls


def test_find_videos_skips_a_query_when_the_search_input_never_appears() -> None:
    mcp = FakeMcp(
        input_waits=[
            SupplierError("closed"),
            SupplierError("missing"),
            SupplierError("closed"),
            SupplierError("missing"),
        ],
    )

    result = _find(
        _cfg(scrolls=0),
        [_query("first"), _query("second")],
        10,
        FakeSink(),
        mcp,
    )

    assert result.errors == 2
    assert result.queries_run == 2
    assert result.found == 0
    assert mcp.count("type_text") == 0


def test_find_videos_continues_after_a_type_error() -> None:
    mcp = FakeMcp(type_errors=[SupplierError("type"), None])
    sink = FakeSink()

    result = _find(_cfg(scrolls=0), [_query("first"), _query("second")], 10, sink, mcp)

    assert result.errors == 1
    assert result.queries_run == 2
    assert result.found == 2
    assert len(sink.videos) == 2


def test_find_videos_detects_captcha_when_the_search_input_never_appears() -> None:
    mcp = FakeMcp(
        doms=[CAPTCHA_DOM],
        input_waits=[SupplierError("closed"), SupplierError("missing")],
    )

    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.captcha is True
    assert result.queries_run == 1
    assert result.errors == 0


def test_find_videos_stops_on_the_no_more_marker() -> None:
    dom = f"{SEARCH_DOM}\n<p>Результатов больше нет</p>"
    mcp = FakeMcp(doms=[dom])

    result = _find(_cfg(scrolls=5), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert mcp.count("scroll") == 0


def test_find_videos_stops_after_two_scrolls_without_new_cards() -> None:
    mcp = FakeMcp(doms=[SEARCH_DOM, SEARCH_DOM, SEARCH_DOM])

    result = _find(_cfg(scrolls=5), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert mcp.count("scroll") == 2


def _feed_dom(video_ids: list[str]) -> str:
    lines = ['<div class="grid" [r1]']
    for video_id in video_ids:
        lines.append(
            f'  <a class="AVideoContainer" '
            f'href="https://www.tiktok.com/@author{video_id}/video/{video_id}..." [r{video_id}]'
        )
        lines.append(f'  <strong class="video-count" [c{video_id}] "1"')
    return "\n".join(lines)


def test_find_videos_respects_the_scroll_cap() -> None:
    hrefs = {
        f"r{video_id}": f"https://www.tiktok.com/@author{video_id}/video/{video_id}"
        for video_id in ("1", "2", "3", "4")
    }
    mcp = FakeMcp(
        doms=[
            _feed_dom(["1"]),
            _feed_dom(["1", "2"]),
            _feed_dom(["1", "2", "3"]),
            _feed_dom(["1", "2", "3", "4"]),
        ],
        hrefs=hrefs,
    )

    result = _find(_cfg(scrolls=3), [_query()], 10, FakeSink(), mcp)

    assert result.found == 4
    assert result.links_seen == 10
    assert mcp.count("scroll") == 3


def test_find_videos_does_one_scroll_when_scrolls_is_one() -> None:
    mcp = FakeMcp(doms=[SEARCH_DOM, SEARCH_DOM, SEARCH_DOM])

    result = _find(_cfg(scrolls=1), [_query()], 10, FakeSink(), mcp)

    assert result.found == 2
    assert mcp.count("scroll") == 1


def test_find_videos_deduplicates_inside_run_and_against_sink() -> None:
    mcp = FakeMcp(doms=[SEARCH_DOM, SEARCH_DOM, SEARCH_DOM])
    sink = FakeSink(existing={"111"})

    result = _find(_cfg(scrolls=2), [_query()], 10, sink, mcp)

    assert result.found == 1
    assert result.duplicates == 5
    assert [video.video_id for video in sink.videos] == ["111", "222"]


def test_find_videos_respects_limit_before_scroll() -> None:
    mcp = FakeMcp()
    sink = FakeSink()

    result = _find(_cfg(), [_query()], 1, sink, mcp)

    assert result.found == 1
    assert [video.video_id for video in sink.videos] == ["111"]
    assert mcp.count("scroll") == 0


def test_find_videos_stops_on_captcha_after_wait_error() -> None:
    mcp = FakeMcp(doms=[CAPTCHA_DOM], card_error=SupplierError("timeout"))
    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.captcha is True
    assert result.blocked_until is not None
    assert result.queries_run == 1
    assert mcp.count("screenshot") == 0


def test_find_videos_keeps_partial_stats_when_captcha_arrives_later() -> None:
    mcp = FakeMcp(doms=[SEARCH_DOM, CAPTCHA_DOM])
    sink = FakeSink()

    result = _find(_cfg(), [_query()], 10, sink, mcp)

    assert result.captcha is True
    assert result.found == 2
    assert result.links_seen == 2
    assert result.queries_run == 1
    assert [video.video_id for video in sink.videos] == ["111", "222"]


def test_find_videos_stops_on_captcha_with_one_session_query() -> None:
    mcp = FakeMcp(doms=[CAPTCHA_DOM])

    result = _find(
        _cfg(scrolls=0, session_queries=1),
        [_query("only")],
        10,
        FakeSink(),
        mcp,
    )

    assert result.captcha is True
    assert result.queries_run == 1
    assert mcp.count("navigate") == 1


def test_find_videos_stops_on_captcha_text_in_dom() -> None:
    mcp = FakeMcp(doms=[CAPTCHA_DOM])
    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.captcha is True
    assert result.blocked_until is not None


def test_find_videos_stops_on_captcha_url() -> None:
    mcp = FakeMcp(url_value="https://www.tiktok.com/verify")
    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.captcha is True


def test_find_videos_raises_when_the_home_page_does_not_open() -> None:
    mcp = FakeMcp(navigate_error=SupplierError("network"))

    with pytest.raises(SupplierError, match="network"):
        _find(_cfg(), [_query("first"), _query("second")], 10, FakeSink(), mcp)

    assert mcp.count("type_text") == 0


def test_find_videos_counts_dom_error() -> None:
    mcp = FakeMcp(dom_errors=[SupplierError("dom")])
    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.errors == 1
    assert result.found == 0


def test_find_videos_counts_scroll_error() -> None:
    mcp = FakeMcp(scroll_error=SupplierError("scroll"))
    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.errors == 1
    assert result.found == 2


def test_find_videos_counts_href_error() -> None:
    mcp = FakeMcp(attr_error=SupplierError("attribute"))
    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.errors == 2
    assert result.found == 0


def test_find_videos_counts_invalid_href() -> None:
    mcp = FakeMcp(hrefs={"r2": "https://example.test/nope", "r4": None, "r6": PHOTO_URL})
    result = _find(_cfg(scrolls=0), [_query()], 10, FakeSink(), mcp)

    assert result.errors == 2
    assert result.found == 0


def test_find_videos_counts_sink_error() -> None:
    sink = FakeSink(error=SupplierError("db"))
    result = _find(_cfg(), [_query()], 10, sink, FakeMcp())

    assert result.errors == 2
    assert result.found == 0


def test_find_videos_limits_queries_per_session() -> None:
    mcp = FakeMcp()

    result = _find(
        _cfg(scrolls=0, session_queries=2),
        [_query(f"query {index}") for index in range(5)],
        10,
        FakeSink(),
        mcp,
    )

    assert result.queries_run == 2
    assert mcp.count("navigate") == 1
    assert mcp.count("type_text") == 2


def test_find_videos_stops_before_a_query_after_the_deadline() -> None:
    mcp = FakeMcp()

    result = _find(
        _cfg(scrolls=0),
        [_query()],
        10,
        FakeSink(),
        mcp,
        deadline=0.0,
    )

    assert result.queries_run == 0
    assert mcp.count("navigate") == 0


def test_find_videos_stops_scrolling_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 0.0, 0.0, 20.0, 20.0])
    monkeypatch.setattr(
        "content_factory.services.supplier.finder.time.monotonic",
        lambda: next(clock),
    )
    mcp = FakeMcp()

    result = _find(
        _cfg(scrolls=5),
        [_query()],
        10,
        FakeSink(),
        mcp,
        deadline=10.0,
    )

    assert result.queries_run == 1
    assert mcp.count("scroll") == 1


def test_find_videos_uses_extra_pause_after_query(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[tuple[float, float]] = []

    def fake_pause(session: object, minimum: float, maximum: float) -> None:
        pauses.append((minimum, maximum))

    monkeypatch.setattr("content_factory.services.supplier.finder._pause", fake_pause)
    monkeypatch.setattr(random, "random", lambda: 0.0)

    _find(
        _cfg(session_queries=100),
        [_query("first"), _query("second")],
        10,
        FakeSink(),
        FakeMcp(),
    )

    assert (20.0, 40.0) in pauses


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


def test_blocked_until_is_iso_timestamp() -> None:
    value = _blocked_until(_cfg(captcha_cooldown_min=1, captcha_cooldown_max=1))

    assert "T" in value
    assert value.endswith("+00:00")


def test_finder_stage_delegates_to_find_videos() -> None:
    sink = FakeSink()
    stage = Finder(_cfg(), sink, FakeMcp())

    result = stage.find([_query()], 10, _DEADLINE)

    assert result.found == 2
    assert result.queries_run == 1
    assert [video.video_id for video in sink.videos] == ["111", "222"]


def test_find_videos_reports_empty_page_after_a_card_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"))
    calls = _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.EMPTY, 0.9))

    result = _find(
        _cfg(),
        [_query()],
        10,
        FakeSink(),
        mcp,
        classifier_settings=_classifier_settings(),
    )

    assert result.errors == 0
    assert result.found == 0
    assert result.captcha is False
    assert result.queries_run == 1
    assert mcp.count("screenshot") == 1
    assert len(calls) == 1


def test_find_videos_stops_on_captcha_from_the_screenshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"))
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.CAPTCHA, 0.9))

    result = _find(
        _cfg(),
        [_query()],
        10,
        FakeSink(),
        mcp,
        classifier_settings=_classifier_settings(),
    )

    assert result.captcha is True
    assert result.blocked_until is not None
    assert result.errors == 0
    assert mcp.count("screenshot") == 1


def test_find_videos_does_not_screenshot_an_explicit_url_captcha() -> None:
    mcp = FakeMcp(
        card_error=SupplierError("timeout"),
        url_value="https://www.tiktok.com/verify",
    )

    result = _find(_cfg(), [_query()], 10, FakeSink(), mcp)

    assert result.captcha is True
    assert mcp.count("screenshot") == 0


def test_await_cards_counts_an_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"))
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.EMPTY, 0.9))
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is False
    assert stats.empty == 1
    assert stats.unavailable == 0
    assert stats.errors == 0


def test_await_cards_counts_an_unavailable_page(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"))
    _fake_classification(monkeypatch, CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.4))
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is False
    assert stats.empty == 0
    assert stats.unavailable == 1
    assert stats.errors == 0


def test_await_cards_counts_a_failed_screenshot() -> None:
    mcp = FakeMcp(
        card_error=SupplierError("timeout"),
        screenshot_error=SupplierError("screenshot"),
    )
    stats = QueryStats()

    assert _await_cards(mcp, _query(), stats, _classifier_settings()) is False
    assert stats.unavailable == 1
    assert stats.empty == 0
    assert stats.errors == 0
    assert mcp.count("screenshot") == 1


def test_is_captcha_page_handles_url_error() -> None:
    mcp = FakeMcp(doms=[CAPTCHA_DOM], url_error=SupplierError("url"))

    assert _is_captcha_page(mcp) is True


def test_find_videos_survives_url_error_inside_dom_loop() -> None:
    mcp = FakeMcp(url_error=SupplierError("url"))
    sink = FakeSink()

    result = _find(_cfg(scrolls=0), [_query()], 10, sink, mcp)

    assert result.found == 2
    assert result.errors == 0
    assert [video.video_id for video in sink.videos] == ["111", "222"]


def test_find_videos_counts_crawl_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> object:
        raise SupplierError("crawl failed")

    monkeypatch.setattr("content_factory.services.supplier.finder._crawl_query", fail)

    result = _find(_cfg(), [_query()], 10, FakeSink(), FakeMcp())

    assert result.errors == 1
    assert result.queries_run == 1
    assert result.found == 0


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
    mcp = FakeMcp(doms=[CAPTCHA_DOM], card_error=SupplierError("timeout"))

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.CAPTCHA


def test_run_cycle_query_skips_classification_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("content_factory.services.supplier.finder.time.monotonic", lambda: 100.0)
    mcp = FakeMcp(card_error=SupplierError("timeout"), doms=["<div>empty</div>"])

    result = _run_cycle(mcp, FakeCycleSink(), deadline=110.0, mcp_seconds=30.0)

    assert result.stop_reason is QueryStopReason.DEADLINE
    assert mcp.count("screenshot") == 0


def test_run_cycle_query_reports_an_mcp_error() -> None:
    mcp = FakeMcp(card_error=SupplierError("timeout"), dom_errors=[SupplierError("dom")])

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR


def test_run_cycle_query_reports_a_search_input_error() -> None:
    mcp = FakeMcp(visible_input=False, click_error=SupplierError("click"))

    result = _run_cycle(mcp, FakeCycleSink())

    assert result.stop_reason is QueryStopReason.ERROR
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
