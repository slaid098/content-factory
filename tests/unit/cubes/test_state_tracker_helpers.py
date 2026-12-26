"""Unit tests of durable state ports, checkpoint helpers and pass tracker paths."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.db import production_state
from content_factory.exceptions.cubes import CubeTransientError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.schemas.cubes.durable import TrackedServer
from content_factory.services.cubes import adoption, generator_ports, state
from content_factory.services.cubes._shared import _ServerRef
from content_factory.services.cubes.server_tracker import PassServerTracker

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_REF = _ServerRef(contract_id="c1", ip="1.2.3.4", port=40000)


class _DbStub:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.commits = 0
        self.rollbacks = 0

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        if self.fail:
            raise RuntimeError("db broken")
        return SimpleNamespace(rowcount=1)


def _ctx(tmp_path: Path, **kwargs: Any) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work", **kwargs)


def test_item_state_port_unbound_rollback_commit_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = state.ItemStatePort()
    assert port.checkpoint("item", {}) is False
    row = SimpleNamespace(profile_id="p", variant_id="v", item_key="item", step_id="s")
    connection = _DbStub()
    port.bind(connection, [row], owner="worker", now=_NOW)  # type: ignore[arg-type]
    monkeypatch.setattr(state.queue, "update_state", lambda *a, **k: False)
    assert port.checkpoint("item", {"x": 1}) is False
    assert connection.rollbacks == 1 and connection.commits == 0
    monkeypatch.setattr(state.queue, "update_state", lambda *a, **k: True)
    assert port.checkpoint("item", {"x": 1}, reason="") is True
    assert connection.commits == 1
    monkeypatch.setattr(
        state.queue, "update_state", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(CubeTransientError):
        port.checkpoint("item", {"x": 1})
    assert connection.rollbacks == 2
    port.release()
    assert port.checkpoint("item", {}) is False


def test_load_state_and_checkpoint_port_variants(tmp_path: Path) -> None:
    assert state.load_state(SimpleNamespace(state=[])) == {}  # type: ignore[arg-type]
    source = {"a": {"b": 1}}
    loaded = state.load_state(CubeItem(key="i", state=source))
    loaded["a"]["b"] = 2
    assert source["a"]["b"] == 1
    assert state.checkpoint(_ctx(tmp_path), "i", {"x": 1}, reason="r") is True

    calls: list[dict[str, Any]] = []

    def port(item_key: str, payload: dict[str, Any], *, reason: str, event: str, data: Any) -> bool:
        calls.append(
            {"key": item_key, "payload": payload, "reason": reason, "event": event, "data": data}
        )
        return False

    assert (
        state.checkpoint(_ctx(tmp_path, state=port), "i", {"x": 1}, reason="r", data={"d": 1})
        is False
    )
    assert calls == [
        {
            "key": "i",
            "payload": {"x": 1},
            "reason": "r",
            "event": state.STATE_SAVE_EVENT,
            "data": {"d": 1},
        }
    ]
    assert state.checkpoint(_ctx(tmp_path, state=object()), "i", {}, reason="r") is False


def test_server_ref_helpers_cover_inputs_current_and_clearing(tmp_path: Path) -> None:
    assert state.item_server_ref(
        CubeItem(key="i", inputs={"server": {"contract_id": "c1"}})
    ) == _ServerRef(contract_id="c1")
    assert state.item_server_ref(
        CubeItem(key="i", state={"server": {"contract_id": "c2"}})
    ) == _ServerRef(contract_id="c2")
    assert state.item_server_ref(SimpleNamespace(inputs={}, state=[])) is None  # type: ignore[arg-type]

    assert state.current_server_ref(_ctx(tmp_path)) is None
    broken = SimpleNamespace(current_ref=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert state.current_server_ref(_ctx(tmp_path, servers=broken)) is None
    assert (
        state.current_server_ref(_ctx(tmp_path, servers=SimpleNamespace(current_ref=lambda: None)))
        is None
    )
    assert (
        state.current_server_ref(_ctx(tmp_path, servers=SimpleNamespace(current_ref=lambda: _REF)))
        == _REF
    )
    raw = {"contract_id": "c3", "ip": "1.2.3.4", "port": 40000}
    assert state.current_server_ref(
        _ctx(tmp_path, servers=SimpleNamespace(current_ref=lambda: raw))
    ) == _ServerRef(contract_id="c3", ip="1.2.3.4", port=40000)
    assert (
        state.current_server_ref(_ctx(tmp_path, servers=SimpleNamespace(current_ref=lambda: " ")))
        is None
    )
    assert state.clear_server_state({"server": {}, "contract_id": "c1", "ip": "x", "keep": 1}) == {
        "keep": 1
    }


def test_record_server_delegates_and_tolerates_broken_tracker(tmp_path: Path) -> None:
    state.record_server(_ctx(tmp_path), _REF)
    captured: list[dict[str, Any]] = []

    class _Tracker:
        def _configure(self, **kwargs: Any) -> None:
            if kwargs.get("provider") is not None:
                raise RuntimeError("configure")
            raise RuntimeError("configure")

        def record_link(self, payload: dict[str, Any], **kwargs: Any) -> None:
            captured.append({"payload": payload, **kwargs})

    context = _ctx(tmp_path, servers=_Tracker())
    state.record_server(context, _REF, provider=object(), journal=object(), server_id="row-1")
    assert captured[0]["payload"]["server_id"] == "row-1"
    state.record_server(
        context, {"contract_id": "c2"}, link={"contract_id": "c2"}, server_id="row-2"
    )
    assert captured[1]["payload"] == {"contract_id": "c2"}
    state.record_server(context, None)  # type: ignore[arg-type]
    state.record_server(_ctx(tmp_path, servers=SimpleNamespace(record_link=None)), _REF)


def test_tracker_state_helpers_cover_missing_methods_and_errors(tmp_path: Path) -> None:
    events: list[Any] = []
    tracker = SimpleNamespace(
        _configure=lambda **k: events.append(("configure", k)),
        record_link=lambda payload, **k: events.append(("record", payload, k)),
        record_session=lambda s: events.append(("session", s)),
        block_rent=lambda: events.append("block"),
        forget=lambda c: events.append(("forget", c)),
        is_gone=lambda c: True,
        mark_lost=lambda c, r: True,
    )
    context = _ctx(tmp_path, servers=tracker)
    state.record_session(context, "s1")
    state.record_session(context, None)
    state.record_session(_ctx(tmp_path), "s1")
    state.block_rent(context)
    state.block_rent(_ctx(tmp_path))
    state.forget_server(context, "c1")
    state.forget_server(_ctx(tmp_path), "c1")
    assert state.server_gone(context, "c1") is True
    assert state.server_gone(_ctx(tmp_path), "c1") is False
    assert state.server_gone(_ctx(tmp_path, servers=SimpleNamespace()), "c1") is False
    assert state.mark_server_lost(context, "c1", "lost") is True
    assert state.mark_server_lost(_ctx(tmp_path), "c1", "lost") is False
    assert state.mark_server_lost(_ctx(tmp_path, servers=SimpleNamespace()), "c1", "lost") is False

    broken = SimpleNamespace(
        is_gone=lambda c: (_ for _ in ()).throw(RuntimeError(c)),
        mark_lost=lambda c, r: (_ for _ in ()).throw(RuntimeError(r)),
        forget=lambda c: events.append(("forget", c)),
    )
    assert state.server_gone(_ctx(tmp_path, servers=broken), "c1") is False
    assert state.mark_server_lost(_ctx(tmp_path, servers=broken), "c1", "lost") is False
    assert ("forget", "c1") in events


def test_tracker_provider_and_journal_lookup_fallbacks() -> None:
    provider = SimpleNamespace(name="p")
    journal = SimpleNamespace(name="j")
    tracker = PassServerTracker(provider=provider, journal=journal)
    assert tracker.provider_for("missing") is provider
    assert tracker.journal_for("missing") is journal
    tracker.record_link({"contract_id": "c1"}, provider=None, journal=None)
    assert tracker.provider_for("c1") is provider
    assert tracker.provider_for("c2") is provider
    assert tracker.journal_for("c2") is journal

    other_provider = SimpleNamespace(name="p2")
    other_journal = SimpleNamespace(name="j2")
    tracker._servers["c2"] = TrackedServer(
        link={"contract_id": "c2"},
        provider=other_provider,
        journal=other_journal,
    )
    assert tracker.provider_for("c2") is other_provider
    assert tracker.provider_for("c1") is provider
    assert tracker.journal_for("c2") is other_journal
    bare = PassServerTracker()
    assert bare.provider_for("c1") is None
    assert bare.journal_for("c1") is None
    only_entry = PassServerTracker()
    only_entry.record_link({"contract_id": "c1"}, provider=provider, journal=journal)
    assert only_entry.provider_for("missing") is provider
    assert only_entry.journal_for("missing") is journal
    assert only_entry._provider_of("missing") is provider
    only_entry._configure()
    only_entry._configure(provider=provider, journal=journal)


def test_tracker_track_teardown_and_record_link_edge_paths() -> None:
    tracker = PassServerTracker()
    tracker.track_teardown({"contract_id": " "})
    assert tracker.rent_allowed("p") is True
    tracker.record_session(None)
    session = SimpleNamespace(destroy=lambda: None)
    tracker.record_session(session)
    tracker.record_session(session)
    assert tracker._pending_sessions == [session]
    tracker.record_link({"contract_id": " "}, session=session)
    tracker.track_teardown(_REF.link(full=True), server_id="row-1")
    tracker.track_teardown(_REF.link(full=True), server_id="row-2")
    tracker2 = PassServerTracker()
    tracker2.track_teardown(_REF.link(full=True))
    entry = tracker._tracked("c1")
    assert entry is not None and entry.server_id == "row-1"
    assert tracker.rent_allowed("p") is False
    tracker.record_link(_REF.link(full=True), session=session)
    assert tracker._pending_sessions == []
    tracker.forget("c1")
    assert tracker._tracked("c1") is None
    tracker.record_link(_REF.link(full=True))
    tracker.forget("c1")
    assert tracker.current_ref() is None


def test_tracker_is_gone_and_lost_journal_variants() -> None:
    class _Show:
        def __init__(self, result: Any) -> None:
            self.result = result

        def show_instance(self, contract_id: str) -> Any:
            del contract_id
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

    assert PassServerTracker().is_gone("c1") is False
    assert PassServerTracker().is_gone("c1") is False
    tracker = PassServerTracker()
    assert tracker.is_gone("c1") is False
    tracker._provider = SimpleNamespace()
    assert tracker.is_gone("c1") is False
    tracker._provider = _Show(RuntimeError("Instance not found"))
    assert tracker.is_gone("c1") is True
    tracker._provider = _Show(RuntimeError("temporary"))
    assert tracker.is_gone("c1") is False
    tracker._provider = _Show(None)
    assert tracker.is_gone("c1") is True
    tracker._provider = _Show({"id": "c1"})
    assert tracker.is_gone("c1") is False
    tracker.mark_lost("c1", "lost")
    assert tracker.is_gone("c1") is True
    assert tracker.mark_lost("c1", "lost") is False

    class _BadLostJournal:
        def lost_by_contract(self, *args: Any) -> None:
            raise RuntimeError("lost")

    bad = PassServerTracker(journal=_BadLostJournal())
    assert bad.mark_lost("c1", "lost") is False
    assert PassServerTracker(journal=SimpleNamespace()).mark_lost("c1", "lost") is False


def test_tracker_destroy_all_covers_sessions_and_bad_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = PassServerTracker()
    tracker._pending_sessions.extend(
        [
            SimpleNamespace(),
            SimpleNamespace(destroy=lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
        ]
    )
    tracker.record_link({"contract_id": "c1"})
    tracker._servers["c1"].session = SimpleNamespace(
        destroy=lambda: (_ for _ in ()).throw(RuntimeError("rented"))
    )
    tracker._servers["c1"].server_id = "row-1"
    tracker._servers["c1"].journal = SimpleNamespace(destroying=lambda *a: None)
    tracker._servers["c2"] = TrackedServer(link={"contract_id": "c2"}, session=SimpleNamespace())
    tracker._order.extend(["c1", "c2"])
    tracker.destroy_all()
    assert tracker._pending_sessions == []

    monkeypatch.setattr(adoption, "resolve_default_provider", lambda *a, **k: None)
    no_provider = PassServerTracker()
    no_provider.record_link({"contract_id": "c3"})
    no_provider.destroy_all()

    lost = PassServerTracker(
        provider=SimpleNamespace(show_instance=lambda _c: None), journal=SimpleNamespace()
    )
    lost.record_link({"contract_id": "c4"}, server_id="row-4")
    lost.destroy_all()

    calls: list[tuple[str, str]] = []

    class _Provider:
        def show_instance(self, contract_id: str) -> dict[str, Any]:
            return {"id": contract_id, "label": "content-factory-generator"}

    monkeypatch.setattr(
        generator_ports,
        "destroy_verified",
        lambda p, c, sleep: calls.append((c, str(callable(sleep)))),
    )
    ok = PassServerTracker(provider=_Provider(), sleep=lambda _s: None)
    ok.record_link({"contract_id": "c5"})
    ok.destroy_all()
    assert calls == [("c5", "True")]


def test_tracker_private_journal_and_profile_helpers() -> None:
    class _Session:
        def server_id_for(self, contract_id: str) -> str:
            if contract_id == "bad":
                raise RuntimeError(contract_id)
            return f" {contract_id} "

    from content_factory.services.cubes import server_tracker as tracker_module

    assert tracker_module._session_row_id(SimpleNamespace(), "c1") is None
    assert tracker_module._session_row_id(_Session(), "bad") is None
    assert tracker_module._session_row_id(_Session(), "c1") == "c1"
    assert tracker_module._journal_row_id(None, "c1") is None
    assert (
        tracker_module._journal_row_id(
            SimpleNamespace(get_by_contract=lambda _c: (_ for _ in ()).throw(RuntimeError("x"))),
            "c1",
        )
        is None
    )
    assert (
        tracker_module._journal_row_id(
            SimpleNamespace(get_by_contract=lambda _c: {"id": " row "}), "c1"
        )
        == "row"
    )
    assert (
        tracker_module._journal_row_id(
            SimpleNamespace(get_by_contract=lambda _c: SimpleNamespace(id="row2")), "c1"
        )
        == "row2"
    )
    assert (
        tracker_module._journal_row_id(SimpleNamespace(get_by_contract=lambda _c: None), "c1")
        is None
    )
    assert tracker_module._profile_matches(None, "a") is True
    assert tracker_module._profile_matches("a", None) is True
    assert tracker_module._profile_matches("a", "a") is True
    assert tracker_module._profile_matches("x/a", "a") is True
    assert tracker_module._profile_matches("a", "x/a") is True
    assert tracker_module._profile_matches("a", "b") is False
    assert tracker_module._adopted_owner(SimpleNamespace(), "c1")[0] == "foreign"
    tracker_module._journal_destroying(None, None, "x")
    tracker_module._journal_destroying(SimpleNamespace(), "row", "x")
    tracker_module._journal_destroying(
        SimpleNamespace(destroying=lambda *a: (_ for _ in ()).throw(RuntimeError("x"))), "row", "x"
    )
    tracker_module._journal_destroyed(None, None)
    tracker_module._journal_destroyed(SimpleNamespace(), "row")
    tracker_module._journal_destroyed(
        SimpleNamespace(destroyed=lambda *a: (_ for _ in ()).throw(RuntimeError("x"))), "row"
    )


def test_production_state_active_contracts_skips_broken_and_collects_nested() -> None:
    nested = '{"server":{"contract_id":"c1"},"list":[{"contract_id":"c2"},[{"contract_id":"c3"}]]}'

    class _Rows:
        def fetchall(self) -> list[dict[str, Any]]:
            return [{"state": "{"}, {"state": nested}]

    class _Connection:
        def execute(self, *args: Any, **kwargs: Any) -> _Rows:
            del args, kwargs
            return _Rows()

    assert production_state.active_server_contracts(_Connection(), _NOW) == {"c1", "c2", "c3"}  # type: ignore[arg-type]
    found: set[str] = set()
    production_state._collect_contracts(
        {"contract_id": " ", "nested": ({"contract_id": "x"},)}, found
    )
    assert found == {"x"}


def test_tracker_retains_renews_releases_and_sweeps_the_idle_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _Provider:
        def show_instance(self, contract_id: str) -> dict[str, Any]:
            return {"id": contract_id, "label": "content-factory-generator"}

    monkeypatch.setattr(
        generator_ports,
        "destroy_verified",
        lambda provider, contract_id, sleep: calls.append(contract_id),
    )
    tracker = PassServerTracker(
        provider=_Provider(),
        sleep=lambda _seconds: None,
        wall_clock=lambda: 100.0,
    )
    link = {**_REF.link(full=True), "retain": True}
    tracker.record_link(link, provider=tracker.provider_for("c1"))

    assert tracker.lease.retained() == ("c1",)
    tracker.destroy_all()
    assert calls == []
    assert tracker.lease.retained() == ("c1",)

    assert tracker.lease.allow_renewal("c1", now=200.0, ttl=10) is True
    entry = tracker._tracked("c1")
    assert entry is not None and entry.lease_until == 210.0
    assert tracker.lease.release_idle(now=205.0) == ()
    assert tracker.lease.release_idle(now=211.0) == ("c1",)
    assert calls == ["c1"]
    assert tracker.lease.retained() == ()
    assert tracker.lease.release("c1") is False

    guarded = PassServerTracker(provider=_Provider(), sleep=lambda _seconds: None)
    guarded.record_link({**_REF.link(full=True), "retain": True})
    assert guarded.lease.release_idle(now=10**9, protected={"c1"}) == ()
    assert guarded.lease.release("c1", reason="выходы скачаны") is True
    assert calls == ["c1", "c1"]


def test_state_lease_helpers_delegate_and_tolerate_a_broken_tracker(tmp_path: Path) -> None:
    calls: list[tuple[str, object]] = []
    tracker = SimpleNamespace(
        lease=SimpleNamespace(
            allow_renewal=lambda contract_id, **kwargs: (
                calls.append(("renew", kwargs.get("ttl"))) or True
            ),
            release=lambda contract_id, **kwargs: (
                calls.append(("release", kwargs.get("reason"))) or True
            ),
            release_idle=lambda **kwargs: (
                calls.append(("idle", kwargs.get("protected"))) or ("c1",)
            ),
        )
    )
    context = _ctx(tmp_path, servers=tracker)
    assert state.allow_renewal(context, "c1", ttl=5) is True
    assert state.release_server(context, "c1", reason="download") is True
    assert state.release_idle(context, protected={"c1"}) == ("c1",)
    assert calls == [("renew", 5), ("release", "download"), ("idle", {"c1"})]

    broken = SimpleNamespace(
        lease=SimpleNamespace(
            allow_renewal=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("renew")),
            release=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("release")),
            release_idle=lambda **k: (_ for _ in ()).throw(RuntimeError("idle")),
        )
    )
    broken_context = _ctx(tmp_path, servers=broken)
    assert state.allow_renewal(broken_context, "c1") is False
    assert state.release_server(broken_context, "c1") is False
    assert state.release_idle(broken_context) == ()

    bare = _ctx(tmp_path)
    assert state.allow_renewal(bare, "c1") is False
    assert state.release_server(bare, "c1") is False
    assert state.release_idle(bare) == ()


def test_retire_server_releases_and_rewinds_the_dead_contract(tmp_path: Path) -> None:
    calls: list[tuple[str, str, object]] = []
    tracker = SimpleNamespace(
        lease=SimpleNamespace(
            release=lambda contract_id, **kwargs: (
                calls.append(("release", contract_id, kwargs.get("reason"))) or True
            )
        )
    )
    port = SimpleNamespace(
        rewind_contract=lambda contract_id, **kwargs: (
            calls.append(("rewind", contract_id, kwargs.get("reason"))) or 2
        )
    )
    context = _ctx(tmp_path, servers=tracker, state=port)

    assert state.retire_server(context, "c1", reason="сервер потерян") is True
    assert calls == [
        ("release", "c1", "сервер потерян"),
        ("rewind", "c1", "сервер потерян"),
    ]

    broken = _ctx(
        tmp_path,
        servers=SimpleNamespace(
            lease=SimpleNamespace(release=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        ),
        state=SimpleNamespace(
            rewind_contract=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rewind"))
        ),
    )
    assert state.retire_server(broken, "c1") is False


def test_server_busy_fails_closed_on_an_unreadable_port(tmp_path: Path) -> None:
    assert state.server_busy(_ctx(tmp_path), "c1") is False
    assert (
        state.server_busy(
            _ctx(tmp_path, state=SimpleNamespace(contract_busy=lambda _cid: True)), "c1"
        )
        is True
    )
    broken = _ctx(
        tmp_path,
        state=SimpleNamespace(contract_busy=lambda _cid: (_ for _ in ()).throw(RuntimeError("db"))),
    )
    assert state.server_busy(broken, "c1") is True


def test_item_state_port_contract_busy_excludes_the_claimed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def _fake(connection: Any, contract_id: str, *, exclude: set[tuple[str, str, str]]) -> bool:
        del connection
        seen["contract_id"] = contract_id
        seen["exclude"] = exclude
        return True

    monkeypatch.setattr(state.production_state, "contract_in_use", _fake)
    port = state.ItemStatePort()
    assert port.contract_busy("c1") is False

    row = SimpleNamespace(profile_id="p", variant_id="v", item_key="item", step_id="s")
    port.bind(_DbStub(), [row], owner="worker", now=_NOW)  # type: ignore[arg-type]

    assert port.contract_busy("c1") is True
    assert seen == {"contract_id": "c1", "exclude": {("p", "v", "item")}}


def test_item_state_port_rewinds_and_commits_only_changed_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def _fake(connection: Any, **kwargs: Any) -> int:
        del connection
        calls.append((kwargs["item_key"], kwargs["contract_id"]))
        return 1 if kwargs["item_key"] == "item" else 0

    monkeypatch.setattr(state.queue, "rewind_contract", _fake)
    connection = _DbStub()
    rows = [
        SimpleNamespace(profile_id="p", variant_id="v", item_key=key, step_id="s")
        for key in ("item", "other")
    ]
    port = state.ItemStatePort()
    port.bind(connection, rows, owner="worker", now=_NOW)  # type: ignore[arg-type]

    assert port.rewind_contract("c1", reason="сервер потерян") == 1
    assert connection.commits == 1
    assert calls == [("item", "c1"), ("other", "c1")]
    assert state.ItemStatePort().rewind_contract("c1") == 0


def test_generate_tick_seeds_the_retained_server_and_sweeps_the_idle_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from content_factory.db import generator_runs, generator_servers
    from content_factory.services.steps import generate_tick

    def _row(contract_id: str, *, lease: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=f"row-{contract_id}",
            run_id="worker",
            profile="supplier/h3",
            status=generator_servers.READY,
            contract_id=contract_id,
            ip="1.1.1.1",
            port=40000,
            gpu="RTX 5090",
            image="ghcr.io/example/h3-comfy:1",
            cost_per_hour=1.5,
            created_at="2026-12-21T10:00:00+00:00",
            updated_at="2026-12-21T10:00:00+00:00",
            destroyed_at=None,
            last_error=None,
            lease_until=lease,
        )

    fresh = _row("fresh", lease="2026-12-21T12:30:00+00:00")
    idle = _row("idle", lease="2026-12-21T11:00:00+00:00")
    monkeypatch.setattr(generator_servers, "list_unfinished", lambda connection: [idle, fresh])
    monkeypatch.setattr(generator_runs, "list_unfinished_runs", lambda connection: [])
    monkeypatch.setattr(adoption, "resolve_default_provider", lambda *a, **k: None)
    tracker = PassServerTracker(run_id="worker", wall_clock=lambda: 0.0)

    generate_tick._seed_candidate(object(), tracker, None, "h3", _NOW, set())  # type: ignore[arg-type]

    assert tracker._pass_occupied() is False
    candidate = tracker.take_candidate(profile="supplier/h3")
    assert candidate is not None
    assert candidate.link["contract_id"] == "fresh"
    assert candidate.link["retain"] is True
    assert [contract_id for contract_id, _entry in tracker._cleanup] == ["idle"]
    tracker.destroy_all()
    assert tracker._cleanup == []
