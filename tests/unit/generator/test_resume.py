"""Resume of unfinished generator runs from the journal."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageFont
from tests.unit.generator.helpers import make_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_runs, generator_servers
from content_factory.db.connection import connect
from content_factory.db.generator_prompts import load_prompt
from content_factory.db.run_journal import RunJournalWriter
from content_factory.exceptions.generator import RentError
from content_factory.schemas.generator.journal import JournalPlanItem
from content_factory.schemas.generator.prompt import ScenePrompt
from content_factory.schemas.generator.run import RunReport
from content_factory.schemas.generator.server import ServerConnection, ServerInfo
from content_factory.services.generator import comfy, load_profile, postprocess, resume
from content_factory.utils.run_id import profile_run_dir

_RUN_ID = "20260101T000000Z"
_PROFILE = "dating/profile_2"
_PROFILE_B = "dating/profile_3"
_SLUG = "dating_profile_2"
_SLUG_B = "dating_profile_3"
_FILE = f"{_SLUG}_{_RUN_ID}_001.mp4"
_FILE_B = f"{_SLUG_B}_{_RUN_ID}_001.mp4"
_PHOTO = f"{_SLUG}_{_RUN_ID}_001.jpg"
_AUDIO = "audio-track.mp3"
_NOW = "2026-01-01T00:00:00+00:00"


def _settings(tmp_path: Path) -> GeneratorSettings:
    return GeneratorSettings(output_dir=tmp_path / "generated", safety_enabled=False)


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / DB_DIR / DB_FILENAME


def _journal(tmp_path: Path) -> RunJournalWriter:
    return RunJournalWriter(_db_path(tmp_path))


def _connection(tmp_path: Path):
    return connect(_db_path(tmp_path))


def _item(
    file: str,
    *,
    profile: str = _PROFILE,
    producer: str = "vast",
    type: str = "video",
    look_id: str | None = "c01",
    seed: int | None = 7,
    frames: int | None = 119,
) -> JournalPlanItem:
    return JournalPlanItem(
        profile=profile,
        file=file,
        producer=producer,
        type=type,
        look_id=look_id,
        seed=seed,
        frames=frames,
    )


def _start_run(
    tmp_path: Path,
    items: tuple[JournalPlanItem, ...] = (),
    *,
    content_type: str | None = "video",
    count: int = 1,
    profiles: tuple[str, ...] = (_PROFILE,),
) -> None:
    connection = _connection(tmp_path)
    try:
        generator_runs.insert_run(
            connection,
            run_id=_RUN_ID,
            profiles=profiles,
            count=count,
            content_type=content_type,
            now=_NOW,
        )
        if items:
            generator_runs.insert_plan(connection, _RUN_ID, items, _NOW)
        connection.commit()
    finally:
        connection.close()


def _ready_server(
    tmp_path: Path,
    *,
    server_id: str = "s1",
    profile: str = _PROFILE,
    contract_id: str = "c1",
) -> str:
    connection = _connection(tmp_path)
    try:
        generator_servers.insert_renting(
            connection,
            server_id=server_id,
            run_id=_RUN_ID,
            profile=profile,
            gpu="L40S",
            image="image",
            cost_per_hour=0.5,
            now=_NOW,
        )
        generator_servers.bind_contract(connection, server_id, contract_id, _NOW)
        generator_servers.mark_ready(
            connection,
            server_id,
            ip="127.0.0.1",
            port=8188,
            gpu="L40S",
            image="image",
            cost_per_hour=0.5,
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()
    return server_id


def _destroy_server(tmp_path: Path, server_id: str) -> None:
    connection = _connection(tmp_path)
    try:
        generator_servers.mark_destroyed(connection, server_id, _NOW)
        connection.commit()
    finally:
        connection.close()


def _run_row(tmp_path: Path) -> generator_runs.GeneratorRunRow:
    connection = _connection(tmp_path)
    try:
        row = generator_runs.get_run(connection, _RUN_ID)
    finally:
        connection.close()
    assert row is not None
    return row


def _item_rows(tmp_path: Path) -> list[generator_runs.GeneratorItemRow]:
    connection = _connection(tmp_path)
    try:
        return generator_runs.list_items(connection, _RUN_ID)
    finally:
        connection.close()


def _run_dir(tmp_path: Path) -> Path:
    return profile_run_dir(_settings(tmp_path).output_dir, "ru", _SLUG, _RUN_ID)


def _patch_font(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the fixture font file with a real built-in font."""
    monkeypatch.setattr(
        postprocess.overlay,
        "_load_font",
        lambda path, size: ImageFont.load_default(size=size),
    )


class _ForbiddenWriter:
    """Text model fake that fails when the saved text is ignored."""

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt, user_prompt
        raise AssertionError("a saved text must be reused")


class _Provider:
    """In-memory Vast.ai account that never rents and records teardowns."""

    def __init__(self, instances: list[str] | None = None) -> None:
        self.instances = {contract: {"id": contract} for contract in instances or []}
        self.queries = 0
        self.destroyed: list[str] = []
        self.created: list[dict[str, Any]] = []

    def list_instances(self) -> list[dict[str, Any]]:
        self.queries += 1
        return [dict(instance) for instance in self.instances.values()]

    def create_instance(self, config: dict[str, Any]) -> str:
        self.created.append(dict(config))
        raise AssertionError("resume must not rent a second server")

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        del query
        raise AssertionError("resume must not rent a second server")

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(contract_id)
        self.instances.pop(contract_id, None)
        return True

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(contract_id)
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)


class _Transport:
    """ComfyUI transport with a controllable history and queue."""

    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.history_map: dict[str, dict[str, Any]] = {}
        self.queue_payload: dict[str, Any] = {}
        self.closed = False

    def submit(self, workflow: dict[str, Any]) -> str:
        prompt = f"prompt-{len(self.submitted) + 1}"
        self.submitted.append(prompt)
        prefix = str(workflow.get("15", {}).get("inputs", {}).get("filename_prefix") or prompt)
        self.history_map[prompt] = _history(f"{prefix}.mp4")
        return prompt

    def history(self, prompt_id: str) -> dict[str, Any] | None:
        return self.history_map.get(prompt_id)

    def history_all(self) -> dict[str, Any]:
        return dict(self.history_map)

    def queue(self) -> dict[str, Any]:
        return dict(self.queue_payload)

    def system_stats(self) -> dict[str, Any]:
        return {"system": {}}

    def download(self, output: Any) -> bytes:
        del output
        return b"video"

    def close(self) -> None:
        self.closed = True


def _history(filename: str) -> dict[str, Any]:
    return {
        "outputs": {"15": {"gifs": [{"filename": filename, "subfolder": "", "type": "output"}]}}
    }


class _Session:
    """Rental fake that opens one ready server and records its teardown."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self.opened = 0
        self.destroyed = 0

    def open(self) -> ServerInfo:
        self.opened += 1
        return ServerInfo(
            connection=ServerConnection(
                contract_id="c-rent",
                ip="127.0.0.1",
                port=8188,
                gpu="L40S",
                image="image",
            ),
            cost_per_hour=0.5,
        )

    def destroy(self) -> None:
        self.destroyed += 1


def _patch_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the ffmpeg download step with a plain file write."""
    monkeypatch.setattr(comfy, "_store_video", lambda path, content: path.write_bytes(content))


def _resume(
    tmp_path: Path,
    *,
    provider: _Provider,
    client_factory: Any,
) -> list[resume.RunOutcome]:
    connection = _connection(tmp_path)
    try:
        return resume.resume_unfinished(
            connection,
            data_dir=tmp_path,
            settings=_settings(tmp_path),
            provider=provider,  # type: ignore[arg-type]
            journal=_journal(tmp_path),
            client_factory=client_factory,
            rng=random.Random(1),
        )
    finally:
        connection.close()


def test_plan_is_rebuilt_and_the_live_server_finishes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path)
    _ready_server(tmp_path)
    transport = _Transport()
    provider = _Provider(["c1"])
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: transport,
    )

    assert [(item.run_id, item.status, item.generated) for item in outcomes] == [
        (_RUN_ID, "done", 1)
    ]
    rows = _item_rows(tmp_path)
    assert [(row.file, row.status) for row in rows] == [(_FILE, "downloaded")]
    assert rows[0].prompt_id == "prompt-1"
    assert rows[0].source_path == str(_run_dir(tmp_path) / "source" / _FILE)
    assert rows[0].final_path is None
    assert transport.submitted == ["prompt-1"]
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert _run_row(tmp_path).status == "done"


def test_prompt_found_in_history_is_downloaded_without_resubmission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    _ready_server(tmp_path)
    transport = _Transport()
    transport.history_map["p1"] = _history(_FILE)
    provider = _Provider(["c1"])
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    assert transport.submitted == []
    rows = _item_rows(tmp_path)
    assert rows[0].prompt_id == "p1"
    assert rows[0].status == "downloaded"
    assert Path(rows[0].source_path or "").is_file()
    connection = _connection(tmp_path)
    try:
        assert load_prompt(connection, _RUN_ID, _PROFILE, _FILE, 1) is None
    finally:
        connection.close()


def test_adopted_prompt_saves_the_graph_scene_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    _ready_server(tmp_path)
    transport = _Transport()
    graph = {
        "8": {"inputs": {"text": "adopted scene"}},
        "9": {"inputs": {"text": "low quality"}},
        "11": {"inputs": {"seed": 9001}},
    }
    history = _history(_FILE)
    history["prompt"] = [1, "p1", graph, {}, {}]
    transport.history_map["p1"] = history
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(["c1"]),
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    connection = _connection(tmp_path)
    try:
        prompt = load_prompt(connection, _RUN_ID, _PROFILE, _FILE, 1)
    finally:
        connection.close()
    assert prompt is not None
    assert prompt.prompt_id == "p1"
    assert prompt.look_id == "c01"
    assert prompt.prompt == "adopted scene"
    assert prompt.negative_prompt == "low quality"
    assert prompt.seed == 9001


def test_prompt_attempts_are_kept_and_the_first_save_wins(tmp_path: Path) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    journal = _journal(tmp_path)
    journal.submitted(
        _RUN_ID,
        _PROFILE,
        _FILE,
        "p1",
        1,
        "c1",
        scene=ScenePrompt("first", None, 11),
        look_id="c01",
    )
    journal.submitted(
        _RUN_ID,
        _PROFILE,
        _FILE,
        "p1",
        1,
        "c1",
        scene=ScenePrompt("overwritten", "negative", 99),
        look_id="c01",
    )
    journal.submitted(
        _RUN_ID,
        _PROFILE,
        _FILE,
        "p2",
        2,
        "c1",
        scene=ScenePrompt("second", "blurry", 22),
        look_id="c01",
    )

    connection = _connection(tmp_path)
    try:
        first = load_prompt(connection, _RUN_ID, _PROFILE, _FILE, 1)
        second = load_prompt(connection, _RUN_ID, _PROFILE, _FILE, 2)
    finally:
        connection.close()

    assert first is not None and first.prompt == "first"
    assert first.negative_prompt is None
    assert first.seed == 11
    assert second is not None and second.prompt == "second"
    assert second.negative_prompt == "blurry"
    assert second.seed == 22


def test_resume_download_moves_the_rotation_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE, look_id="c01"),))
    _ready_server(tmp_path)
    transport = _Transport()
    transport.history_map["p1"] = _history(_FILE)
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(["c1"]),
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    cursor = _settings(tmp_path).output_dir / "ru" / _SLUG / "rotation.json"
    payload = json.loads(cursor.read_text(encoding="utf-8"))
    assert payload["last_look_id"] == "c01"
    assert payload["run_id"] == _RUN_ID


def test_done_item_moves_the_cursor_past_an_earlier_downloaded_item(
    tmp_path: Path,
) -> None:
    make_profile(tmp_path / "profiles")
    done_file = _FILE
    downloaded_file = f"{_SLUG}_{_RUN_ID}_002.mp4"
    _start_run(
        tmp_path,
        (
            _item(done_file, look_id="c03"),
            _item(downloaded_file, look_id="c02"),
        ),
        count=2,
    )
    _journal(tmp_path).published(_RUN_ID, _PROFILE, done_file)
    source = _run_dir(tmp_path) / "source" / downloaded_file
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, downloaded_file, str(source))
    cursor = _settings(tmp_path).output_dir / "ru" / _SLUG / "rotation.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text(
        json.dumps({"last_look_id": "c01", "run_id": "old-run", "updated_at": _NOW}),
        encoding="utf-8",
    )

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "done"
    assert json.loads(cursor.read_text(encoding="utf-8"))["last_look_id"] == "c03"


def test_lost_prompt_is_resubmitted_with_the_next_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    _ready_server(tmp_path)
    _journal(tmp_path).submitted(_RUN_ID, _PROFILE, _FILE, "gone", 2, "c1")
    transport = _Transport()
    provider = _Provider(["c1"])
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    assert transport.submitted == ["prompt-1"]
    row = _item_rows(tmp_path)[0]
    assert row.status == "downloaded"
    assert row.attempt == 3


def test_missing_downloaded_source_is_requeued_and_found_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    source = _run_dir(tmp_path) / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    source.unlink()
    _ready_server(tmp_path)
    transport = _Transport()
    transport.history_map["p1"] = _history(_FILE)
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(["c1"]),
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    assert transport.submitted == []
    row = _item_rows(tmp_path)[0]
    assert row.status == "downloaded"
    assert row.source_path == str(source)
    assert source.is_file()


def test_run_without_a_server_rents_one_and_generates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    transport = _Transport()
    session = _Session()
    _patch_store(monkeypatch)

    def session_factory(*args: Any, **kwargs: Any) -> _Session:
        del args, kwargs
        return session

    monkeypatch.setattr(resume, "VastSession", session_factory)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    assert transport.submitted == ["prompt-1"]
    assert (session.opened, session.destroyed) == (1, 1)
    assert _item_rows(tmp_path)[0].status == "downloaded"


def test_pending_items_of_a_profile_without_a_server_stay_off_another_profile_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    make_profile(tmp_path / "profiles", name=_PROFILE_B)
    _start_run(
        tmp_path,
        (_item(_FILE), _item(_FILE_B, profile=_PROFILE_B)),
        profiles=(_PROFILE, _PROFILE_B),
    )
    _journal(tmp_path).published(_RUN_ID, _PROFILE, _FILE)
    _ready_server(tmp_path)
    transport = _Transport()
    session = _Session()
    contracts: list[str] = []
    _patch_store(monkeypatch)

    def session_factory(*args: Any, **kwargs: Any) -> _Session:
        del args, kwargs
        return session

    def client_factory(connection: ServerConnection) -> _Transport:
        contracts.append(connection.contract_id)
        return transport

    monkeypatch.setattr(resume, "VastSession", session_factory)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(["c1"]),
        client_factory=client_factory,
    )

    assert outcomes[0].status == "done"
    assert session.opened == 1
    assert set(contracts) == {"c-rent"}
    assert transport.submitted == ["prompt-1"]
    rows = {row.profile: row for row in _item_rows(tmp_path)}
    assert rows[_PROFILE].status == "done"
    assert rows[_PROFILE_B].status == "downloaded"


def test_destroyed_server_of_another_profile_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    make_profile(tmp_path / "profiles", name=_PROFILE_B)
    _start_run(
        tmp_path,
        (_item(_FILE), _item(_FILE_B, profile=_PROFILE_B)),
        profiles=(_PROFILE, _PROFILE_B),
    )
    _journal(tmp_path).published(_RUN_ID, _PROFILE, _FILE)
    _destroy_server(tmp_path, _ready_server(tmp_path))
    transport = _Transport()
    session = _Session()
    _patch_store(monkeypatch)

    def session_factory(*args: Any, **kwargs: Any) -> _Session:
        del args, kwargs
        return session

    monkeypatch.setattr(resume, "VastSession", session_factory)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: transport,
    )

    assert outcomes[0].status == "done"
    assert session.opened == 1
    assert transport.submitted == ["prompt-1"]
    rows = {row.profile: row for row in _item_rows(tmp_path)}
    assert rows[_PROFILE].status == "done"
    assert rows[_PROFILE_B].status == "downloaded"


def test_downloaded_source_skips_the_server_and_waits_for_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    source = _run_dir(tmp_path) / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    factory_calls: list[Any] = []
    _patch_store(monkeypatch)

    def factory(connection: Any) -> _Transport:
        factory_calls.append(connection)
        raise AssertionError("a downloaded source needs no ComfyUI call")

    outcomes = _resume(tmp_path, provider=_Provider(), client_factory=factory)

    assert outcomes[0].status == "done", _item_rows(tmp_path)[0].error
    assert factory_calls == []
    assert source.read_bytes() == b"source"
    assert not (_run_dir(tmp_path) / "final" / _FILE).exists()
    assert not (tmp_path / "content" / "dating" / "ru" / _FILE).exists()
    assert _item_rows(tmp_path)[0].status == "downloaded"


def test_downloaded_source_needs_no_clef_preflight(tmp_path: Path) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    source = _run_dir(tmp_path) / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _FILE, str(source))

    class _Checker:
        def preflight(self) -> None:
            raise AssertionError("a downloaded source needs no safety preflight")

        def verify(self, item: object, path: Path, attempt: int) -> str | None:
            del item, path, attempt
            raise AssertionError("a downloaded source needs no safety check")

    connection = _connection(tmp_path)
    try:
        outcomes = resume.resume_unfinished(
            connection,
            data_dir=tmp_path,
            settings=GeneratorSettings(
                output_dir=tmp_path / "generated",
                safety_enabled=True,
            ),
            provider=_Provider(),  # type: ignore[arg-type]
            journal=_journal(tmp_path),
            client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
            checker=_Checker(),  # type: ignore[arg-type]
            rng=random.Random(1),
        )
    finally:
        connection.close()

    assert outcomes[0].status == "done"
    assert _item_rows(tmp_path)[0].status == "downloaded"


def test_legacy_postprocessing_row_waits_for_assembly_without_publishing(
    tmp_path: Path,
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    source = _run_dir(tmp_path) / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    final = _run_dir(tmp_path) / "final" / _FILE
    final.parent.mkdir(parents=True)
    final.write_bytes(b"final")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _FILE, str(final))

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "done"
    assert _item_rows(tmp_path)[0].status == "postprocessing"
    stock = tmp_path / "content" / "dating" / "ru" / _FILE
    assert not stock.exists()
    assert not stock.parent.exists()


def test_legacy_postprocessing_item_keeps_the_cursor_and_the_stock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE, look_id="c01"),))
    run_dir = _run_dir(tmp_path)
    source = run_dir / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    final = run_dir / "final" / _FILE
    final.parent.mkdir(parents=True)
    final.write_bytes(b"final")
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _FILE, str(final))
    text = run_dir / "text" / f"{Path(_FILE).stem}.json"
    text.parent.mkdir(parents=True)
    text.write_text(
        json.dumps({"blocks": [{"lines": ["Текст"]}, {"lines": ["напиши мне"]}]}),
        encoding="utf-8",
    )
    audio_dir = tmp_path / "profiles" / _PROFILE / "audio"
    audio = audio_dir / _AUDIO
    audio.write_bytes(b"music")
    (run_dir / "text" / f"{Path(_FILE).stem}.audio").write_text(f"{audio}\n", encoding="utf-8")
    stock = tmp_path / "content" / "dating" / "ru" / _FILE
    stock.parent.mkdir(parents=True)
    stock.write_bytes(b"final")
    cursor = _settings(tmp_path).output_dir / "ru" / _SLUG / "rotation.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text(
        json.dumps({"last_look_id": "c02", "run_id": _RUN_ID, "updated_at": _NOW}),
        encoding="utf-8",
    )
    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "done"
    assert stock.read_bytes() == b"final"
    assert json.loads(cursor.read_text(encoding="utf-8"))["last_look_id"] == "c02"
    assert _item_rows(tmp_path)[0].status == "postprocessing"


def test_lost_server_fails_the_run_without_renting_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    _start_run(tmp_path, (_item(_FILE),))
    _ready_server(tmp_path)
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert [(item.status, item.failed) for item in outcomes] == [("failed", 1)]
    assert provider.created == []
    row = _item_rows(tmp_path)[0]
    assert row.status == "failed"
    assert "исчез" in (row.error or "")
    assert _run_row(tmp_path).status == "failed"
    report = json.loads((_run_dir(tmp_path) / "run.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert [item["status"] for item in report["items"]] == ["failed"]
    assert "исчез" in (report["items"][0]["error"] or "")
    connection = _connection(tmp_path)
    try:
        server = generator_servers.get_row(connection, "s1")
    finally:
        connection.close()
    assert server is not None
    assert server.status == generator_servers.LOST


def test_destroyed_server_leaves_downloaded_items_to_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    failed_file = f"{_SLUG}_{_RUN_ID}_002.mp4"
    _start_run(tmp_path, (_item(_FILE), _item(failed_file, look_id="c02")), count=2)
    source = _run_dir(tmp_path) / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    server_id = _ready_server(tmp_path)
    journal = _journal(tmp_path)
    journal.downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    journal.submitted(_RUN_ID, _PROFILE, failed_file, "gone", 1, "c1")
    _destroy_server(tmp_path, server_id)
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    rows = {row.file: row for row in _item_rows(tmp_path)}
    assert rows[_FILE].status == "downloaded"
    assert rows[failed_file].status == "failed"
    assert rows[failed_file].error == "сервер профиля уничтожен до завершения элемента"
    assert (outcomes[0].generated, outcomes[0].failed) == (1, 1)
    assert not (tmp_path / "content" / "dating" / "ru" / _FILE).exists()


def test_destroyed_chunk_server_does_not_fail_a_live_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    failed_file = f"{_SLUG}_{_RUN_ID}_001.mp4"
    live_file = f"{_SLUG}_{_RUN_ID}_002.mp4"
    _start_run(
        tmp_path,
        (_item(failed_file, look_id="c01"), _item(live_file, look_id="c02")),
        count=2,
    )
    destroyed_server = _ready_server(tmp_path, server_id="s1", contract_id="c1")
    _ready_server(tmp_path, server_id="s2", contract_id="c2")
    _journal(tmp_path).submitted(_RUN_ID, _PROFILE, failed_file, "p1", 1, "c1")
    _destroy_server(tmp_path, destroyed_server)
    transport = _Transport()
    provider = _Provider(["c2"])
    _patch_store(monkeypatch)

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: transport,
    )

    rows = {row.file: row for row in _item_rows(tmp_path)}
    assert rows[failed_file].status == "failed"
    assert rows[failed_file].error == "сервер профиля уничтожен до завершения элемента"
    assert rows[live_file].status == "downloaded"
    assert (outcomes[0].generated, outcomes[0].failed) == (1, 1)
    assert transport.submitted == ["prompt-1"]
    assert provider.destroyed == ["c2"]


def test_downloaded_photo_without_a_source_waits_for_text_and_assembly(
    tmp_path: Path,
) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, _PHOTO, "")
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert [(outcome.status, outcome.generated) for outcome in outcomes] == [("done", 1)]
    row = _item_rows(tmp_path)[0]
    assert row.status == "downloaded"
    assert row.source_path == ""
    assert not (_run_dir(tmp_path) / "final" / _PHOTO).exists()
    assert not (tmp_path / "content" / "dating" / "ru").exists()
    assert provider.queries == 0


def test_planned_photo_row_gets_its_background_on_resume(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert [(outcome.status, outcome.generated) for outcome in outcomes] == [("done", 1)]
    row = _item_rows(tmp_path)[0]
    assert row.status == "downloaded"
    assert row.source_path == str(_run_dir(tmp_path) / "source" / _PHOTO)
    assert (_run_dir(tmp_path) / "source" / _PHOTO).is_file()
    assert not (_run_dir(tmp_path) / "final" / _PHOTO).exists()
    assert not (tmp_path / "content" / "dating" / "ru").exists()
    assert provider.queries == 0


@pytest.mark.parametrize(
    ("producer", "file", "type", "content_type", "expected_status"),
    [
        ("script", _FILE, "video", "video", "failed"),
        ("card", _PHOTO, "photo", "photo", "downloaded"),
    ],
)
def test_recorded_local_source_is_not_regenerated_when_the_file_is_gone(
    tmp_path: Path,
    producer: str,
    file: str,
    type: str,
    content_type: str,
    expected_status: str,
) -> None:
    make_profile(
        tmp_path / "profiles",
        profile_type="shorts" if producer == "script" else "posts",
        method="programmatic",
        pipeline=["generation", "assembly"]
        if producer == "script"
        else [
            "generation",
            "text",
            "assembly",
        ],
        production=[{"producer": producer, "type": type}],
    )
    video = producer == "script"
    _start_run(
        tmp_path,
        (
            _item(
                file,
                producer=producer,
                type=type,
                look_id="c01" if video else None,
                seed=7 if video else None,
                frames=119 if video else None,
            ),
        ),
        content_type=content_type,
    )
    source = _run_dir(tmp_path) / "source" / file
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _journal(tmp_path).downloaded(_RUN_ID, _PROFILE, file, str(source))
    source.unlink()
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == ("failed" if expected_status == "failed" else "done")
    row = _item_rows(tmp_path)[0]
    assert row.status == expected_status
    assert row.source_path == str(source)
    assert not source.is_file()
    assert provider.queries == 0
    if expected_status == "failed":
        assert row.error is not None
        assert str(source) in row.error
        assert outcomes[0].failed == 1
    else:
        assert row.error is None
        assert outcomes[0].failed == 0


def test_published_legacy_photo_pair_is_completed_without_duplicates(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    run_dir = _run_dir(tmp_path)
    final = run_dir / "final" / _PHOTO
    final.parent.mkdir(parents=True)
    Image.new("RGB", (544, 960), "white").save(final, format="JPEG")
    sidecar = final.with_suffix(".json")
    caption = json.dumps({"text": "Текст поста"}, ensure_ascii=False, indent=2) + "\n"
    sidecar.write_text(caption, encoding="utf-8")
    saved = run_dir / "text" / f"{Path(_PHOTO).stem}.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(
        json.dumps({"blocks": [{"lines": ["Текст поста"]}]}),
        encoding="utf-8",
    )
    published = tmp_path / "content" / "dating" / "ru" / _PHOTO
    published.parent.mkdir(parents=True)
    published.write_bytes(final.read_bytes())
    published_text = published.with_suffix(".json")
    published_text.write_text(caption, encoding="utf-8")
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _PHOTO, str(final))
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "done"
    assert _item_rows(tmp_path)[0].status == "done"
    assert published.read_bytes() == final.read_bytes()
    assert published_text.read_text(encoding="utf-8") == caption
    assert sorted(path.name for path in published.parent.iterdir()) == [
        _PHOTO,
        f"{Path(_PHOTO).stem}.json",
    ]
    assert provider.queries == 0


def test_photo_pair_is_completed_after_a_restart_between_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    run_dir = _run_dir(tmp_path)
    final = run_dir / "final" / _PHOTO
    final.parent.mkdir(parents=True)
    Image.new("RGB", (544, 960), "white").save(final, format="JPEG")
    sidecar = final.with_suffix(".json")
    caption = json.dumps({"text": "Текст поста"}, ensure_ascii=False, indent=2) + "\n"
    sidecar.write_text(caption, encoding="utf-8")
    saved = run_dir / "text" / f"{Path(_PHOTO).stem}.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(
        json.dumps({"blocks": [{"lines": ["Текст поста"]}]}),
        encoding="utf-8",
    )
    published_text = tmp_path / "content" / "dating" / "ru" / f"{Path(_PHOTO).stem}.json"
    published_text.parent.mkdir(parents=True)
    published_text.write_text(caption, encoding="utf-8")
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _PHOTO, str(final))

    original_publish = postprocess.publish_photo
    published: list[Path] = []

    def publish(profile: Any, photo: Path, data_root: Path) -> Path:
        published.append(photo)
        return original_publish(profile, photo, data_root)

    monkeypatch.setattr(postprocess, "publish_photo", publish)
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    stock = tmp_path / "content" / "dating" / "ru"
    assert outcomes[0].status == "done"
    assert _item_rows(tmp_path)[0].status == "done"
    assert (stock / _PHOTO).is_file()
    assert published_text.read_text(encoding="utf-8") == caption
    assert sorted(path.name for path in stock.iterdir()) == [
        _PHOTO,
        f"{Path(_PHOTO).stem}.json",
    ]
    assert published == [final]

    _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert published == [final]
    assert sorted(path.name for path in stock.iterdir()) == [
        _PHOTO,
        f"{Path(_PHOTO).stem}.json",
    ]
    assert provider.queries == 0


@pytest.mark.parametrize("text_state", ["missing", "broken"])
def test_legacy_photo_pair_without_text_is_published_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text_state: str
) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    run_dir = _run_dir(tmp_path)
    final = run_dir / "final" / _PHOTO
    final.parent.mkdir(parents=True)
    Image.new("RGB", (544, 960), "white").save(final, format="JPEG")
    caption = json.dumps({"text": "Старый текст"}, ensure_ascii=False, indent=2) + "\n"
    final.with_suffix(".json").write_text(caption, encoding="utf-8")
    published_text = tmp_path / "content" / "dating" / "ru" / f"{Path(_PHOTO).stem}.json"
    published_text.parent.mkdir(parents=True)
    published_text.write_text(caption, encoding="utf-8")
    if text_state == "broken":
        saved = run_dir / "text" / f"{Path(_PHOTO).stem}.json"
        saved.parent.mkdir(parents=True)
        saved.write_text("{broken", encoding="utf-8")
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _PHOTO, str(final))

    def forbidden(*args: object, **kwargs: object) -> Image.Image:
        del args, kwargs
        raise AssertionError("a complete pair without text must not be rendered again")

    monkeypatch.setattr(postprocess.overlay, "render_card", forbidden)
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    stock = tmp_path / "content" / "dating" / "ru"
    assert outcomes[0].status == "done"
    assert _item_rows(tmp_path)[0].status == "done"
    assert (stock / _PHOTO).read_bytes() == final.read_bytes()
    assert published_text.read_text(encoding="utf-8") == caption
    assert provider.queries == 0


def test_legacy_photo_oserror_returns_the_item_to_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )
    _start_run(
        tmp_path,
        (_item(_PHOTO, producer="card", type="photo", look_id=None, seed=None, frames=None),),
        content_type="photo",
    )
    run_dir = _run_dir(tmp_path)
    final = run_dir / "final" / _PHOTO
    saved = run_dir / "text" / f"{Path(_PHOTO).stem}.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(
        json.dumps({"blocks": [{"lines": ["Текст поста"]}]}),
        encoding="utf-8",
    )
    _journal(tmp_path).postprocessing(_RUN_ID, _PROFILE, _PHOTO, str(final))
    _patch_font(monkeypatch)
    original = postprocess._write_sidecar

    def broken_sidecar(path: Path, caption: str) -> None:
        del path, caption
        raise OSError("диск недоступен")

    monkeypatch.setattr(postprocess, "_write_sidecar", broken_sidecar)
    provider = _Provider()

    outcomes = _resume(
        tmp_path,
        provider=provider,
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "done"
    assert _run_row(tmp_path).status == "done"
    row = _item_rows(tmp_path)[0]
    assert row.status == "downloaded"

    monkeypatch.setattr(postprocess, "_write_sidecar", original)
    profile = load_profile(_PROFILE, tmp_path / "profiles")
    postprocess.write_text(profile, row, run_dir, _ForbiddenWriter(), None, random.Random(1))
    postprocess.assemble_photo(profile, row, run_dir, tmp_path)

    stock = tmp_path / "content" / "dating" / "ru"
    assert (stock / _PHOTO).is_file()
    assert json.loads((stock / f"{Path(_PHOTO).stem}.json").read_text(encoding="utf-8")) == {
        "text": "Текст поста"
    }
    assert provider.queries == 0


def test_rebuilt_report_keeps_every_item_and_the_usual_run_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path / "profiles")
    failed_file = f"{_SLUG}_{_RUN_ID}_002.mp4"
    _start_run(tmp_path, (_item(_FILE), _item(failed_file, look_id="c02")))
    run_dir = _run_dir(tmp_path)
    source = run_dir / "source" / _FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    journal = _journal(tmp_path)
    journal.downloaded(_RUN_ID, _PROFILE, _FILE, str(source))
    journal.failed(_RUN_ID, _PROFILE, failed_file, "нет результата")

    outcomes = _resume(
        tmp_path,
        provider=_Provider(),
        client_factory=lambda connection: (_ for _ in ()).throw(AssertionError("no network")),
    )

    assert outcomes[0].status == "failed"
    report = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert set(report) == set(RunReport.model_fields)
    assert report["run_id"] == _RUN_ID
    assert report["count"] == 1
    assert [item["file"] for item in report["items"]] == [_FILE, failed_file]
    assert [item["status"] for item in report["items"]] == ["done", "failed"]
    assert report["totals"] == {"generated": 1, "failed": 1, "bytes": 6}
    assert report["finished_at"] is not None
