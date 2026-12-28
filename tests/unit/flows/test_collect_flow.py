"""Collector flow: one window tick and its flow_runs row."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import make_runtime, make_supplier_settings

from content_factory.config.settings import Settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.flows.collect import flow as module
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.supplier.collect import CollectOutcome, CollectResult
from content_factory.services.supplier import alerting


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    window: object,
) -> None:
    settings = Settings(
        data_dir=data_dir,
        telegram_bot_token=None,
        telegram_chat_id=None,
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "load_runtime_config", lambda path: make_runtime())
    monkeypatch.setattr(module, "load_supplier_settings", lambda: make_supplier_settings())
    if callable(window):
        monkeypatch.setattr(module, "collect_window", window)
    else:
        monkeypatch.setattr(module, "collect_window", lambda **kwargs: window)


def _flow_run(data_dir: Path) -> object:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return connection.execute(
            "SELECT status, taken, produced, skipped, error FROM flow_runs "
            "WHERE flow = 'collect' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()


def test_collect_flow_returns_the_outcome_and_writes_the_counters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(
        monkeypatch,
        tmp_path,
        CollectResult(CollectOutcome.DONE, queries_run=2, skipped=1, stored=3),
    )

    result = module.collect.fn()

    assert result == "done"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "done"
    assert (row["taken"], row["produced"], row["skipped"]) == (2, 3, 1)
    assert row["error"] is None


def test_collect_flow_marks_an_empty_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, tmp_path, CollectResult(CollectOutcome.ENOUGH_STOCK))

    result = module.collect.fn()

    assert result == "enough_stock"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert (row["taken"], row["produced"], row["skipped"]) == (0, 0, 0)


def test_collect_flow_records_a_supplier_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**kwargs: object) -> CollectResult:
        raise SupplierError("no profile")

    _patch(monkeypatch, tmp_path, fail)

    result = module.collect.fn()

    assert result == "supplier_error"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "failed"
    assert row["error"] == "no profile"


def _flow_state(data_dir: Path, flow: str) -> object:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return connection.execute(
            "SELECT paused_until, pause_reason FROM flow_state WHERE flow = ?",
            (flow,),
        ).fetchone()
    finally:
        connection.close()


def _collect_failure(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    error: SupplierError,
) -> list[AlertKind]:
    _patch(
        monkeypatch,
        data_dir,
        CollectResult(CollectOutcome.MCP_UNAVAILABLE, error=error),
    )
    alerts: list[AlertKind] = []
    now = datetime.now(UTC)

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)
    assert module.collect.fn() == "mcp_unavailable"
    return alerts


@pytest.mark.parametrize(
    "message",
    [
        "MCP call failed: POST /api/v1/sessions -> connection error",
        "MCP call failed: POST /api/v1/sessions -> HTTP 429",
        "MCP call failed: POST /api/v1/sessions -> read timeout",
    ],
)
def test_collect_flow_retries_network_and_rate_limit_quietly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    alerts = _collect_failure(monkeypatch, tmp_path, SupplierError(message))

    assert _flow_state(tmp_path, "collect") is None
    assert alerts == []


def test_collect_flow_pauses_an_unavailable_search_for_an_hour(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = _collect_failure(
        monkeypatch,
        tmp_path,
        SupplierError("поиск недоступен: поле поиска не появилось"),
    )

    state = _flow_state(tmp_path, "collect")
    assert state is not None
    assert state["pause_reason"] == "поиск недоступен"
    remaining = datetime.fromisoformat(str(state["paused_until"])) - datetime.now(UTC)
    assert timedelta(minutes=59) < remaining <= timedelta(hours=1)
    assert alerts == [AlertKind.NO_QUERIES]


def test_collect_flow_pauses_a_real_mcp_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = _collect_failure(
        monkeypatch,
        tmp_path,
        SupplierError("MCP call failed: POST /api/v1/sessions -> invalid JSON"),
    )

    state = _flow_state(tmp_path, "collect")
    assert state is not None
    assert state["pause_reason"] == "MCP или BitBrowser недоступен"
    remaining = datetime.fromisoformat(str(state["paused_until"])) - datetime.now(UTC)
    assert timedelta(minutes=14) < remaining <= timedelta(minutes=15)
    assert alerts == [AlertKind.BITBROWSER_UNAVAILABLE]


def test_collect_flow_does_not_invent_an_mcp_pause_without_an_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, tmp_path, CollectResult(CollectOutcome.MCP_UNAVAILABLE))
    alerts: list[AlertKind] = []

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return datetime.now(UTC)

    monkeypatch.setattr(alerting, "send_critical", send)

    assert module.collect.fn() == "mcp_unavailable"

    assert _flow_state(tmp_path, "collect") is None
    assert alerts == []


def test_collect_flow_alerts_extraction_drift_without_a_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id = "20260102T030405000000Z-abcdef12"
    _patch(
        monkeypatch,
        tmp_path,
        CollectResult(
            CollectOutcome.EXTRACTION_DRIFT,
            queries_run=1,
            incident_id=incident_id,
        ),
    )
    alerts: list[tuple[AlertKind, str]] = []

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append((kind, text))
        return datetime.now(UTC)

    monkeypatch.setattr(alerting, "send_critical", send)

    assert module.collect.fn() == "extraction_drift"

    assert _flow_state(tmp_path, "collect") is None
    assert len(alerts) == 1
    assert alerts[0][0] is AlertKind.EXTRACTION_DRIFT
    assert incident_id in alerts[0][1]
    assert "пауза не ставится" in alerts[0][1]


def _alert_texts(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    result: CollectResult,
) -> list[str]:
    """Run one flow result and collect the alert texts it sends."""
    _patch(monkeypatch, data_dir, result)
    texts: list[str] = []
    now = datetime.now(UTC)

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        texts.append(text)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)
    module.collect.fn()
    return texts


def test_alert_starts_with_the_project_without_an_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = _alert_texts(
        monkeypatch,
        tmp_path,
        CollectResult(
            CollectOutcome.MCP_UNAVAILABLE,
            error=SupplierError("поиск недоступен: поле поиска не появилось"),
        ),
    )

    assert len(texts) == 1
    assert texts[0].startswith("Content Factory\n")
    assert texts[0].splitlines()[1] == "причина: поиск недоступен"


def test_alert_names_the_stored_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id = "20260102T030405000000Z-abcdef12"
    texts = _alert_texts(
        monkeypatch,
        tmp_path,
        CollectResult(
            CollectOutcome.MCP_UNAVAILABLE,
            error=SupplierError("поиск недоступен: поле поиска не появилось"),
            incident_id=incident_id,
        ),
    )

    assert len(texts) == 1
    assert texts[0].startswith(f"Content Factory · инцидент {incident_id}\n")


def test_captcha_alert_names_the_stored_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id = "20260102T030405000000Z-abcdef12"
    texts = _alert_texts(
        monkeypatch,
        tmp_path,
        CollectResult(CollectOutcome.CAPTCHA, incident_id=incident_id),
    )

    assert len(texts) == 1
    assert texts[0].startswith(f"Content Factory · инцидент {incident_id}\n")
    assert texts[0].splitlines()[1] == "причина: капча"
