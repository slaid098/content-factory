"""Hermetic durable-resume tests of the comfy, download and adoption paths."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ComfyError, RentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.server_tracker import PassServerTracker

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_SERVER = {
    "contract_id": "c1",
    "ip": "1.2.3.4",
    "port": 40000,
    "gpu": "L40S",
    "image": "img",
}
_GRAPH = {"1": {"class_type": "TestNode", "inputs": {"value": "1"}}}


class _Port:
    """In-memory durable state port recording every checkpoint."""

    def __init__(self, reject: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self.reject = reject

    def checkpoint(
        self,
        item_key: str,
        state: dict[str, Any],
        *,
        reason: str,
        event: str = "state",
        data: dict[str, Any] | None = None,
    ) -> bool:
        snapshot = copy.deepcopy(state)
        self.calls.append(
            {
                "item_key": item_key,
                "state": snapshot,
                "reason": reason,
                "event": event,
                "data": copy.deepcopy(data),
            }
        )
        if self.reject is not None and self.reject(snapshot):
            return False
        self.state = snapshot
        return True


class _Journal:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self.events.append(("destroying", (server_id, error)))

    def destroyed(self, server_id: str) -> None:
        self.events.append(("destroyed", server_id))

    def lost_by_contract(self, contract_id: str, error: str | None = None) -> None:
        self.events.append(("lost", (contract_id, error)))

    def get_by_contract(self, contract_id: str) -> dict[str, Any]:
        return {"id": f"row-{contract_id}"}


_INSTANCE = {
    "id": "c1",
    "label": "content-factory-generator",
    "ip": "1.2.3.4",
    "port": 40000,
}


class _Provider:
    def __init__(self, label: str = "content-factory-generator") -> None:
        self.instances: dict[str, dict[str, Any]] = {"c1": {**_INSTANCE, "label": label}}
        self.destroyed: list[str] = []

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(str(contract_id))
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)

    def list_instances(self) -> list[dict[str, Any]]:
        return [dict(instance) for instance in self.instances.values()]

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(str(contract_id))
        self.instances.pop(str(contract_id), None)
        return True


class _ComfyClient:
    def __init__(
        self,
        *,
        histories: list[Any] | None = None,
        history_map: dict[str, Any] | None = None,
        submit_errors: list[Exception] | None = None,
        queue_payloads: list[Any] | None = None,
        history_all_payloads: list[Any] | None = None,
        provide_history: bool = True,
        on_stats: Any = None,
    ) -> None:
        self.histories = list(histories or [])
        self.history_map = dict(history_map or {})
        self.submit_errors = list(submit_errors or [])
        self.queue_payloads = list(queue_payloads or [{"queue_running": [], "queue_pending": []}])
        self.history_all_payloads = list(history_all_payloads or [{}])
        self.submitted: list[dict[str, Any]] = []
        self.on_stats = on_stats
        self.closed = False
        if not provide_history:
            self.history = None  # type: ignore[assignment]

    def submit(
        self,
        graph: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        del extra_data
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        self.submitted.append(graph)
        return f"p{len(self.submitted)}"

    def history(self, prompt_id: str) -> Any:
        if self.histories:
            value = self.histories.pop(0)
            return value() if callable(value) else value
        return self.history_map.get(prompt_id)

    def history_all(self) -> dict[str, Any]:
        if len(self.history_all_payloads) > 1:
            return self.history_all_payloads.pop(0)
        return self.history_all_payloads[0]

    def queue(self) -> dict[str, Any]:
        if len(self.queue_payloads) > 1:
            return self.queue_payloads.pop(0)
        return self.queue_payloads[0]

    def system_stats(self) -> dict[str, Any]:
        if self.on_stats is not None:
            return self.on_stats()
        return {"system": {}}

    def close(self) -> None:
        self.closed = True


class _DownloadClient:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.downloads: list[Any] = []
        self.closed = False

    def download(self, output: Any) -> bytes:
        self.downloads.append(output)
        if not self.responses:
            raise AssertionError("download must not run")
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    def system_stats(self) -> dict[str, Any]:
        return {"system": {}}

    def close(self) -> None:
        self.closed = True


def _context(tmp_path: Path, *, state: Any = None, servers: Any = None) -> CubeContext:
    return CubeContext(
        data_dir=tmp_path / "data",
        work_dir=tmp_path / "work",
        state=state,
        servers=servers,
    )


def _history(node: str = "1") -> dict[str, Any]:
    return {
        "outputs": {
            node: {
                "gifs": [
                    {"filename": "out.mp4", "subfolder": "", "type": "output"},
                ]
            }
        }
    }


def _comfy_config() -> dict[str, Any]:
    return {"stages": [{"graph": _GRAPH, "outputs": {"video": "1"}}]}


def _comfy_item(*, state: dict[str, Any] | None = None) -> CubeItem:
    return CubeItem(key="item-1", inputs={"server": dict(_SERVER)}, state=state or {})


def _fingerprint() -> str:
    payload = {
        "contract_id": "c1",
        "graph": _GRAPH,
        "outputs": [["video", "1"]],
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    digest = __import__("hashlib").sha256(text.encode("utf-8")).hexdigest()
    del digest
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def _completed_comfy_state() -> dict[str, Any]:
    import hashlib

    payload = {
        "contract_id": "c1",
        "graph": _GRAPH,
        "outputs": [["video", "1"]],
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "comfy": {
            "contract_id": "c1",
            "stages": {
                "1": {
                    "fingerprint": fingerprint,
                    "status": "completed",
                    "stage": 1,
                    "prompt_id": "p1",
                    "persisted": True,
                    "outputs": {
                        "video": {
                            "filename": "out.mp4",
                            "subfolder": "",
                            "type": "output",
                        }
                    },
                }
            },
        }
    }


def _intent_state() -> dict[str, Any]:
    state = _completed_comfy_state()
    record = state["comfy"]["stages"]["1"]
    record["status"] = "intent"
    record.pop("prompt_id")
    record.pop("outputs")
    state["comfy"]["status"] = "intent"
    return state


def _queue_graph_entry(prompt_id: str = "p1") -> list[Any]:
    return [
        "1",
        prompt_id,
        _GRAPH,
        {"content_factory_item": "item-1"},
        ["1"],
    ]


def test_comfy_durable_persists_intent_prompt_and_completion_in_order(tmp_path: Path) -> None:
    port = _Port()
    client = _ComfyClient(histories=[_history()])

    result = ComfyCube(transport=client).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1
    statuses = [call["state"]["comfy"]["stages"]["1"]["status"] for call in port.calls]
    assert statuses == ["intent", "submitted", "completed"]
    assert port.calls[1]["state"]["comfy"]["stages"]["1"]["prompt_id"] == "p1"
    assert port.calls[1]["data"] == {"stage": 1, "prompt_id": "p1"}
    assert result.outcomes[0].outputs["outputs"]["video"]["filename"] == "out.mp4"


@pytest.mark.parametrize("pending", [False, True])
def test_comfy_durable_resumes_known_prompt_without_submit(
    tmp_path: Path,
    pending: bool,
) -> None:
    state = _completed_comfy_state()
    record = state["comfy"]["stages"]["1"]
    record["status"] = "submitted"
    record.pop("outputs")
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    histories: list[Any] = [None, _history()] if pending else [_history()]
    client = _ComfyClient(
        histories=histories,
        submit_errors=[AssertionError("duplicate submit")],
    )
    result = ComfyCube(
        transport=client,
        clock=lambda: clock[0],
        sleep=sleep,
        poll_interval=1.0,
        job_timeout=10.0,
        health_interval=1000.0,
        attempts=1,
    ).run(
        [_comfy_item(state=copy.deepcopy(state))],
        _comfy_config(),
        context=_context(tmp_path, state=_Port()),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.submitted == []
    assert result.outcomes[0].outputs["outputs"]["video"]["filename"] == "out.mp4"


def test_comfy_durable_intent_adopts_queue_prompt_without_submit(tmp_path: Path) -> None:
    port = _Port()
    client = _ComfyClient(
        queue_payloads=[{"queue_running": [_queue_graph_entry()], "queue_pending": []}],
        history_map={"p1": _history()},
        submit_errors=[AssertionError("duplicate submit")],
    )

    result = ComfyCube(transport=client).run(
        [_comfy_item(state=_intent_state())],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.submitted == []
    assert port.calls[0]["data"] == {"stage": 1, "prompt_id": "p1", "adopted": True}
    assert port.state["comfy"]["stages"]["1"]["prompt_id"] == "p1"


def test_comfy_durable_intent_adopts_completed_history_without_submit(tmp_path: Path) -> None:
    port = _Port()
    history_entry = {
        "prompt": [1, "p1", _GRAPH, {"content_factory_item": "item-1"}, ["1"]],
        "outputs": _history()["outputs"],
    }
    client = _ComfyClient(
        provide_history=False,
        queue_payloads=[{"queue_running": [], "queue_pending": []}],
        history_all_payloads=[{"p1": history_entry}],
        submit_errors=[AssertionError("duplicate submit")],
    )

    result = ComfyCube(transport=client).run(
        [_comfy_item(state=_intent_state())],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.submitted == []
    assert result.outcomes[0].outputs["outputs"]["video"]["filename"] == "out.mp4"


def test_comfy_durable_intent_submits_when_server_has_no_trace(tmp_path: Path) -> None:
    port = _Port()
    client = _ComfyClient(
        queue_payloads=[{"queue_running": [], "queue_pending": []}],
        history_all_payloads=[{}],
        history_map={"p1": _history()},
    )

    result = ComfyCube(transport=client).run(
        [_comfy_item(state=_intent_state())],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1
    assert port.state["comfy"]["stages"]["1"]["status"] == "completed"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError("network down"), CubeOutcomeStatus.RETRY),
        (TimeoutError("slow"), CubeOutcomeStatus.RETRY),
        (ComfyError("ComfyUI: ошибка HTTP 503"), CubeOutcomeStatus.RETRY),
        (ComfyError("ComfyUI: ошибка HTTP 400"), CubeOutcomeStatus.FAILED),
        (ComfyError("ComfyUI: ошибка HTTP 403"), CubeOutcomeStatus.FAILED),
    ],
)
def test_comfy_durable_classifies_submit_failures(
    tmp_path: Path,
    error: Exception,
    expected: CubeOutcomeStatus,
) -> None:
    client = _ComfyClient(submit_errors=[error])
    result = ComfyCube(transport=client, attempts=1).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=_Port()),
    )

    assert result.outcomes[0].status is expected
    assert result.outcomes[0].reason


def test_comfy_durable_transient_history_retries_when_trace_is_present(tmp_path: Path) -> None:
    graph_entry = _queue_graph_entry("p1")
    client = _ComfyClient(
        submit_errors=[],
        histories=[None, _history()],
        queue_payloads=[
            {"queue_running": [], "queue_pending": []},
            {"queue_running": [graph_entry], "queue_pending": []},
        ],
    )
    original_history = client.history
    calls = {"n": 0}

    def flaky_history(prompt_id: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ComfyError("ComfyUI: ошибка HTTP 502")
        return original_history(prompt_id)

    client.history = flaky_history  # type: ignore[method-assign]
    result = ComfyCube(transport=client, attempts=2).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=_Port()),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1


def test_comfy_durable_timeout_with_no_trace_resubmits_once(tmp_path: Path) -> None:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    client = _ComfyClient(
        histories=[],
        history_map={"p2": _history()},
        queue_payloads=[{"queue_running": [], "queue_pending": []}],
        history_all_payloads=[{}],
    )
    result = ComfyCube(
        transport=client,
        clock=lambda: clock[0],
        sleep=sleep,
        attempts=2,
        job_timeout=5.0,
        health_interval=1000.0,
        poll_interval=2.0,
    ).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=_Port()),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 2


def test_comfy_durable_health_loss_marks_journal_lost_and_retries(tmp_path: Path) -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    clock = [0.0]
    stats_calls = {"n": 0}

    def stats() -> dict[str, Any]:
        stats_calls["n"] += 1
        if stats_calls["n"] == 1:
            return {"system": {}}
        provider.instances.pop("c1", None)
        raise RuntimeError("health down")

    client = _ComfyClient(histories=[None], on_stats=stats)
    port = _Port()

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    result = ComfyCube(
        transport=client,
        clock=lambda: clock[0],
        sleep=sleep,
        attempts=1,
        job_timeout=100.0,
        health_interval=10.0,
        health_fail_limit=1,
        poll_interval=1.0,
    ).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=port, servers=tracker),
    )
    tracker.destroy_all()

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert "потерян" in (result.outcomes[0].reason or "")
    assert journal.events[0][0] == "lost"
    assert provider.destroyed == []
    assert tracker.rent_allowed("dating/profile_1") is False
    assert port.state["comfy"]["server_lost"] is True
    assert "server" not in port.state


def test_comfy_durable_health_failure_with_live_instance_keeps_teardown(
    tmp_path: Path,
) -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    clock = [0.0]
    stats_calls = {"n": 0}

    def stats() -> dict[str, Any]:
        stats_calls["n"] += 1
        if stats_calls["n"] == 1:
            return {"system": {}}
        raise RuntimeError("health down")

    client = _ComfyClient(histories=[None], on_stats=stats)

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    result = ComfyCube(
        transport=client,
        clock=lambda: clock[0],
        sleep=sleep,
        attempts=1,
        job_timeout=100.0,
        health_interval=10.0,
        health_fail_limit=1,
        poll_interval=1.0,
    ).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=_Port(), servers=tracker),
    )
    tracker.destroy_all()

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert journal.events[0][0] != "lost"
    assert provider.destroyed == ["c1"]
    assert journal.events[-1] == ("destroyed", "row-1") or journal.events[-1][0] == "destroyed"


def test_comfy_durable_foreign_server_is_failed_without_destroy(tmp_path: Path) -> None:
    provider = _Provider(label="partner")
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    client = _ComfyClient()

    result = ComfyCube(transport=client).run(
        [_comfy_item()],
        _comfy_config(),
        context=_context(tmp_path, state=_Port(), servers=tracker),
    )
    tracker.destroy_all()

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "label" in (result.outcomes[0].reason or "")
    assert client.submitted == []
    assert provider.destroyed == []
    assert tracker.rent_allowed("dating/profile_1") is False


def _download_item(*, state: dict[str, Any] | None = None) -> CubeItem:
    artifact = {
        "filename": "out.mp4",
        "subfolder": "",
        "type": "output",
        "server": dict(_SERVER),
    }
    return CubeItem(key="item-1", inputs={"outputs": {"video": artifact}}, state=state or {})


def _download_config() -> dict[str, Any]:
    return {"outputs": {"video": "out.mp4"}}


def test_download_durable_records_intent_then_atomic_completion(tmp_path: Path) -> None:
    port = _Port()
    client = _DownloadClient(b"video-bytes")
    work_parent = tmp_path / "work"
    work_parent.mkdir(parents=True)
    stale = work_parent / ".dl-stale.tmp"
    stale.write_bytes(b"leftover")

    result = DownloadCube(transport=client).run(
        [_download_item()],
        _download_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    statuses = [call["state"]["downloads"]["video"]["status"] for call in port.calls]
    assert statuses == ["intent", "completed"]
    destination = tmp_path / "work" / "out.mp4"
    assert destination.read_bytes() == b"video-bytes"
    assert not stale.exists()
    record = port.state["downloads"]["video"]
    assert record["sha256"] == hashlib.sha256(b"video-bytes").hexdigest()
    assert record["size"] == len(b"video-bytes")
    assert not [path for path in work_parent.iterdir() if path.name.endswith(".tmp")]


def test_download_durable_recovers_file_written_before_state_update(tmp_path: Path) -> None:
    port = _Port(
        reject=lambda state: state["downloads"]["video"].get("status") == "completed",
    )
    first = DownloadCube(transport=_DownloadClient(b"video-bytes")).run(
        [_download_item()],
        _download_config(),
        context=_context(tmp_path, state=port),
    )

    assert first.outcomes[0].status is CubeOutcomeStatus.RETRY
    destination = tmp_path / "work" / "out.mp4"
    assert destination.read_bytes() == b"video-bytes"
    assert port.state["downloads"]["video"]["status"] == "intent"
    stale = destination.parent / ".dl-left.tmp"
    stale.write_bytes(b"temp")

    second_port = _Port()
    second = DownloadCube(transport=_DownloadClient()).run(
        [_download_item(state=copy.deepcopy(port.state))],
        _download_config(),
        context=_context(tmp_path, state=second_port),
    )

    assert second.outcomes[0].status is CubeOutcomeStatus.OK
    assert second_port.calls[0]["reason"] == "скачивание уже записано"
    assert second_port.state["downloads"]["video"]["status"] == "completed"
    assert not stale.exists()
    assert destination.read_bytes() == b"video-bytes"


def test_download_durable_repeated_acceptance_does_not_rewrite_file(tmp_path: Path) -> None:
    port = _Port()
    first = DownloadCube(transport=_DownloadClient(b"video")).run(
        [_download_item()],
        _download_config(),
        context=_context(tmp_path, state=port),
    )
    assert first.outcomes[0].status is CubeOutcomeStatus.OK
    destination = tmp_path / "work" / "out.mp4"
    before = (destination.stat().st_ino, destination.stat().st_mtime_ns)

    second_port = _Port()
    second = DownloadCube(transport=_DownloadClient()).run(
        [_download_item(state=copy.deepcopy(port.state))],
        _download_config(),
        context=_context(tmp_path, state=second_port),
    )

    assert second.outcomes[0].status is CubeOutcomeStatus.OK
    assert second_port.calls == []
    assert (destination.stat().st_ino, destination.stat().st_mtime_ns) == before
    assert destination.read_bytes() == b"video"


def test_download_durable_intent_with_unchanged_prior_file_downloads_again(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "work" / "out.mp4"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"old")
    first_port = _Port()
    first = DownloadCube(transport=_DownloadClient(TimeoutError("slow"))).run(
        [_download_item()],
        _download_config(),
        context=_context(tmp_path, state=first_port),
    )

    assert first.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert destination.read_bytes() == b"old"
    assert first_port.state["downloads"]["video"]["status"] == "intent"

    second_port = _Port()
    second_client = _DownloadClient(b"new")
    second = DownloadCube(transport=second_client).run(
        [_download_item(state=copy.deepcopy(first_port.state))],
        _download_config(),
        context=_context(tmp_path, state=second_port),
    )

    assert second.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(second_client.downloads) == 1
    assert destination.read_bytes() == b"new"


def test_download_durable_adopts_live_own_server_and_tears_it_down(tmp_path: Path) -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    client = _DownloadClient(b"video")

    result = DownloadCube(transport=client).run(
        [_download_item()],
        _download_config(),
        context=_context(tmp_path, state=_Port(), servers=tracker),
    )
    tracker.destroy_all()

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.downloads) == 1
    assert provider.destroyed == ["c1"]
    assert any(event[0] == "destroyed" for event in journal.events)


def test_download_invalid_config_stays_permanent_even_in_durable_mode(tmp_path: Path) -> None:
    client = _DownloadClient(b"video")
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_download_item()],
            {"outputs": {"video": "../escape.mp4"}},
            context=_context(tmp_path, state=_Port()),
        )
    assert client.downloads == []


def test_comfy_ignores_stale_graphless_queue_prompt_and_submits_own(tmp_path: Path) -> None:
    port = _Port()
    client = _ComfyClient(
        queue_payloads=[{"queue_running": [["1", "stale"]], "queue_pending": []}],
        history_map={"p1": _history()},
    )

    result = ComfyCube(transport=client).run(
        [_comfy_item(state=_intent_state())],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1
    assert port.state["comfy"]["stages"]["1"]["prompt_id"] == "p1"


@pytest.mark.parametrize(
    "outputs",
    [
        {"1": {"gifs": [{"filename": "stale.mp4", "subfolder": "", "type": "output"}]}},
        {"9": {"gifs": [{"filename": "other.mp4", "subfolder": "", "type": "output"}]}},
    ],
)
def test_comfy_ignores_stale_graphless_history_prompt_and_submits_own(
    tmp_path: Path,
    outputs: dict[str, Any],
) -> None:
    port = _Port()
    client = _ComfyClient(
        provide_history=False,
        queue_payloads=[{"queue_running": [], "queue_pending": []}],
        history_all_payloads=[
            {"stale": {"outputs": outputs}},
            {"p1": {"outputs": _history()["outputs"]}},
        ],
    )

    result = ComfyCube(transport=client).run(
        [_comfy_item(state=_intent_state())],
        _comfy_config(),
        context=_context(tmp_path, state=port),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1
    assert result.outcomes[0].outputs["outputs"]["video"]["filename"] == "out.mp4"
    assert port.state["comfy"]["stages"]["1"]["prompt_id"] == "p1"
