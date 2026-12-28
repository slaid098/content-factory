"""Browser-only collector window on a temporary SQLite database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import (
    make_runtime,
    make_supplier_settings,
    seed_cycle,
    seed_general_languages,
)

from content_factory.config.settings import Settings
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import LanguageConfig, RuntimeConfig, SessionConfig
from content_factory.schemas.database.port import Row
from content_factory.schemas.supplier.browser import (
    BrowserSession,
    OpenedProfile,
    SessionSnapshot,
)
from content_factory.schemas.supplier.collect import (
    CollectOutcome,
    CollectResult,
    ExtractionDrift,
    QueryOutcome,
    QueryStopReason,
)
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.schemas.supplier.video import STATUS_FOUND, Video
from content_factory.services.supplier import collect as module
from content_factory.services.supplier import retention
from content_factory.services.supplier.repository import Repository

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DB = Path("db") / "db.sqlite3"


@pytest.fixture(autouse=True)
def _catalog(tmp_path: Path) -> None:
    """General production needs at least one language in the catalog."""
    seed_general_languages(tmp_path)


class FakePage:
    def __init__(self) -> None:
        self.navigations: list[str] = []
        self.events: list[str] = []
        self.screenshot_bytes = b"\x89PNG\r\n\x1a\nscreenshot"
        self.url_value = "https://www.tiktok.com/"
        self.title_value = "TikTok"
        self.fail_evidence: set[str] = set()

    def navigate(
        self,
        url: str,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
    ) -> None:
        self.navigations.append(url)

    def screenshot(self) -> bytes:
        self.events.append("screenshot")
        if "screenshot" in self.fail_evidence:
            raise SupplierError("screenshot failed")
        return self.screenshot_bytes

    def url(self) -> str:
        self.events.append("url")
        if "url" in self.fail_evidence:
            raise SupplierError("url failed")
        return self.url_value

    def title(self) -> str:
        self.events.append("title")
        if "title" in self.fail_evidence:
            raise SupplierError("title failed")
        return self.title_value


class FakeMcp:
    def __init__(
        self,
        *,
        before: list[BrowserSession] | None = None,
        pending_before: int = 0,
        pending_after: int = 0,
        opened: str = "own",
        created: bool | None = True,
        active: str | None = None,
        fail: str | None = None,
    ) -> None:
        self.before = list(before or [])
        self.pending_before = pending_before
        self.pending_after = pending_after
        self.opened = opened
        self.created = created
        self.active = opened if active is None else active
        self.fail = fail
        self.calls: list[tuple[object, ...]] = []
        self.page = FakePage()
        self.is_open = False

    def list_sessions(self) -> SessionSnapshot:
        if self.fail == "list":
            raise SupplierError("list")
        if self.is_open:
            return SessionSnapshot(
                sessions=(BrowserSession("profile-1", self.active),),
                pending_opens=self.pending_after,
            )
        return SessionSnapshot(
            sessions=tuple(self.before),
            pending_opens=self.pending_before,
        )

    def open_profile(self, profile_id: str, headless: bool = False) -> OpenedProfile:
        if self.fail == "open":
            raise SupplierError("open")
        self.calls.append(("open_profile", profile_id, headless))
        self.is_open = True
        return OpenedProfile(session_id=self.opened, created=self.created)

    def close_profile(self, profile_id: str) -> None:
        self.calls.append(("close_profile", profile_id))

    def session(self, profile_id: str) -> FakePage:
        self.calls.append(("session", profile_id))
        return self.page

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path)


def _collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mcp: FakeMcp,
    *,
    runtime: RuntimeConfig | None = None,
) -> CollectResult:
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: mcp)
    return module.collect_window(
        runtime=runtime or make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )


def _rows(tmp_path: Path) -> list[Row]:
    connection = connect(tmp_path / _DB)
    try:
        return connection.execute(
            "SELECT query, started_at, stop_reason, links, dups, stored, browser_seconds "
            "FROM supplier_cycle_queries ORDER BY position"
        ).fetchall()
    finally:
        connection.close()


def test_enough_stock_does_not_open_the_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100, "en": 50})
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: pytest.fail("browser"))

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.ENOUGH_STOCK


def test_no_open_cycle_does_not_open_the_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: pytest.fail("browser"))

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.NO_QUERIES


def test_open_cycle_is_collected_even_when_the_stock_is_full(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100, "en": 50})
    monkeypatch.setattr(module, "plan_production", lambda *args: {})
    seed_cycle(
        tmp_path / _DB,
        ["добираем"],
        opened_at=_NOW - timedelta(hours=1),
        cycle_id=1,
        language="ru",
    )
    seen: list[str] = []

    def fake_run(
        cfg: object,
        session: object,
        spec: QuerySpec,
        cycle_id: int,
        sink: object,
        **kwargs: object,
    ) -> QueryOutcome:
        seen.append(spec.query)
        return QueryOutcome(links=1, stored=1)

    monkeypatch.setattr(module, "run_cycle_query", fake_run)

    result = _collect(tmp_path, monkeypatch, FakeMcp())

    assert result.outcome is CollectOutcome.DONE
    assert seen == ["добираем"]


def test_oldest_executed_cycle_does_not_hide_the_next_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100, "en": 50})
    monkeypatch.setattr(module, "plan_production", lambda *args: {})
    seed_cycle(
        tmp_path / _DB,
        ["исполненный"],
        opened_at=_NOW - timedelta(hours=2),
        cycle_id=1,
        language="ru",
        started={"исполненный"},
    )
    seed_cycle(
        tmp_path / _DB,
        ["незапущенный"],
        opened_at=_NOW - timedelta(hours=1),
        cycle_id=2,
        language="en",
    )
    seen: list[str] = []

    def fake_run(
        cfg: object,
        session: object,
        spec: QuerySpec,
        cycle_id: int,
        sink: object,
        **kwargs: object,
    ) -> QueryOutcome:
        seen.append(spec.query)
        return QueryOutcome(links=1, stored=1)

    monkeypatch.setattr(module, "run_cycle_query", fake_run)
    runtime = make_runtime(
        languages={
            "ru": LanguageConfig(enabled=True, stock_target=100),
            "en": LanguageConfig(enabled=True, stock_target=50),
        }
    )
    seed_general_languages(tmp_path, {"en": 50})

    result = _collect(tmp_path, monkeypatch, FakeMcp(), runtime=runtime)

    assert result.outcome is CollectOutcome.DONE
    assert seen == ["незапущенный"]


def test_second_open_cycle_of_the_same_language_is_collected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100})
    monkeypatch.setattr(module, "plan_production", lambda *args: {})
    seed_cycle(
        tmp_path / _DB,
        ["исполненный"],
        opened_at=_NOW - timedelta(hours=2),
        cycle_id=1,
        started={"исполненный"},
    )
    seed_cycle(
        tmp_path / _DB,
        ["незапущенный"],
        opened_at=_NOW - timedelta(hours=1),
        cycle_id=2,
    )
    seen: list[str] = []

    def fake_run(
        cfg: object,
        session: object,
        spec: QuerySpec,
        cycle_id: int,
        sink: object,
        **kwargs: object,
    ) -> QueryOutcome:
        seen.append(spec.query)
        return QueryOutcome(links=1, stored=1)

    monkeypatch.setattr(module, "run_cycle_query", fake_run)

    result = _collect(tmp_path, monkeypatch, FakeMcp())

    assert result.outcome is CollectOutcome.DONE
    assert seen == ["незапущенный"]


def test_open_cycle_of_an_unknown_language_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100})
    monkeypatch.setattr(module, "plan_production", lambda *args: {})
    seed_cycle(tmp_path / _DB, ["чужой"], opened_at=_NOW, language="de")
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: pytest.fail("browser"))

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.NO_QUERIES


def test_open_cycle_of_a_disabled_language_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "count_general_stock", lambda *args: {"ru": 100})
    monkeypatch.setattr(module, "plan_production", lambda *args: {})
    seed_cycle(tmp_path / _DB, ["выключенный"], opened_at=_NOW, language="en")
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: pytest.fail("browser"))

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.NO_QUERIES


def test_cleanup_runs_before_the_stock_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def cleanup(*args: object) -> int:
        calls.append("cleanup")
        return 0

    def counts(*args: object) -> dict[str, int]:
        calls.append("stock")
        return {"ru": 100}

    monkeypatch.setattr(module, "cleanup_safely", cleanup)
    monkeypatch.setattr(module, "count_general_stock", counts)

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.ENOUGH_STOCK
    assert calls == ["cleanup", "stock"]


def test_cleanup_error_does_not_block_the_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)

    def fail(*args: object) -> int:
        raise DatabaseError("database is locked")

    monkeypatch.setattr(retention, "cleanup_if_due", fail)
    monkeypatch.setattr(module, "run_cycle_query", lambda *args, **kwargs: QueryOutcome())

    result = _collect(tmp_path, monkeypatch, FakeMcp())

    assert result.outcome is CollectOutcome.DONE
    assert result.queries_run == 1


def test_empty_open_cycle_does_not_open_the_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, [], opened_at=_NOW)
    monkeypatch.setattr(module, "McpClient", lambda *args, **kwargs: pytest.fail("browser"))

    result = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert result.outcome is CollectOutcome.NO_QUERIES


def test_profile_busy_does_not_open_or_close_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(before=[BrowserSession("profile-1", "partner")])

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.PROFILE_BUSY
    assert mcp.count("open_profile") == 0
    assert mcp.count("close_profile") == 0
    assert mcp.page.navigations == []


def test_pending_open_does_not_open_the_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(pending_before=1)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.PROFILE_BUSY
    assert mcp.count("open_profile") == 0
    assert mcp.count("close_profile") == 0


def test_session_created_elsewhere_between_check_and_open_is_not_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partner's open may finish after the pre-check; its session is theirs."""
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(opened="partner", created=False, active="partner")
    monkeypatch.setattr(module, "run_cycle_query", lambda *args, **kwargs: pytest.fail("foreign"))

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.PROFILE_BUSY
    assert mcp.count("session") == 0
    assert mcp.count("close_profile") == 0
    assert mcp.page.navigations == []


def test_open_without_a_created_flag_is_not_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the server's ownership statement the session is left alone."""
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(opened="unknown", created=None, active="unknown")
    monkeypatch.setattr(module, "run_cycle_query", lambda *args, **kwargs: pytest.fail("unproven"))

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.PROFILE_BUSY
    assert mcp.count("session") == 0
    assert mcp.count("close_profile") == 0


def test_own_session_is_closed_after_the_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(opened="own", active="own")
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(links=2, stored=1),
    )

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.DONE
    assert mcp.page.navigations == ["https://www.tiktok.com/"]
    assert mcp.count("close_profile") == 1


def test_foreign_session_is_never_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(opened="own", active="partner")
    monkeypatch.setattr(module, "run_cycle_query", lambda *args, **kwargs: QueryOutcome())

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.DONE
    assert mcp.count("close_profile") == 0


def test_pending_open_at_close_leaves_the_profile_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another client may be opening the profile while we are about to close it."""
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(pending_after=1)
    monkeypatch.setattr(module, "run_cycle_query", lambda *args, **kwargs: QueryOutcome())

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.DONE
    assert mcp.count("close_profile") == 0


def test_deadline_stops_the_window_before_the_first_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый", "второй"], opened_at=_NOW)
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: pytest.fail("no query after the deadline"),
    )
    mcp = FakeMcp()

    result = _collect(
        tmp_path,
        monkeypatch,
        mcp,
        runtime=make_runtime(session=SessionConfig(queries=5, duration=0.0)),
    )

    assert result.outcome is CollectOutcome.DEADLINE
    assert result.queries_run == 0
    assert result.skipped == 2
    assert mcp.count("close_profile") == 1


def test_window_runs_session_queries_and_journals_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый", "второй", "третий", "четвёртый"], opened_at=_NOW)
    calls: list[str] = []

    def fake_run(*args: object, **kwargs: object) -> QueryOutcome:
        calls.append("run")
        return QueryOutcome(links=2, dups=1, stored=1)

    monkeypatch.setattr(module, "run_cycle_query", fake_run)
    mcp = FakeMcp()

    result = _collect(
        tmp_path,
        monkeypatch,
        mcp,
        runtime=make_runtime(session=SessionConfig(queries=3, duration=900.0)),
    )

    assert result.outcome is CollectOutcome.DONE
    assert result.queries_run == 3
    assert result.skipped == 1
    assert result.links == 6
    assert result.dups == 3
    assert result.stored == 3
    assert len(calls) == 3
    rows = _rows(tmp_path)
    assert [row["started_at"] is not None for row in rows] == [True, True, True, False]
    assert [row["stop_reason"] for row in rows[:3]] == ["done", "done", "done"]
    assert rows[0]["browser_seconds"] >= 0.0


def test_captcha_stops_the_window_and_leaves_the_rest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый", "второй", "третий"], opened_at=_NOW)
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(stop_reason=QueryStopReason.CAPTCHA),
    )
    mcp = FakeMcp()

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.CAPTCHA
    assert result.queries_run == 1
    assert result.skipped == 2
    rows = _rows(tmp_path)
    assert rows[0]["stop_reason"] == "captcha"
    assert rows[1]["started_at"] is None
    assert mcp.count("close_profile") == 1


def test_query_error_stops_the_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый", "второй"], opened_at=_NOW)
    error = SupplierError("MCP call failed: POST /dom -> connection error")
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(stop_reason=QueryStopReason.ERROR, error=error),
    )
    mcp = FakeMcp()

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert result.queries_run == 1
    assert result.error is error
    assert _rows(tmp_path)[0]["stop_reason"] == "error"


def test_unavailable_window_keeps_the_original_supplier_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(fail="list")

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert isinstance(result.error, SupplierError)
    assert str(result.error) == "list"


def test_session_list_failure_does_not_open_the_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(fail="list")

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert mcp.count("open_profile") == 0


def test_unopenable_profile_returns_the_unavailable_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp(fail="open")

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert mcp.count("close_profile") == 0


def test_duplicate_video_is_not_stored_twice(tmp_path: Path) -> None:
    repo = Repository(tmp_path / _DB)
    video = Video(
        video_id="111",
        url="https://www.tiktok.com/@alice/video/111",
        author="alice",
        query="первый",
        language="ru",
    )

    assert repo.add_collected(video, cycle_id=7) is True
    assert repo.add_collected(video, cycle_id=7) is False

    connection = connect(tmp_path / _DB)
    try:
        row = connection.execute(
            "SELECT COUNT(*) AS count, MAX(cycle_id) AS cycle_id, MAX(status) AS status FROM videos"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert row["count"] == 1
    assert row["cycle_id"] == 7
    assert row["status"] == STATUS_FOUND


def _capture_incidents(
    monkeypatch: pytest.MonkeyPatch,
    mcp: FakeMcp,
    incident_id: str = "incident-1",
) -> list[dict[str, object]]:
    """Capture incident call arguments and prove the session is still open."""
    calls: list[dict[str, object]] = []

    def fake_record(**kwargs: object) -> str:
        assert mcp.count("close_profile") == 0
        calls.append(kwargs)
        return incident_id

    monkeypatch.setattr(module, "record_incident", fake_record)
    return calls


def test_open_feed_failure_writes_a_feed_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp()

    def fail_feed(session: object) -> None:
        raise SupplierError("feed did not open")

    monkeypatch.setattr(module, "open_feed", fail_feed)
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert result.incident_id == "incident-1"
    assert isinstance(result.error, SupplierError)
    assert str(result.error) == "feed did not open"
    assert calls[0]["error_class"] == "feed_unavailable"
    assert calls[0]["screenshot"] == mcp.page.screenshot_bytes
    assert calls[0]["url"] == "https://www.tiktok.com/"
    assert calls[0]["title"] == "TikTok"
    assert mcp.page.events == ["screenshot", "url", "title"]
    assert mcp.count("close_profile") == 1


def test_captcha_writes_a_captcha_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый", "второй"], opened_at=_NOW)
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(stop_reason=QueryStopReason.CAPTCHA),
    )
    mcp = FakeMcp()
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.CAPTCHA
    assert result.incident_id == "incident-1"
    assert len(calls) == 1
    assert calls[0]["error_class"] == "captcha"
    assert calls[0]["error"] == "captcha"


def test_unavailable_search_writes_a_search_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    error = SupplierError("поиск недоступен: поле поиска не появилось")
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(stop_reason=QueryStopReason.ERROR, error=error),
    )
    mcp = FakeMcp()
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert result.incident_id == "incident-1"
    assert calls[0]["error_class"] == "search_unavailable"
    assert calls[0]["error"] is error


def test_other_query_error_writes_a_browser_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    error = SupplierError("MCP call failed: POST /dom -> connection error")
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(stop_reason=QueryStopReason.ERROR, error=error),
    )
    mcp = FakeMcp()
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.incident_id == "incident-1"
    assert calls[0]["error_class"] == "browser_error"
    assert calls[0]["error"] is error


def test_extraction_drift_writes_an_incident_with_probe_and_journal_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW, cycle_id=5)
    evidence = ExtractionDrift(
        url="https://www.tiktok.com/search?q=test",
        title="TikTok search",
        probe={
            "url": "https://www.tiktok.com/search?q=test",
            "title": "TikTok search",
            "candidates": [{"href": "https://www.tiktok.com/@alice/video/111"}],
            "card_markers": 1,
            "truncated": False,
        },
        visible_cards=1,
    )
    monkeypatch.setattr(
        module,
        "run_cycle_query",
        lambda *args, **kwargs: QueryOutcome(
            stop_reason=QueryStopReason.EXTRACTION_DRIFT,
            evidence=evidence,
        ),
    )
    mcp = FakeMcp()
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.EXTRACTION_DRIFT
    assert result.error is None
    assert result.incident_id == "incident-1"
    assert len(calls) == 1
    call = calls[0]
    assert call["error_class"] == "extraction_drift"
    assert call["error"] == "видимые карточки страницы не извлечены"
    assert call["url"] == evidence.url
    assert call["title"] == evidence.title
    assert call["probe"] == evidence.probe
    assert call["query_id"] == "5:ru:первый"
    assert call["cycle_id"] == 5
    assert call["screenshot"] == mcp.page.screenshot_bytes
    assert call["metadata"] == {
        "query": "первый",
        "language": "ru",
        "visible_cards": 1,
        "extracted_cards": 0,
    }
    rows = _rows(tmp_path)
    assert rows[0]["stop_reason"] == "extraction_drift"
    assert rows[0]["started_at"] is not None


def test_quiet_outcomes_do_not_write_an_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        module,
        "record_incident",
        lambda **kwargs: calls.append(kwargs) or "incident-1",
    )
    busy = FakeMcp(before=[BrowserSession("profile-1", "partner")])
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)

    busy_result = _collect(tmp_path, monkeypatch, busy)

    assert busy_result.outcome is CollectOutcome.PROFILE_BUSY
    assert busy_result.incident_id is None
    assert calls == []


def test_no_queries_and_deadline_do_not_write_an_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        module,
        "record_incident",
        lambda **kwargs: calls.append(kwargs) or "incident-1",
    )

    no_queries = module.collect_window(
        runtime=make_runtime(),
        settings=_settings(tmp_path),
        supplier_settings=make_supplier_settings(),
        now=_NOW,
    )

    assert no_queries.outcome is CollectOutcome.NO_QUERIES
    assert no_queries.incident_id is None
    assert calls == []

    seed_cycle(tmp_path / _DB, ["первый", "второй"], opened_at=_NOW)
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    deadline = _collect(
        tmp_path,
        monkeypatch,
        FakeMcp(),
        runtime=make_runtime(session=SessionConfig(queries=5, duration=0.0)),
    )

    assert deadline.outcome is CollectOutcome.DEADLINE
    assert deadline.incident_id is None
    assert calls == []


def test_record_failure_does_not_change_the_window_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp()

    def fail_feed(session: object) -> None:
        raise SupplierError("feed did not open")

    def fail_record(**kwargs: object) -> str:
        raise RuntimeError("storage down")

    monkeypatch.setattr(module, "open_feed", fail_feed)
    monkeypatch.setattr(module, "record_incident", fail_record)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert result.incident_id is None
    assert isinstance(result.error, SupplierError)
    assert str(result.error) == "feed did not open"
    assert mcp.count("close_profile") == 1


def test_screenshot_failure_does_not_change_the_window_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cycle(tmp_path / _DB, ["первый"], opened_at=_NOW)
    mcp = FakeMcp()
    mcp.page.fail_evidence = {"screenshot", "url"}

    def fail_feed(session: object) -> None:
        raise SupplierError("feed did not open")

    monkeypatch.setattr(module, "open_feed", fail_feed)
    calls = _capture_incidents(monkeypatch, mcp)

    result = _collect(tmp_path, monkeypatch, mcp)

    assert result.outcome is CollectOutcome.MCP_UNAVAILABLE
    assert result.incident_id == "incident-1"
    assert calls[0]["screenshot"] is None
    assert calls[0]["url"] is None
    assert calls[0]["title"] == "TikTok"
    assert mcp.count("close_profile") == 1
