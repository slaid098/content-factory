"""Universal Clef cube: config, media, thresholds and HTTP mapping."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from loguru import logger
from PIL import Image

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes import ClefCube, resolve
from content_factory.services.cubes import clef as clef_module

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))
_QUESTIONS = {
    "logo": {"type": "noul", "instructions": "Есть ли логотип?"},
    "watermark": {"type": "noul", "instructions": "Есть ли водяной знак?"},
}
_THRESHOLDS = {"logo": 0.5, "watermark": 0.7}


def _settings(**overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "OPENAI_BASE_URL": "http://llm.test/v1",
        "OPENAI_API_KEY": "super-secret-key",
        "clef_model": "clef-model",
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _config(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "questions": _QUESTIONS,
        "thresholds": _THRESHOLDS,
        "frames": 4,
    }
    values.update(overrides)
    return values


def _image(path: Path, fmt: str = "PNG") -> Path:
    image = Image.new("RGB", (2, 2), (10, 20, 30))
    image.save(path, format=fmt)
    return path


def _outcome(result: CubeResult) -> CubeOutcome:
    assert len(result.outcomes) == 1
    return result.outcomes[0]


class _FakeTransport:
    """Score transport returning scripted answers per frame index."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self._answers = answers
        self.calls: list[dict[str, Any]] = []

    def scores(
        self,
        png: bytes,
        questions: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        self.calls.append({"png": png, "questions": questions})
        index = min(len(self.calls) - 1, len(self._answers) - 1)
        return self._answers[index]


class _FakeExtractor:
    """Media extractor returning fixed duration and PNG frames."""

    def __init__(self, duration: float, frames: list[bytes] | None = None) -> None:
        self.duration = duration
        self.frames = frames if frames is not None else [b"frame"]
        self.probe_calls: list[tuple[Path, float]] = []
        self.frame_calls: list[tuple[Path, float]] = []
        self.error: Exception | None = None
        self.frame_error: Exception | None = None

    def probe(self, path: Path, timeout: float = 30.0) -> float:
        self.probe_calls.append((path, timeout))
        if self.error is not None:
            raise self.error
        return self.duration

    def frame_png(self, path: Path, seconds: float, timeout: float = 30.0) -> bytes:
        self.frame_calls.append((path, seconds))
        if self.frame_error is not None:
            raise self.frame_error
        return self.frames[min(len(self.frame_calls) - 1, len(self.frames) - 1)]


def test_passport_and_registry_builtin() -> None:
    cube = resolve("clef")
    assert cube.passport.name == "clef"
    assert cube.passport.work_type is WorkType.LLM
    assert "Clef" in cube.passport.description


@pytest.mark.parametrize(
    "config",
    [
        [],
        {},
        {"questions": [], "thresholds": {}},
        {"questions": {}, "thresholds": {}},
        {"questions": {"a": {}}, "thresholds": {"a": 0.5}},
        {"questions": {"a": "nope"}, "thresholds": {"a": 0.5}},
        {"questions": {"": {"type": "noul"}}, "thresholds": {"": 0.5}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"b": 0.5}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 0}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": -0.1}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 1.1}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": True}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": "0.5"}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": float("nan")}},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 0.5}, "frames": 0},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 0.5}, "frames": -1},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 0.5}, "frames": True},
        {"questions": {"a": {"type": "noul"}}, "thresholds": {"a": 0.5}, "frames": 2.5},
    ],
)
def test_invalid_config_raises_before_requests(config: Any, tmp_path: Path) -> None:
    transport = _FakeTransport([dict.fromkeys(_QUESTIONS, 0.0)])
    cube = ClefCube(transport=transport)
    item = CubeItem(key="k", inputs={"media": str(_image(tmp_path / "a.png")), "kind": "image"})
    with pytest.raises(CubePermanentError):
        cube.run([item], config, context=_CONTEXT)
    with pytest.raises(CubePermanentError):
        cube.run([], config, context=_CONTEXT)
    assert transport.calls == []


def test_empty_batch_with_valid_config_is_empty(tmp_path: Path) -> None:
    cube = ClefCube(transport=_FakeTransport([{}]))
    assert cube.run([], _config(), context=_CONTEXT).outcomes == ()


def test_image_ok_returns_max_scores_and_verdict(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    transport = _FakeTransport([{"logo": 0.1, "watermark": 0.2}])
    result = ClefCube(transport=transport).run(
        [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
        _config(),
        context=_CONTEXT,
    )
    outcome = _outcome(result)
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "scores": {"logo": 0.1, "watermark": 0.2},
        "verdict": True,
    }
    assert transport.calls[0]["questions"] == _QUESTIONS


def test_jpeg_is_converted_to_png_for_clef(tmp_path: Path) -> None:
    jpeg = _image(tmp_path / "image.jpg", fmt="JPEG")
    transport = _FakeTransport([{"logo": 0.0, "watermark": 0.0}])
    outcome = _outcome(
        ClefCube(transport=transport).run(
            [CubeItem(key="k", inputs={"media": str(jpeg), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    sent = transport.calls[0]["png"]
    assert sent.startswith(b"\x89PNG\r\n\x1a\n")


def test_image_rejection_reports_key_score_threshold(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    transport = _FakeTransport([{"logo": 0.8, "watermark": 0.1}])
    outcome = _outcome(
        ClefCube(transport=transport).run(
            [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason is not None
    assert "logo" in outcome.reason
    assert "0.80" in outcome.reason
    assert "0.5" in outcome.reason
    assert outcome.outputs == {
        "scores": {"logo": 0.8, "watermark": 0.1},
        "verdict": False,
    }


def test_threshold_is_rejected_at_equality(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    transport = _FakeTransport([{"logo": 0.5, "watermark": 0.0}])
    outcome = _outcome(
        ClefCube(transport=transport).run(
            [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED


def test_video_frames_max_scores_and_last_frame(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"not-real-video")
    extractor = _FakeExtractor(5.0, frames=[b"f1", b"f2", b"f3", b"f4"])
    transport = _FakeTransport(
        [
            {"logo": 0.2, "watermark": 0.1},
            {"logo": 0.9, "watermark": 0.2},
            {"logo": 0.1, "watermark": 0.3},
            {"logo": 0.0, "watermark": 0.4},
        ]
    )
    outcome = _outcome(
        ClefCube(transport=transport, extractor=extractor).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(frames=4),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert len(extractor.frame_calls) == 2
    assert extractor.frame_calls[-1][1] == pytest.approx(1.7)
    assert outcome.reason is not None
    assert "кадр 2/4" in outcome.reason
    assert "logo" in outcome.reason
    assert "0.90" in outcome.reason
    assert outcome.outputs["verdict"] is False
    assert outcome.outputs["scores"] == {"logo": 0.9, "watermark": 0.2}


def test_video_ok_uses_frames_evenly_and_reports_max(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x")
    extractor = _FakeExtractor(5.0, frames=[b"f"] * 4)
    transport = _FakeTransport(
        [
            {"logo": 0.1, "watermark": 0.4},
            {"logo": 0.3, "watermark": 0.2},
            {"logo": 0.2, "watermark": 0.6},
            {"logo": 0.0, "watermark": 0.1},
        ]
    )
    outcome = _outcome(
        ClefCube(transport=transport, extractor=extractor).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(frames=4),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "scores": {"logo": 0.3, "watermark": 0.6},
        "verdict": True,
    }
    seconds = [moment for _, moment in extractor.frame_calls]
    assert seconds[0] == pytest.approx(0.1)
    assert seconds[-1] == pytest.approx(4.95)
    assert len(set(seconds)) == 4


def test_short_video_gets_one_frame(tmp_path: Path) -> None:
    video = tmp_path / "short.mp4"
    video.write_bytes(b"x")
    extractor = _FakeExtractor(0.4, frames=[b"f"])
    transport = _FakeTransport([{"logo": 0.0, "watermark": 0.0}])
    outcome = _outcome(
        ClefCube(transport=transport, extractor=extractor).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(frames=4),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert len(extractor.frame_calls) == 1
    assert extractor.frame_calls[0][1] == pytest.approx(0.35)


def test_arbitrary_questions_and_thresholds_are_not_hardcoded(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    questions = {
        "brightness": {"type": "noul", "instructions": "Ярко?"},
        "text_presence": {"type": "noul", "instructions": "Есть текст?"},
    }
    transport = _FakeTransport([{"brightness": 0.2, "text_presence": 0.1}])
    outcome = _outcome(
        ClefCube(transport=transport).run(
            [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
            {"questions": questions, "thresholds": {"brightness": 0.9, "text_presence": 0.05}},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert set(transport.calls[0]["questions"]) == {"brightness", "text_presence"}
    assert outcome.outputs["scores"] == {"brightness": 0.2, "text_presence": 0.1}


def test_missing_file_fails_and_broken_image_is_rejected(tmp_path: Path) -> None:
    transport = _FakeTransport([dict.fromkeys(_QUESTIONS, 0.0)])
    cube = ClefCube(transport=transport)
    missing = _outcome(
        cube.run(
            [CubeItem(key="m", inputs={"media": str(tmp_path / "none.png"), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert missing.status is CubeOutcomeStatus.FAILED
    assert missing.reason
    broken_path = tmp_path / "broken.png"
    broken_path.write_bytes(b"definitely-not-png")
    broken = _outcome(
        cube.run(
            [CubeItem(key="b", inputs={"media": str(broken_path), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert broken.status is CubeOutcomeStatus.REJECTED
    assert broken.reason
    assert transport.calls == []


def test_unsupported_image_format_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "image.gif"
    Image.new("RGB", (2, 2)).save(path, format="GIF")
    outcome = _outcome(
        ClefCube(transport=_FakeTransport([{}])).run(
            [CubeItem(key="k", inputs={"media": str(path), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason


def test_bad_media_inputs_fail(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    cube = ClefCube(transport=_FakeTransport([{}]))
    missing_path = _outcome(
        cube.run([CubeItem(key="a", inputs={"kind": "image"})], _config(), context=_CONTEXT)
    )
    bad_kind = _outcome(
        cube.run(
            [CubeItem(key="b", inputs={"media": str(png), "kind": "audio"})],
            _config(),
            context=_CONTEXT,
        )
    )
    list_kind = _outcome(
        cube.run(
            [CubeItem(key="c", inputs={"media": str(png), "kind": ["image"]})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert missing_path.status is CubeOutcomeStatus.FAILED
    assert bad_kind.status is CubeOutcomeStatus.FAILED
    assert list_kind.status is CubeOutcomeStatus.FAILED


def test_video_fail_closed_without_frames(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x")
    empty_frame = _FakeExtractor(5.0, frames=[b""])
    outcome = _outcome(
        ClefCube(
            transport=_FakeTransport([{"logo": 0.0, "watermark": 0.0}]), extractor=empty_frame
        ).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason
    zero_duration = _FakeExtractor(0.0)
    rejected = _outcome(
        ClefCube(transport=_FakeTransport([{}]), extractor=zero_duration).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert rejected.status is CubeOutcomeStatus.REJECTED
    assert rejected.reason


def test_video_tool_errors_are_retried(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x")
    transport = _FakeTransport([{"logo": 0.0, "watermark": 0.0}])
    missing_tool = _FakeExtractor(5.0)
    missing_tool.error = FileNotFoundError("ffprobe")
    outcome = _outcome(
        ClefCube(transport=transport, extractor=missing_tool).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    timeout = _FakeExtractor(5.0)
    timeout.frame_error = TimeoutError("ffmpeg")
    retry = _outcome(
        ClefCube(transport=transport, extractor=timeout).run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert retry.status is CubeOutcomeStatus.RETRY


def test_default_extractor_maps_ffprobe_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x")
    transport = _FakeTransport([{"logo": 0.0, "watermark": 0.0}])
    cube = ClefCube(transport=transport)

    def missing(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(clef_module.subprocess, "run", missing)
    tool = _outcome(
        cube.run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert tool.status is CubeOutcomeStatus.RETRY

    def broken(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="bad")

    monkeypatch.setattr(clef_module.subprocess, "run", broken)
    source = _outcome(
        cube.run(
            [CubeItem(key="k", inputs={"media": str(video), "kind": "video"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert source.status is CubeOutcomeStatus.REJECTED


def test_default_extractor_restricts_protocols_and_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x")
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        if command[0] == "ffprobe":
            payload = json.dumps({"format": {"duration": "5.0"}})
            return subprocess.CompletedProcess(command, 0, stdout=payload, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout=b"png", stderr=b"")

    monkeypatch.setattr(clef_module.subprocess, "run", fake_run)
    extractor = clef_module._FfmpegExtractor()
    assert extractor.probe(video, timeout=30.0) == 5.0
    assert extractor.frame_png(video, 1.0, timeout=30.0) == b"png"
    assert len(calls) == 2
    probe_command, frame_command = calls
    for command in (probe_command, frame_command):
        input_index = command.index("-i") if command[0] == "ffmpeg" else command.index(str(video))
        assert command[command.index("-protocol_whitelist") + 1] == "file"
        assert command.index("-protocol_whitelist") < input_index
        assert command[command.index("-f") + 1] == "mp4"
        assert command.index("-f") < input_index
        assert command[-1] == str(video) or command[input_index + 1] == str(video)
    assert frame_command[1] == "-nostdin"
    assert frame_command.index("-nostdin") < frame_command.index("-i")


def test_http_payload_and_response_parsing(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    seen: dict[str, Any] = {}
    answers = {
        "answers": {
            "logo": {"noul": 0.2},
            "watermark": {"noul": 0.3},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=answers, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        cube = ClefCube(settings=_settings(), client=http)
        outcome = _outcome(
            cube.run(
                [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
                _config(),
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["scores"] == {"logo": 0.2, "watermark": 0.3}
    assert seen["url"] == "http://llm.test/v1/systemone"
    assert seen["auth"] == "Bearer super-secret-key"
    body = seen["body"]
    assert body["model"] == "clef-model"
    assert body["questions"] == _QUESTIONS
    assert base64.b64decode(body["images"][0]).startswith(b"\x89PNG")


def test_http_error_status_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = _image(tmp_path / "image.png")
    item = CubeItem(key="k", inputs={"media": str(png), "kind": "image"})

    def run_status(status: int, *, connect_error: bool = False) -> tuple[CubeOutcome, int]:
        calls: list[int] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            if connect_error:
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(status, text="error-body", request=request)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            cube = ClefCube(settings=_settings(), client=http, sleep=sleeps.append)
            outcome = _outcome(cube.run([item], _config(), context=_CONTEXT))
        assert len(calls) == (
            2 if status in {408, 425, 429} or status >= 500 or connect_error else 1
        )
        if connect_error or status in {408, 425, 429} or status >= 500:
            assert sleeps == [1.0]
        return outcome, len(calls)

    for status in (401, 403, 400, 404):
        outcome, _ = run_status(status)
        assert outcome.status is CubeOutcomeStatus.FAILED
        assert str(status) in (outcome.reason or "")
    for status in (408, 425, 429, 500, 503):
        outcome, _ = run_status(status)
        assert outcome.status is CubeOutcomeStatus.RETRY
    network, _ = run_status(0, connect_error=True)
    assert network.status is CubeOutcomeStatus.RETRY


@pytest.mark.parametrize(
    "payload",
    [
        {"answers": {"logo": {"noul": 0.1}}},
        {"answers": {"logo": {"noul": True}, "watermark": {"noul": 0.1}}},
        {"answers": {"logo": {"noul": "high"}, "watermark": {"noul": 0.1}}},
        {"answers": {"logo": {"noul": 1.5}, "watermark": {"noul": 0.1}}},
        {"answers": []},
        {},
    ],
)
def test_invalid_model_answer_is_retried_not_ok(tmp_path: Path, payload: Any) -> None:
    png = _image(tmp_path / "image.png")
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=payload, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        outcome = _outcome(
            ClefCube(settings=_settings(), client=http).run(
                [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
                _config(),
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert len(calls) == 1


def test_broken_json_body_is_retried_once(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=b"not-json", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        outcome = _outcome(
            ClefCube(settings=_settings(), client=http).run(
                [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
                _config(),
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert len(calls) == 1


def test_fake_transport_invalid_score_is_retry(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    transport = _FakeTransport([{"logo": 0.5, "watermark": True}])
    outcome = _outcome(
        ClefCube(transport=transport).run(
            [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
            _config(),
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.RETRY


def test_missing_env_key_and_invalid_env_are_permanent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png = _image(tmp_path / "image.png")
    item = CubeItem(key="k", inputs={"media": str(png), "kind": "image"})
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(CubePermanentError):
        resolve("clef").run([item], _config(), context=_CONTEXT)
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "not-a-url")
    with pytest.raises(CubePermanentError):
        resolve("clef").run([item], _config(), context=_CONTEXT)


def test_secrets_image_and_body_are_not_logged(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                503,
                text="body-with-super-secret-key",
                request=request,
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            outcome = _outcome(
                ClefCube(settings=_settings(), client=http, sleep=lambda _: None).run(
                    [CubeItem(key="k", inputs={"media": str(png), "kind": "image"})],
                    _config(),
                    context=_CONTEXT,
                )
            )
    finally:
        logger.remove(sink_id)
    assert outcome.status is CubeOutcomeStatus.RETRY
    joined = "\n".join(messages)
    assert "super-secret-key" not in joined
    assert "body-with-super-secret-key" not in joined
    assert base64.b64encode(png.read_bytes()).decode("ascii") not in joined
