"""The query planning flow: ordered steps, pause and alert text."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr
from tests.unit.supplier.supplier_helpers import make_runtime, seed_cycle

from content_factory.config.settings import QueryGeneratorSettings, Settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.exceptions.supplier import LlmError
from content_factory.flows.queries import flow as module
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.supplier.query import QueryBatch
from content_factory.schemas.supplier.runtime import CycleQuery
from content_factory.services.supplier import alerting, querygen
from content_factory.services.supplier import queries_tick as tick
from content_factory.services.supplier.cycles import close_cycle, open_cycle
from content_factory.services.supplier.query_journal import record_cycle_query


def _query_settings() -> QueryGeneratorSettings:
    """Build generator settings without touching the host environment."""
    return QueryGeneratorSettings(
        OPENAI_API_KEY=SecretStr("key"),
        OPENAI_BASE_URL="https://llm.test/v1",
        timeout_seconds=5,
        cooldown_days=7,
        retire_after=3,
    )


def _patch_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    plan: dict[str, int] | None = None,
    batch: int = 20,
) -> None:
    """Route the flow to a temporary data root and a fixed production plan."""
    settings = Settings(data_dir=tmp_path)
    runtime = make_runtime()
    runtime = replace(runtime, run=replace(runtime.run, batch=batch))
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "load_runtime_config", lambda path: runtime)
    monkeypatch.setattr(module, "load_query_settings", _query_settings)
    monkeypatch.setattr(tick, "count_general_stock", lambda *args, **kwargs: {"ru": 0})
    monkeypatch.setattr(
        tick,
        "plan_production",
        lambda *args, **kwargs: {"ru": 5} if plan is None else plan,
    )


def _db(tmp_path: Path) -> Path:
    return tmp_path / DB_DIR / DB_FILENAME


def _closed_cycle(
    db_path: Path,
    cycle_id: int,
    closed_at: datetime,
    *,
    downloaded: int = 0,
    stop_reason: str = "done",
) -> None:
    """Seed one closed cycle whose only query already ran."""
    seed_cycle(
        db_path,
        [f"запрос-{cycle_id}"],
        opened_at=closed_at - timedelta(hours=1),
        cycle_id=cycle_id,
        status="closed",
    )
    connection = connect(db_path)
    try:
        connection.execute(
            """
            UPDATE supplier_cycle_queries
            SET finished_at = ?, links = 10, stored = 1, browser_seconds = 60,
                stop_reason = ?
            WHERE cycle_id = ?
            """,
            (closed_at.isoformat(), stop_reason, cycle_id),
        )
        connection.execute(
            "UPDATE supplier_cycles SET closed_at = ? WHERE id = ?",
            (closed_at.isoformat(), cycle_id),
        )
        if downloaded:
            connection.execute(
                """
                INSERT INTO videos (
                    video_id, language, url, author, query, status, cycle_id,
                    discovered_at, updated_at
                ) VALUES (?, 'ru', ?, ?, ?, 'downloaded', ?, ?, ?)
                """,
                (
                    f"video-{cycle_id}",
                    f"https://www.tiktok.com/@author-{cycle_id}/video/{cycle_id}",
                    f"author-{cycle_id}",
                    f"запрос-{cycle_id}",
                    cycle_id,
                    closed_at.isoformat(),
                    closed_at.isoformat(),
                ),
            )
        connection.commit()
    finally:
        connection.close()


def _ready_cycle(db_path: Path, cycle_id: int, opened_at: datetime) -> None:
    """Seed one open cycle whose only query already finished."""
    seed_cycle(db_path, [f"запрос-{cycle_id}"], opened_at=opened_at, cycle_id=cycle_id)
    connection = connect(db_path)
    try:
        connection.execute(
            """
            UPDATE supplier_cycle_queries
            SET finished_at = ?, links = 10, stored = 1, browser_seconds = 60,
                stop_reason = 'done'
            WHERE cycle_id = ?
            """,
            ((opened_at + timedelta(minutes=5)).isoformat(), cycle_id),
        )
        connection.commit()
    finally:
        connection.close()


def _two_judged_cycles(db_path: Path, queries: list[str]) -> int:
    """Seed two closed cycles where every query has one finished run."""
    now = datetime.now(UTC)
    cycle_id = 0
    for index in range(2):
        moment = now - timedelta(days=2 - index)
        cycle_id = open_cycle(db_path, "ru", queries, now=moment)
        for position, query in enumerate(queries):
            record_cycle_query(
                db_path,
                CycleQuery(
                    cycle_id=cycle_id,
                    language="ru",
                    query=query,
                    position=position + 1,
                    started_at=None,
                    finished_at=None,
                    links=0,
                    dups=0,
                    stored=0,
                    browser_seconds=0.0,
                    stop_reason=None,
                ),
                started_at=moment,
                now=moment + timedelta(seconds=position),
                links=40,
                dups=0,
                stored=50 - position,
                browser_seconds=60.0,
                stop_reason="done",
            )
        close_cycle(db_path, cycle_id, now=moment + timedelta(minutes=5))
    return cycle_id


def _flow_run(tmp_path: Path) -> object:
    connection = connect(_db(tmp_path))
    try:
        return connection.execute(
            "SELECT status, taken, produced, error FROM flow_runs "
            "WHERE flow = 'queries' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()


def _flow_state(tmp_path: Path, flow: str) -> object:
    connection = connect(_db(tmp_path))
    try:
        return connection.execute(
            "SELECT paused_until, pause_reason FROM flow_state WHERE flow = ?",
            (flow,),
        ).fetchone()
    finally:
        connection.close()


def _cycles(tmp_path: Path) -> list[object]:
    connection = connect(_db(tmp_path))
    try:
        return connection.execute("SELECT id, status FROM supplier_cycles ORDER BY id").fetchall()
    finally:
        connection.close()


def test_enough_stock_ends_the_tick_without_a_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path, plan={})

    result = module.queries.fn()

    assert result == "enough_stock"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert _cycles(tmp_path) == []


def test_enough_stock_still_closes_and_analyses_a_ready_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path, plan={})
    _ready_cycle(_db(tmp_path), 1, datetime.now(UTC) - timedelta(hours=1))

    result = module.queries.fn()

    assert result == "enough_stock"
    assert [(item["id"], item["status"]) for item in _cycles(tmp_path)] == [(1, "analysed")]


def test_an_open_cycle_ends_the_tick_without_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    seed_cycle(
        _db(tmp_path),
        ["первый", "второй"],
        opened_at=datetime.now(UTC),
        cycle_id=1,
    )

    def fail(*args: object, **kwargs: object) -> QueryBatch:
        raise AssertionError("the model must not be called while a cycle is open")

    monkeypatch.setattr(tick, "generate_cycle_queries", fail)

    result = module.queries.fn()

    assert result == "cycle_open"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert [item["status"] for item in _cycles(tmp_path)] == ["open"]


def test_a_starter_batch_opens_the_first_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, object]],
) -> None:
    _patch_flow(monkeypatch, tmp_path, batch=100)
    calls: list[dict[str, object]] = []

    def generate(
        language: str,
        count: int,
        recent: object,
        stats: object,
        settings: object,
        *,
        starter: bool,
    ) -> QueryBatch:
        calls.append(
            {
                "language": language,
                "count": count,
                "recent": recent,
                "stats": stats,
                "starter": starter,
            }
        )
        return QueryBatch(("работа дома", "йога", "финансы"), "стартовые темы")

    monkeypatch.setattr(tick, "generate_cycle_queries", generate)
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    result = module.queries.fn()

    assert result == "started"
    assert calls[0]["starter"] is True
    assert calls[0]["count"] == 10
    assert calls[0]["stats"] == []
    cycles = _cycles(tmp_path)
    assert [(item["id"], item["status"]) for item in cycles] == [(1, "open")]
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "done"
    assert (row["taken"], row["produced"]) == (3, 1)
    messages = " ".join(str(record["message"]) for record in log_records)
    assert "стартовые темы" in messages


def test_plan_queries_asks_for_four_when_six_survive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = _db(tmp_path)
    queries = [f"тема-{index}" for index in range(10)]
    cycle_id = _two_judged_cycles(db_path, queries)
    connection = connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO videos (
                video_id, language, url, author, query, status, cycle_id,
                discovered_at, updated_at
            ) VALUES ('video-1', 'ru', ?, 'author', 'тема-0', 'downloaded', ?, ?, ?)
            """,
            (
                "https://www.tiktok.com/@author/video/video-1",
                cycle_id,
                datetime.now(UTC).isoformat(),
                datetime.now(UTC).isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[int] = []

    def generate(
        language: str,
        count: int,
        recent: object,
        stats: object,
        settings: object,
        *,
        starter: bool,
    ) -> QueryBatch:
        calls.append(count)
        return QueryBatch(tuple(f"новая-{index}" for index in range(count)), "")

    monkeypatch.setattr(tick, "generate_cycle_queries", generate)
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    planned, starter, _, selected = tick._plan_queries(
        db_path,
        "ru",
        _query_settings(),
        datetime.now(UTC),
    )

    assert starter is False
    assert selected == 6
    assert calls == [4]
    assert len(planned) == 10


def test_a_long_model_answer_is_capped_at_the_cycle_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    db_path = _db(tmp_path)
    queries = [f"тема-{index}" for index in range(10)]
    cycle_id = _two_judged_cycles(db_path, queries)
    connection = connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO videos (
                video_id, language, url, author, query, status, cycle_id,
                discovered_at, updated_at
            ) VALUES ('video-1', 'ru', ?, 'author', 'тема-0', 'downloaded', ?, ?, ?)
            """,
            (
                "https://www.tiktok.com/@author/video/video-1",
                cycle_id,
                datetime.now(UTC).isoformat(),
                datetime.now(UTC).isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    def generate(
        language: str,
        count: int,
        recent: object,
        stats: object,
        settings: object,
        *,
        starter: bool,
    ) -> QueryBatch:
        return QueryBatch(tuple(f"новая-{index}" for index in range(8)), "")

    monkeypatch.setattr(tick, "generate_cycle_queries", generate)
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    result = module.queries.fn()

    assert result == "opened"
    connection = connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT COUNT(*) AS total
            FROM supplier_cycle_queries AS q
            JOIN supplier_cycles AS c ON c.id = q.cycle_id
            WHERE c.status = 'open'
            """
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert row["total"] == tick._CYCLE_BATCH


def test_a_short_batch_still_opens_the_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(
        tick,
        "generate_cycle_queries",
        lambda *args, **kwargs: QueryBatch(("дом", "работа", "спорт"), ""),
    )
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: ["дом", "спорт"],
    )

    result = module.queries.fn()

    assert result == "started"
    connection = connect(_db(tmp_path))
    try:
        count = connection.execute(
            "SELECT COUNT(*) AS total FROM supplier_cycle_queries WHERE cycle_id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert count is not None
    assert count["total"] == 2


def test_three_zero_cycles_pause_both_steps_and_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    now = datetime.now(UTC)
    for index in range(3):
        _closed_cycle(
            _db(tmp_path),
            index + 1,
            now - timedelta(hours=3 - index),
        )
    alerts: list[dict[str, object]] = []

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append({"kind": kind, "text": text, **kwargs})
        return now

    monkeypatch.setattr(alerting, "send_critical", send)

    def fail(*args: object, **kwargs: object) -> QueryBatch:
        raise AssertionError("a zero streak must not generate queries")

    monkeypatch.setattr(tick, "generate_cycle_queries", fail)

    result = module.queries.fn()

    assert result == "zero_pause"
    state = _flow_state(tmp_path, "queries")
    collect = _flow_state(tmp_path, "collect")
    assert state is not None and collect is not None
    assert state["paused_until"] is not None
    assert collect["paused_until"] is not None
    assert alerts[0]["kind"] is AlertKind.ZERO_PRODUCTION
    text = str(alerts[0]["text"])
    assert "причина:" in text
    assert "последний успех:" in text
    assert "дельта:" in text
    assert "следующий запуск:" in text

    assert module.queries.fn() == "paused"


def test_three_drift_cycles_do_not_pause_both_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    now = datetime.now(UTC)
    for index in range(3):
        _closed_cycle(
            _db(tmp_path),
            index + 1,
            now - timedelta(hours=3 - index),
            stop_reason="extraction_drift",
        )
    alerts: list[AlertKind] = []

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)
    monkeypatch.setattr(
        tick,
        "generate_cycle_queries",
        lambda *args, **kwargs: QueryBatch(("новый", "старт", "тема"), ""),
    )
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    result = module.queries.fn()

    assert result == "started"
    assert _flow_state(tmp_path, "queries") is None
    assert _flow_state(tmp_path, "collect") is None
    assert alerts == []


def test_zero_pause_is_not_repeated_after_it_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    now = datetime.now(UTC)
    for index in range(3):
        _closed_cycle(
            _db(tmp_path),
            index + 1,
            now - timedelta(hours=3 - index),
        )
    monkeypatch.setattr(alerting, "send_critical", lambda *args, **kwargs: now)

    module.queries.fn()

    connection = connect(_db(tmp_path))
    try:
        connection.execute(
            "UPDATE flow_state SET paused_until = ? WHERE flow = 'queries'",
            ((now - timedelta(minutes=1)).isoformat(),),
        )
        connection.commit()
    finally:
        connection.close()

    monkeypatch.setattr(
        tick,
        "generate_cycle_queries",
        lambda *args, **kwargs: QueryBatch(("новый", "старт", "тема"), ""),
    )
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    assert module.queries.fn() == "started"


def test_no_valid_queries_alerts_without_a_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(
        tick,
        "generate_cycle_queries",
        lambda *args, **kwargs: QueryBatch((), ""),
    )
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: [],
    )
    alerts: list[AlertKind] = []

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return datetime.now(UTC)

    monkeypatch.setattr(alerting, "send_critical", send)

    result = module.queries.fn()

    assert result == "no_queries"
    assert alerts == [AlertKind.NO_QUERIES]
    assert _flow_state(tmp_path, "queries") is None
    assert _cycles(tmp_path) == []


def test_an_open_cycle_of_a_saturated_language_does_not_block_a_deficit_language(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    seed_cycle(
        _db(tmp_path),
        ["насыщенный язык"],
        opened_at=datetime.now(UTC) - timedelta(hours=1),
        cycle_id=1,
        language="en",
    )
    generated: list[str] = []

    def generate(
        language: str,
        count: int,
        recent: object,
        stats: object,
        settings: object,
        *,
        starter: bool,
    ) -> QueryBatch:
        generated.append(language)
        return QueryBatch(("first", "second", "third"), "")

    monkeypatch.setattr(tick, "generate_cycle_queries", generate)
    monkeypatch.setattr(
        tick,
        "validate_queries",
        lambda language, queries, recent, settings: list(queries),
    )

    result = module.queries.fn()

    assert result == "started"
    assert generated == ["ru"]
    assert [(item["id"], item["status"]) for item in _cycles(tmp_path)] == [
        (1, "open"),
        (2, "open"),
    ]


def test_transient_llm_error_is_an_empty_tick_without_pause_or_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)

    def fail(*args: object, **kwargs: object) -> QueryBatch:
        raise LlmError("LLM временно недоступен или не ответил вовремя")

    monkeypatch.setattr(tick, "generate_cycle_queries", fail)
    alerts: list[AlertKind] = []
    now = datetime.now(UTC)

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)

    result = module.queries.fn()

    assert result == "llm_error"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert row["error"] is None
    assert _flow_state(tmp_path, "queries") is None
    assert alerts == []


def test_bad_shape_querygen_answer_is_an_empty_tick_without_pause_or_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(
        querygen,
        "chat_json",
        lambda *args, **kwargs: {"analysis": "только анализ"},
    )
    alerts: list[AlertKind] = []
    now = datetime.now(UTC)

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)

    result = module.queries.fn()

    assert result == "llm_error"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert row["error"] is None
    assert _flow_state(tmp_path, "queries") is None
    assert alerts == []
    assert _cycles(tmp_path) == []


def test_llm_failure_leaves_the_cycle_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_flow(monkeypatch, tmp_path)

    def fail(*args: object, **kwargs: object) -> QueryBatch:
        raise LlmError("offline")

    monkeypatch.setattr(tick, "generate_cycle_queries", fail)

    result = module.queries.fn()

    assert result == "llm_error"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "failed"
    assert row["error"] == "offline"
    assert _cycles(tmp_path) == []
