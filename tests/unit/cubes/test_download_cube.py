"""Hermetic tests of the download cube."""

from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import download as download_module
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.server_tracker import PassServerTracker

_SERVER = {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}


def _context(tmp_path: Path) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work")


def _artifact(**overrides: Any) -> dict[str, Any]:
    value = {
        "filename": "out.mp4",
        "subfolder": "",
        "type": "output",
        "server": dict(_SERVER),
    }
    value.update(overrides)
    return value


def _item(
    key: str = "a",
    *,
    outputs: dict[str, Any] | None = None,
    server: dict[str, Any] | None = None,
) -> CubeItem:
    inputs: dict[str, Any] = {
        "outputs": outputs if outputs is not None else {"video": _artifact()},
    }
    if server is not None:
        inputs["server"] = server
    return CubeItem(key=key, inputs=inputs)


class _Client:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.downloads: list[Any] = []
        self.closed = False

    def download(self, output: Any) -> bytes:
        self.downloads.append(output)
        if not self.responses:
            return b"video-bytes"
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    def close(self) -> None:
        self.closed = True


def test_download_writes_atomic_file_mode_0644_and_returns_absolute_path(
    tmp_path: Path,
) -> None:
    client = _Client(b"video-bytes")
    config = {"outputs": {"video": "nested/dir/video.mp4"}}

    result = DownloadCube(transport=client).run([_item()], config, context=_context(tmp_path))

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    expected = (tmp_path / "work" / "nested" / "dir" / "video.mp4").resolve()
    assert outcome.outputs == {"files": {"video": str(expected)}, "media": str(expected)}
    assert expected.is_file()
    assert expected.read_bytes() == b"video-bytes"
    assert stat.S_IMODE(expected.stat().st_mode) == 0o644
    assert expected.is_relative_to((tmp_path / "work").resolve())
    assert len(client.downloads) == 1
    output = client.downloads[0]
    assert (output.filename, output.subfolder, output.folder_type) == ("out.mp4", "", "output")
    assert not [path for path in expected.parent.iterdir() if path.name.endswith(".tmp")]


def test_download_uses_top_level_server_reference_when_output_has_none(tmp_path: Path) -> None:
    artifact = {
        "filename": "out.mp4",
        "subfolder": "sub",
        "type": "output",
    }
    client = _Client(b"data")
    result = DownloadCube(transport=client).run(
        [_item(outputs={"video": artifact}, server=dict(_SERVER))],
        {"outputs": {"video": "video.mp4"}},
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.downloads[0].subfolder == "sub"


@pytest.mark.parametrize(
    "destination",
    [
        "",
        "   ",
        "/etc/passwd",
        "../outside.mp4",
        "a/../../outside.mp4",
        "a/./b.mp4",
        "..",
        ".",
        "a\\b.mp4",
        "a\x00b.mp4",
        "a//b.mp4",
        "a/",
    ],
)
def test_unsafe_config_destination_is_permanent_without_download(
    tmp_path: Path,
    destination: str,
) -> None:
    client = _Client(b"data")
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_item()],
            {"outputs": {"video": destination}},
            context=_context(tmp_path),
        )
    assert client.downloads == []


def test_empty_config_outputs_and_unknown_keys_are_permanent(tmp_path: Path) -> None:
    client = _Client(b"data")
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run([_item()], {"outputs": {}}, context=_context(tmp_path))
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_item()], {"outputs": {"video": "a.mp4"}, "extra": 1}, context=_context(tmp_path)
        )
    assert client.downloads == []


def test_duplicate_destination_mapping_is_permanent(tmp_path: Path) -> None:
    client = _Client(b"data")
    config = {"outputs": {"a": "same.mp4", "b": "same.mp4"}}
    artifacts = {"a": _artifact(), "b": _artifact()}
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_item(outputs=artifacts)], config, context=_context(tmp_path)
        )
    assert client.downloads == []


def test_symlink_escape_is_permanent(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (work / "link").symlink_to(outside, target_is_directory=True)
    client = _Client(b"data")
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_item()],
            {"outputs": {"video": "link/out.mp4"}},
            context=_context(tmp_path),
        )
    assert client.downloads == []
    assert not (outside / "out.mp4").exists()


@pytest.mark.parametrize(
    "artifact",
    [
        _artifact(filename="../evil.mp4"),
        _artifact(filename="a/b.mp4"),
        _artifact(filename="a\\b.mp4"),
        _artifact(filename=".."),
        _artifact(filename="."),
        _artifact(filename="a\x00b"),
        _artifact(filename=""),
        _artifact(subfolder="../evil"),
        _artifact(subfolder="/abs"),
        _artifact(subfolder="a/../b"),
        _artifact(subfolder="a\\b"),
        _artifact(subfolder="a\x00b"),
        _artifact(type="input"),
        _artifact(type="temp"),
        _artifact(type=""),
        {
            "filename": "out.mp4",
            "subfolder": "",
            "type": "output",
            "server": {"contract_id": "c1", "port": 40000},
        },
        {
            "filename": "out.mp4",
            "subfolder": "",
            "type": "output",
            "server": {"contract_id": "c1", "ip": "1.2.3.4"},
        },
    ],
)
def test_invalid_server_link_fails_without_request(
    tmp_path: Path,
    artifact: dict[str, Any],
) -> None:
    client = _Client(b"data")
    result = DownloadCube(transport=client).run(
        [_item(outputs={"video": artifact})],
        {"outputs": {"video": "out.mp4"}},
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert result.outcomes[0].reason
    assert client.downloads == []
    assert not (tmp_path / "work" / "out.mp4").exists()


def test_missing_declared_output_is_failed_without_request(tmp_path: Path) -> None:
    client = _Client(b"data")
    result = DownloadCube(transport=client).run(
        [_item(outputs={"other": _artifact()})],
        {"outputs": {"video": "out.mp4"}},
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert client.downloads == []


def test_empty_download_and_network_error_are_retry(tmp_path: Path) -> None:
    client = _Client(b"", TimeoutError("slow"), OSError("network"))
    config = {"outputs": {"video": "out.mp4"}}
    for _ in range(3):
        result = DownloadCube(transport=client).run([_item()], config, context=_context(tmp_path))
        assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
        assert not (tmp_path / "work" / "out.mp4").exists()


def test_download_4xx_is_failed(tmp_path: Path) -> None:
    client = _Client(ComfyError("ComfyUI: ошибка HTTP 403 на этапе скачивание"))
    result = DownloadCube(transport=client).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=_context(tmp_path)
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED


def test_download_retryable_http_status_beats_body_markers(tmp_path: Path) -> None:
    config = {"outputs": {"video": "out.mp4"}}
    for status in (429, 500, 503):
        client = _Client(
            ComfyError(f"ComfyUI: ошибка HTTP {status} на этапе скачивание: forbidden")
        )
        result = DownloadCube(transport=client).run([_item()], config, context=_context(tmp_path))
        assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
        assert not (tmp_path / "work" / "out.mp4").exists()


def test_existing_target_is_preserved_until_successful_replace(tmp_path: Path) -> None:
    destination = tmp_path / "work" / "out.mp4"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"old")
    config = {"outputs": {"video": "out.mp4"}}

    failed = _Client(TimeoutError("slow"))
    retry_result = DownloadCube(transport=failed).run([_item()], config, context=_context(tmp_path))
    assert retry_result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert destination.read_bytes() == b"old"
    assert list(destination.parent.iterdir()) == [destination]

    ok_result = DownloadCube(transport=_Client(b"new")).run(
        [_item()], config, context=_context(tmp_path)
    )
    assert ok_result.outcomes[0].status is CubeOutcomeStatus.OK
    assert destination.read_bytes() == b"new"


def test_replace_failure_cleans_temp_and_preserves_existing_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "work" / "out.mp4"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"old")

    def broken_replace(src: Any, dst: Any) -> None:
        del src, dst
        raise OSError("rename failed")

    monkeypatch.setattr(download_module.os, "replace", broken_replace)

    result = DownloadCube(transport=_Client(b"new")).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert destination.read_bytes() == b"old"
    assert list(destination.parent.iterdir()) == [destination]


def test_mixed_contract_ids_raise_permanent_error(tmp_path: Path) -> None:
    other = {**_artifact(), "server": {"contract_id": "c2", "ip": "1.2.3.4", "port": 40000}}
    items = [_item("a"), _item("b", outputs={"video": other})]
    client = _Client(b"data")
    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            items, {"outputs": {"video": "out.mp4"}}, context=_context(tmp_path)
        )
    assert client.downloads == []


def test_empty_items_return_empty_without_requests(tmp_path: Path) -> None:
    client = _Client(b"data")
    result = DownloadCube(transport=client).run(
        [], {"outputs": {"video": "out.mp4"}}, context=_context(tmp_path)
    )
    assert result.outcomes == ()
    assert client.downloads == []


def _leased_context(tmp_path: Path, destroyed: list[str]) -> tuple[CubeContext, Any]:
    """Build a context whose pass tracker holds one retained rented server."""
    tracker = PassServerTracker()
    tracker.record_link(
        {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000, "retain": True},
        session=SimpleNamespace(destroy=lambda: destroyed.append("c1")),
        adopted=False,
    )
    context = CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work", servers=tracker)
    return context, tracker


def test_download_releases_the_server_lease_after_saving_output(tmp_path: Path) -> None:
    destroyed: list[str] = []
    context, tracker = _leased_context(tmp_path, destroyed)

    result = DownloadCube(transport=_Client(b"video-bytes")).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=context
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert destroyed == ["c1"]
    assert tracker.lease.retained() == ()


def test_download_keeps_the_shared_server_lease_while_another_item_needs_it(
    tmp_path: Path,
) -> None:
    destroyed: list[str] = []
    context, tracker = _leased_context(tmp_path, destroyed)
    busy = CubeContext(
        data_dir=context.data_dir,
        work_dir=context.work_dir,
        servers=tracker,
        state=SimpleNamespace(
            checkpoint=lambda *args, **kwargs: True,
            contract_busy=lambda _contract_id: True,
        ),
    )

    result = DownloadCube(transport=_Client(b"video-bytes")).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=busy
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert destroyed == []
    assert tracker.lease.retained() == ("c1",)


def test_download_keeps_the_lease_when_the_busy_check_fails(tmp_path: Path) -> None:
    destroyed: list[str] = []
    context, tracker = _leased_context(tmp_path, destroyed)
    broken = CubeContext(
        data_dir=context.data_dir,
        work_dir=context.work_dir,
        servers=tracker,
        state=SimpleNamespace(
            checkpoint=lambda *args, **kwargs: True,
            contract_busy=lambda _contract_id: (_ for _ in ()).throw(RuntimeError("db")),
        ),
    )

    result = DownloadCube(transport=_Client(b"video-bytes")).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=broken
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert destroyed == []
    assert tracker.lease.retained() == ("c1",)


def test_download_keeps_the_lease_when_an_output_is_not_saved(tmp_path: Path) -> None:
    destroyed: list[str] = []
    context, tracker = _leased_context(tmp_path, destroyed)

    result = DownloadCube(transport=_Client(TimeoutError("slow"))).run(
        [_item()], {"outputs": {"video": "out.mp4"}}, context=context
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert destroyed == []
    assert tracker.lease.retained() == ("c1",)


def test_download_renders_item_key_into_template_destination(tmp_path: Path) -> None:
    client = _Client(b"video-bytes")

    result = DownloadCube(transport=client).run(
        [_item("refill-000001")],
        {"outputs": {"video": "h3_video_shy_{key}.mp4"}},
        context=_context(tmp_path),
    )

    outcome = result.outcomes[0]
    expected = (tmp_path / "work" / "h3_video_shy_refill-000001.mp4").resolve()
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {"files": {"video": str(expected)}, "media": str(expected)}
    assert expected.read_bytes() == b"video-bytes"
    assert expected.is_relative_to((tmp_path / "work").resolve())
    assert not [path for path in expected.parent.iterdir() if path.name.endswith(".tmp")]


def test_download_multiple_outputs_do_not_invent_a_media_alias(tmp_path: Path) -> None:
    outputs = {"video": _artifact(filename="out.mp4"), "photo": _artifact(filename="out.png")}

    result = DownloadCube(transport=_Client(b"video", b"photo")).run(
        [_item(outputs=outputs)],
        {"outputs": {"video": "out.mp4", "photo": "out.png"}},
        context=_context(tmp_path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert set(outcome.outputs["files"]) == {"video", "photo"}
    assert "media" not in outcome.outputs


def test_download_parallel_items_of_one_variant_write_distinct_files(tmp_path: Path) -> None:
    client = _Client(b"first", b"second")

    result = DownloadCube(transport=client).run(
        [_item("refill-000001"), _item("refill-000002")],
        {"outputs": {"video": "h3_video_shy_{key}.mp4"}},
        context=_context(tmp_path),
    )

    work = (tmp_path / "work").resolve()
    first = work / "h3_video_shy_refill-000001.mp4"
    second = work / "h3_video_shy_refill-000002.mp4"
    assert [outcome.status for outcome in result.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert result.outcomes[0].outputs["files"]["video"] == str(first)
    assert result.outcomes[1].outputs["files"]["video"] == str(second)
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
    assert {path.name for path in work.iterdir()} == {first.name, second.name}


def test_download_repeat_of_one_key_overwrites_only_its_own_file(tmp_path: Path) -> None:
    config = {"outputs": {"video": "h3_video_shy_{key}.mp4"}}
    DownloadCube(transport=_Client(b"first", b"second")).run(
        [_item("refill-000001"), _item("refill-000002")],
        config,
        context=_context(tmp_path),
    )

    repeated = DownloadCube(transport=_Client(b"first-again")).run(
        [_item("refill-000001")],
        config,
        context=_context(tmp_path),
    )

    assert repeated.outcomes[0].status is CubeOutcomeStatus.OK
    work = tmp_path / "work"
    assert (work / "h3_video_shy_refill-000001.mp4").read_bytes() == b"first-again"
    assert (work / "h3_video_shy_refill-000002.mp4").read_bytes() == b"second"


def test_download_static_destination_keeps_previous_behaviour(tmp_path: Path) -> None:
    result = DownloadCube(transport=_Client(b"one", b"two")).run(
        [_item("refill-000001"), _item("refill-000002")],
        {"outputs": {"video": "h3_video_shy.mp4"}},
        context=_context(tmp_path),
    )

    destination = (tmp_path / "work" / "h3_video_shy.mp4").resolve()
    assert [outcome.status for outcome in result.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert result.outcomes[0].outputs["files"]["video"] == str(destination)
    assert result.outcomes[1].outputs["files"]["video"] == str(destination)
    assert destination.read_bytes() == b"two"


@pytest.mark.parametrize(
    "key",
    [
        "../evil",
        "..",
        "a/evil",
        "a\\evil",
        "/absolute/evil",
        "a\x00b",
        "",
        "   ",
    ],
)
def test_unsafe_item_key_is_rejected_without_leaving_the_work_dir(
    tmp_path: Path,
    key: str,
) -> None:
    work = tmp_path / "work"
    work.mkdir(parents=True)
    sibling = work / "other.mp4"
    sibling.write_bytes(b"keep")
    client = _Client(b"data")

    result = DownloadCube(transport=client).run(
        [_item(key)],
        {"outputs": {"video": "h3_video_{key}.mp4"}},
        context=_context(tmp_path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert client.downloads == []
    assert sibling.read_bytes() == b"keep"
    assert list(work.iterdir()) == [sibling]
    assert not (tmp_path / "evil.mp4").exists()


@pytest.mark.parametrize(
    "destination",
    [
        "h3_video_{name}.mp4",
        "h3_video_{key.mp4",
        "h3_video_key}.mp4",
    ],
)
def test_unknown_destination_placeholder_is_permanent(
    tmp_path: Path,
    destination: str,
) -> None:
    client = _Client(b"data")

    with pytest.raises(CubePermanentError):
        DownloadCube(transport=client).run(
            [_item()],
            {"outputs": {"video": destination}},
            context=_context(tmp_path),
        )

    assert client.downloads == []


def test_template_destination_failed_replace_keeps_the_existing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "work" / "h3_video_shy_refill-000001.mp4"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"old")

    def broken_replace(src: Any, dst: Any) -> None:
        del src, dst
        raise OSError("rename failed")

    monkeypatch.setattr(download_module.os, "replace", broken_replace)

    result = DownloadCube(transport=_Client(b"new")).run(
        [_item("refill-000001")],
        {"outputs": {"video": "h3_video_shy_{key}.mp4"}},
        context=_context(tmp_path),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert destination.read_bytes() == b"old"
    assert list(destination.parent.iterdir()) == [destination]
