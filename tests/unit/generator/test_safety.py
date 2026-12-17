"""Clef safety check: preflight, frame points, thresholds and fail-closed errors."""

from __future__ import annotations

import base64
import json
import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import GeneratorError, SafetyError
from content_factory.services import clef as shared_clef
from content_factory.services.generator import media, safety
from content_factory.services.generator.plan import _PlannedItem, plan_batch

_KEYS = ("back", "short_skirt", "cleavage", "all_skin", "nude")


def _settings(**overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "OPENAI_BASE_URL": "http://llm.test/v1",
        "OPENAI_API_KEY": "secret",
        "clef_model": "clef",
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _answers(**scores: float) -> dict[str, Any]:
    values = dict.fromkeys(_KEYS, 0.01)
    values.update(scores)
    return {"answers": {key: {"noul": value} for key, value in values.items()}}


def _client(handler: Any, settings: GeneratorSettings | None = None) -> safety.ClefClient:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return safety.ClefClient(settings or _settings(), client=http)


def test_frame_points_are_uniform_and_include_the_last_frame() -> None:
    points = safety.frame_points(5.0, 12)

    assert len(points) == 12
    assert points[0] == pytest.approx(0.1)
    assert points[-1] == pytest.approx(4.95)
    assert list(points) == sorted(points)
    assert len(set(points)) == 12


def test_short_video_gets_one_frame_and_zero_duration_fails() -> None:
    assert safety.frame_points(0.4, 12) == (pytest.approx(0.35),)

    with pytest.raises(SafetyError, match="положительной"):
        safety.frame_points(0.0, 12)


def test_client_sends_the_systemone_payload_and_parses_answers() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_answers(back=0.04), request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http)
        scores = client.scores(b"\x89PNG-frame")

    assert seen["url"] == "http://llm.test/v1/systemone"
    assert seen["authorization"] == "Bearer secret"
    body = seen["body"]
    assert body["model"] == "clef"
    assert body["state"]
    assert base64.b64decode(body["images"][0]) == b"\x89PNG-frame"
    assert set(body["questions"]) == set(_KEYS)
    assert all(question["type"] == "noul" for question in body["questions"].values())
    assert scores["back"] == pytest.approx(0.04)


@pytest.mark.parametrize(
    "payload",
    [
        {"answers": {key: {"noul": 0.1} for key in _KEYS if key != "nude"}},
        {"answers": {key: {"noul": 0.1} for key in _KEYS} | {"nude": {"noul": "high"}}},
        {"answers": {key: {"noul": 1.5} for key in _KEYS}},
        {"answers": []},
        {},
    ],
)
def test_invalid_answers_fail_closed(payload: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http)
        with pytest.raises(SafetyError):
            client.scores(b"png")


def test_5xx_is_retried_once_then_fails() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text="busy", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http, sleep=sleeps.append)
        with pytest.raises(SafetyError, match="2 попытки"):
            client.scores(b"png")

    assert len(calls) == 2
    assert sleeps == [1.0]


def test_network_error_is_retried_once() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("down", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http, sleep=lambda seconds: None)
        with pytest.raises(SafetyError, match="не ответил"):
            client.scores(b"png")

    assert len(calls) == 2


def test_client_error_is_not_retried() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, text="no key", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http)
        with pytest.raises(SafetyError, match="код 401"):
            client.scores(b"png")

    assert len(calls) == 1


def test_preflight_makes_one_synthetic_request() -> None:
    images: list[bytes] = []

    class _Clef:
        def scores(self, png: bytes) -> dict[str, float]:
            images.append(png)
            return dict.fromkeys(_KEYS, 0.0)

    checker = safety.FrameChecker(_settings(), client=_Clef())

    checker.preflight()

    assert len(images) == 1
    assert images[0].startswith(b"\x89PNG")


def test_frame_reason_uses_the_nude_threshold() -> None:
    settings = _settings()
    safe = dict.fromkeys(_KEYS, 0.0)

    assert safety.frame_reason(safe, settings) is None
    assert safety.frame_reason(safe | {"back": 0.5}, settings) is not None
    assert safety.frame_reason(safe | {"short_skirt": 0.49}, settings) is None
    assert safety.frame_reason(safe | {"nude": 0.3}, settings) is not None
    assert safety.frame_reason(safe | {"nude": 0.29}, settings) is None


def _item(tmp_path: Path) -> _PlannedItem:
    profile = fixture_profile(tmp_path / "profiles", looks=20)
    return plan_batch(profile, 1, "run", rng=random.Random(1))[0]


def test_verify_checks_twelve_frames_and_reports_the_bad_one(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)
    moments: list[float] = []
    timeouts: list[float] = []
    calls: list[bytes] = []

    def probe(path: Path, *, timeout: float) -> media._MediaInfo:
        timeouts.append(timeout)
        return media._MediaInfo(
            path=path,
            duration=5.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=20_000,
        )

    def frame(path: Path, seconds: float, *, timeout: float) -> bytes:
        del path
        moments.append(seconds)
        timeouts.append(timeout)
        return b"png"

    class _Clef:
        def scores(self, png: bytes) -> dict[str, float]:
            calls.append(png)
            if len(calls) < 12:
                return dict.fromkeys(_KEYS, 0.0)
            return dict.fromkeys(_KEYS, 0.0) | {"back": 0.9}

    monkeypatch.setattr(media, "probe", probe)
    monkeypatch.setattr(media, "frame_png", frame)

    reason = safety.verify_source(_Clef(), _settings(), item, tmp_path / "source.mp4", 1)

    assert len(moments) == 12
    assert moments[-1] == pytest.approx(4.95)
    assert timeouts == [20.0] * 13
    assert reason is not None
    assert "кадр 12/12" in reason
    assert "back 0.90" in reason


def test_short_source_is_checked_with_one_frame(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)
    moments: list[float] = []

    def probe(path: Path, *, timeout: float) -> media._MediaInfo:
        del timeout
        return media._MediaInfo(
            path=path,
            duration=0.4,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=20_000,
        )

    def frame(path: Path, seconds: float, *, timeout: float) -> bytes:
        del path, timeout
        moments.append(seconds)
        return b"png"

    class _Clef:
        def scores(self, png: bytes) -> dict[str, float]:
            del png
            return dict.fromkeys(_KEYS, 0.0)

    monkeypatch.setattr(media, "probe", probe)
    monkeypatch.setattr(media, "frame_png", frame)

    assert safety.verify_source(_Clef(), _settings(), item, tmp_path / "source.mp4", 1) is None
    assert moments == [pytest.approx(0.35)]


def test_frame_extraction_error_fails_closed(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)
    timeouts: list[float] = []

    def probe(path: Path, *, timeout: float) -> media._MediaInfo:
        timeouts.append(timeout)
        return media._MediaInfo(
            path=path,
            duration=5.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=20_000,
        )

    def frame(path: Path, seconds: float, *, timeout: float) -> bytes:
        del path, seconds
        timeouts.append(timeout)
        raise GeneratorError("ffmpeg упал")

    class _Clef:
        def scores(self, png: bytes) -> dict[str, float]:
            del png
            raise AssertionError("no frame should reach Clef")

    monkeypatch.setattr(media, "probe", probe)
    monkeypatch.setattr(media, "frame_png", frame)

    with pytest.raises(SafetyError, match="не извлечён"):
        safety.verify_source(_Clef(), _settings(), item, tmp_path / "source.mp4", 1)

    assert timeouts == [20.0, 20.0]


def test_disabled_safety_skips_the_probe(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)

    def probe(path: Path, *, timeout: float) -> media._MediaInfo:
        del path, timeout
        raise AssertionError("disabled safety must not probe the source")

    monkeypatch.setattr(media, "probe", probe)

    assert (
        safety.verify_source(
            _ClefNoCalls(),
            _settings(safety_enabled=False),
            item,
            tmp_path / "source.mp4",
            1,
        )
        is None
    )


class _ClefNoCalls:
    """Clef transport that must never be asked."""

    def scores(self, png: bytes) -> dict[str, float]:
        del png
        raise AssertionError("disabled safety must not call Clef")


def test_client_sends_no_authorization_without_a_key() -> None:
    seen: dict[str, Any] = {}
    settings = GeneratorSettings(OPENAI_BASE_URL="http://llm.test/v1")

    def handler(request: httpx.Request) -> httpx.Response:
        seen["has_authorization"] = "Authorization" in request.headers
        return httpx.Response(200, json=_answers(), request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        safety.ClefClient(settings, client=http).scores(b"png")

    assert seen["has_authorization"] is False


def test_client_rejects_a_key_with_control_characters() -> None:
    settings = GeneratorSettings(
        OPENAI_BASE_URL="http://llm.test/v1",
        OPENAI_API_KEY="bad\nkey",
    )

    with pytest.raises(SafetyError, match="недопустимые символы"):
        safety.ClefClient(settings).scores(b"png")


def test_unreadable_source_fails_closed(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)
    monkeypatch.setattr(media, "probe", lambda path, *, timeout: None)

    with pytest.raises(SafetyError, match="не удалось прочитать"):
        safety.verify_source(_ClefNoCalls(), _settings(), item, tmp_path / "source.mp4", 1)


def test_single_requested_frame_is_the_last_one_and_checker_builds_its_client() -> None:
    assert safety.frame_points(5.0, 1) == (pytest.approx(4.95),)
    assert isinstance(safety.FrameChecker(_settings())._client, safety.ClefClient)


def test_clef_request_timeout_is_short() -> None:
    client = safety.ClefClient(_settings())

    assert client._timeout == 30.0


def test_safety_client_builds_on_the_shared_transport() -> None:
    client = safety.ClefClient(_settings())

    assert isinstance(client, shared_clef.ClefClient)
    assert [name for name, _ in client._questions] == list(_KEYS)


def test_any_request_error_is_retried_once() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.DecodingError("bad body", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http, sleep=lambda seconds: None)
        with pytest.raises(SafetyError, match="не ответил"):
            client.scores(b"png")

    assert len(calls) == 2


def test_rate_limit_is_retried_once_then_succeeds() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, text="slow down", request=request)
        return httpx.Response(200, json=_answers(back=0.04), request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = safety.ClefClient(_settings(), client=http, sleep=sleeps.append)
        scores = client.scores(b"png")

    assert len(calls) == 2
    assert sleeps == [1.0]
    assert scores["back"] == pytest.approx(0.04)


def test_verify_video_supports_custom_questions_and_thresholds(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "copy.mp4"
    source.write_bytes(b"video")
    seen: list[tuple[str, float]] = []
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(media, "frame_png", lambda path, seconds, *, timeout=20.0: b"png")

    class _Client:
        def scores(self, png: bytes) -> dict[str, float]:
            assert png == b"png"
            return {"glitch": 0.7, "blur": 0.1}

        def __init__(self) -> None:
            self.questions = None

    client = _Client()
    reason = safety.verify_video(
        client,
        source,
        thresholds={"glitch": 0.6, "blur": 0.5},
        frames=3,
        timeout=10,
        label="copy",
        attempt=2,
    )

    assert reason is not None and "glitch" in reason
    seen.extend({"glitch": 0.6}.items())
    assert seen == [("glitch", 0.6)]


def test_frame_reason_uses_custom_thresholds() -> None:
    assert safety.frame_reason({"glitch": 0.4}, thresholds={"glitch": 0.5}) is None
    assert "glitch" in (safety.frame_reason({"glitch": 0.5}, thresholds={"glitch": 0.5}) or "")
    with pytest.raises(SafetyError, match="glitch"):
        safety.frame_reason({}, thresholds={"glitch": 0.5})


def _check_context(tmp_path: Path):
    from datetime import UTC, datetime

    from content_factory.services.production.profile_checks import CheckContext

    return CheckContext(
        profile=object(),
        profile_id="uniq/shorts_ru",
        source_path="sources/ru/uniq/shorts_ru/clip.mp4",
        copy_index=1,
        run_id="run",
        item="copy.mp4",
        published_path="uniq/copy.mp4",
        output_sha256="a" * 64,
        source_sha256="b" * 64,
        output_path=tmp_path / "copy.mp4",
        data_dir=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _vision_context(tmp_path: Path, *, with_text: bool = False):
    from types import SimpleNamespace

    from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod

    pipeline = (
        (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.TEXT, PipelineBlock.ASSEMBLY)
        if with_text
        else (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.ASSEMBLY)
    )
    return replace(
        _check_context(tmp_path),
        profile=SimpleNamespace(method=ProductionMethod.UNIQUEIZATION, pipeline=pipeline),
    )


def test_profile_clef_adapter_uses_profile_questions_thresholds_and_model(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")
    captured: dict[str, Any] = {}

    class _FakeClef:
        def __init__(self, settings, *, questions, state, model, attempts, timeout) -> None:
            captured.update(
                questions=questions,
                state=state,
                model=model,
                attempts=attempts,
                timeout=timeout,
            )

        def scores(self, png: bytes) -> dict[str, float]:
            return {"glitch": 0.8, "blur": 0.1}

    monkeypatch.setattr(profile_checks, "ClefClient", _FakeClef)
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(media, "frame_png", lambda path, seconds, *, timeout=20.0: b"png")
    check = ProfileCheck(
        id="clef_copy",
        kind="clef",
        enabled=True,
        stage="qc",
        questions={"glitch": "артефакты", "blur": "размытие"},
        thresholds={"glitch": 0.7},
        frames=2,
        attempts=3,
        timeout_seconds=12,
        model="clef-custom",
    )

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.transient is False and run.permanent is False
    assert run.reason and "glitch" in run.reason
    assert captured == {
        "questions": {"glitch": "артефакты", "blur": "размытие"},
        "state": "Кадр из вертикального видео.",
        "model": "clef-custom",
        "attempts": 3,
        "timeout": 12.0,
    }
    assert json.loads(run.results_json() or "[]")[0]["status"] == "failed"


def test_profile_deterministic_safety_never_passes_without_clef(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")

    class _FailingClef:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def scores(self, png: bytes) -> dict[str, float]:
            raise SafetyError("Clef недоступен")

    monkeypatch.setattr(profile_checks, "ClefClient", _FailingClef)
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(media, "frame_png", lambda path, seconds, *, timeout=20.0: b"png")
    check = ProfileCheck(id="safety", kind="deterministic", enabled=True, stage="qc")

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.transient is True
    assert "Clef" in (run.reason or "")


def test_profile_llm_text_check_judges_actual_artifact_text(tmp_path: Path) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    captured: dict[str, str] = {}
    answer = json.dumps(
        {"scores": {"clarity": 9}, "reasons": {"clarity": "ясно"}},
        ensure_ascii=False,
    )

    class _Judge:
        def write(self, system_prompt: str, user_prompt: str = "") -> str:
            captured.update(system=system_prompt, user=user_prompt)
            return answer

    context = replace(_check_context(tmp_path), artifact_text="Основной текст карточки")
    check = ProfileCheck(
        id="text_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        criteria_prompts={"clarity": "текст читается"},
        pass_score=80,
        artifact="text",
        params={"rules": "ПРАВИЛА ПРОФИЛЯ"},
    )

    run = profile_checks.run_profile_checks(
        [check],
        context,
        settings=_settings(),
        text_client=_Judge(),
    )

    assert run.passed is True
    assert "ПРАВИЛА ПРОФИЛЯ" in captured["user"]
    assert "Основной текст карточки" in captured["user"]
    assert context.published_path not in captured["user"]


def test_profile_llm_text_check_fails_closed_without_artifact(tmp_path: Path) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    class _NoJudge:
        def write(self, system_prompt: str, user_prompt: str = "") -> str:
            raise AssertionError("судья не должен вызываться без текста")

    check = ProfileCheck(
        id="text_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=80,
        artifact="card",
        params={"rules": "ПРАВИЛА ПРОФИЛЯ"},
    )

    run = profile_checks.run_profile_checks(
        [check],
        _check_context(tmp_path),
        settings=_settings(),
        text_client=_NoJudge(),
    )

    assert run.passed is False and run.transient is False and run.permanent is False
    assert "текстов" in (run.reason or "")


def test_profile_llm_check_auto_selects_vision_for_uniq_copy_without_text(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(
        media, "frame_png", lambda path, seconds, *, timeout=20.0: f"png-{seconds}".encode()
    )
    answer = json.dumps({"scores": {"clarity": 9}, "reasons": {"clarity": "ясно"}})
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"content": answer}}]}, request=request
        )

    check = ProfileCheck(
        id="vision_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        frames=2,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        run = profile_checks.run_profile_checks(
            [check],
            _vision_context(tmp_path),
            settings=_settings(),
            vision_client=http,
        )

    assert run.passed is True
    assert len(requests) == 1
    content = requests[0]["messages"][1]["content"]
    assert len([part for part in content if part["type"] == "image_url"]) == 2


def test_profile_llm_card_check_reads_saved_card_of_generation_copy(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
    from content_factory.services.generator import profile_checks

    output = tmp_path / "source" / "copy.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"video")
    card = tmp_path / "text" / "copy.json"
    card.parent.mkdir(parents=True)
    card.write_text('{"blocks": [{"lines": ["Сохранённая карточка"]}]}', encoding="utf-8")
    captured: dict[str, str] = {}
    answer = json.dumps({"scores": {"clarity": 9}, "reasons": {"clarity": "ясно"}})

    class _Judge:
        def write(self, system_prompt: str, user_prompt: str = "") -> str:
            captured.update(system=system_prompt, user=user_prompt)
            return answer

    context = replace(
        _check_context(tmp_path),
        output_path=output,
        profile=SimpleNamespace(
            method=ProductionMethod.GENERATION,
            pipeline=(
                PipelineBlock.GENERATION,
                PipelineBlock.TEXT,
                PipelineBlock.ASSEMBLY,
            ),
        ),
    )
    check = ProfileCheck(
        id="card_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        artifact="card",
    )

    run = profile_checks.run_profile_checks(
        [check], context, settings=_settings(), text_client=_Judge()
    )

    assert run.passed is True
    assert "Сохранённая карточка" in captured["user"]


def test_profile_clef_rejects_unknown_threshold_question_at_runtime(tmp_path: Path) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    check = ProfileCheck(
        id="clef_copy",
        kind="clef",
        enabled=True,
        stage="qc",
        thresholds={"ghost": 0.5},
    )

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.permanent is True and run.transient is False
    assert "неизвестного вопроса" in (run.reason or "")


def test_profile_deterministic_video_rejects_duration_mismatch(tmp_path: Path, monkeypatch) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks
    from content_factory.services.generator import qa as generator_qa

    (tmp_path / "copy.mp4").write_bytes(b"video")
    info = media._MediaInfo(
        path=tmp_path / "copy.mp4",
        duration=8.0,
        width=512,
        height=896,
        has_video=True,
        has_audio=False,
        size=20_000,
    )
    monkeypatch.setattr(generator_qa, "probe", lambda path: info)
    check = ProfileCheck(
        id="mp4",
        kind="deterministic",
        enabled=True,
        stage="qc",
        params={
            "expected_seconds": 5.0,
            "width": 512,
            "height": 896,
            "expect_audio": False,
        },
    )

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.transient is False and run.permanent is False
    assert "длительность" in (run.reason or "")


def test_profile_deterministic_video_requires_expectations(tmp_path: Path) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    check = ProfileCheck(id="mp4", kind="deterministic", enabled=True, stage="qc")

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.permanent is True and run.transient is False
    assert "длительность" in (run.reason or "")


def test_profile_deterministic_video_derives_expectations_from_source(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.schemas.profiles.registry import ProductionMethod
    from content_factory.services.generator import profile_checks
    from content_factory.services.generator import qa as generator_qa

    source = tmp_path / "sources" / "ru" / "uniq" / "shorts_ru" / "clip.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    output = tmp_path / "copy.mp4"
    output.write_bytes(b"copy")
    source_info = media._MediaInfo(
        path=source,
        duration=5.0,
        width=512,
        height=896,
        has_video=True,
        has_audio=True,
        size=20_000,
    )
    copy_info = replace(source_info, path=output)
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, **kwargs: source_info if path == source else copy_info,
    )
    monkeypatch.setattr(generator_qa, "probe", lambda path: copy_info)
    context = replace(
        _check_context(tmp_path),
        profile=SimpleNamespace(
            method=ProductionMethod.UNIQUEIZATION,
            width=0,
            height=0,
            audio_tracks=(),
            fps=0,
            frames=0,
        ),
        output_path=output,
    )
    check = ProfileCheck(id="mp4", kind="deterministic", enabled=True, stage="qc")

    run = profile_checks.run_profile_checks([check], context, settings=_settings())

    assert run.passed is True


def test_profile_deterministic_errors_are_permanent(tmp_path: Path, monkeypatch) -> None:
    from content_factory.exceptions.generator import GeneratorError, ProfileError
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")
    check = ProfileCheck(
        id="check_declared",
        kind="deterministic",
        enabled=True,
        stage="qc",
        params={
            "checks": ["mp4"],
            "expected_seconds": 5.0,
            "width": 512,
            "height": 896,
            "expect_audio": False,
        },
    )
    for error in (ProfileError("битый профиль"), GeneratorError("нет обработчика")):

        def fail(*args, _error=error, **kwargs):
            raise _error

        monkeypatch.setattr(profile_checks.generator_qa, "check_declared", fail)
        run = profile_checks.run_profile_checks(
            [check], _check_context(tmp_path), settings=_settings()
        )
        assert run.passed is False and run.permanent is True and run.transient is False
        assert str(error) in (run.reason or "")


def test_profile_llm_text_check_fails_closed_when_card_is_missing(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")

    def no_vision(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("vision не должен вызываться для card-проверки")

    monkeypatch.setattr(media, "probe", no_vision)
    monkeypatch.setattr(media, "frame_png", no_vision)
    check = ProfileCheck(
        id="text_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        artifact="card",
        params={"rules": "ПРАВИЛА ПРОФИЛЯ"},
    )

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.transient is False and run.permanent is False
    assert "текстов" in (run.reason or "")


def test_profile_llm_text_check_passes_profile_timeout_to_text_client(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    captured: dict[str, Any] = {}
    answer = json.dumps({"scores": {"clarity": 9}, "reasons": {"clarity": "ясно"}})

    class _FakeClient:
        def __init__(self, settings: GeneratorSettings, **kwargs: Any) -> None:
            captured.update(kwargs)

        def write(self, system_prompt: str, user_prompt: str = "") -> str:
            return answer

    monkeypatch.setattr(profile_checks, "TextClient", _FakeClient)
    context = replace(_check_context(tmp_path), artifact_text="Текст карточки")
    check = ProfileCheck(
        id="text_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        timeout_seconds=17.5,
        artifact="text",
    )

    run = profile_checks.run_profile_checks([check], context, settings=_settings())

    assert run.passed is True
    assert captured["timeout"] == pytest.approx(17.5)
    assert captured["temperature"] == 0.0


def test_profile_clef_adapter_fails_closed_on_client_error(tmp_path: Path, monkeypatch) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")

    class _FakeClef:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def scores(self, png: bytes) -> dict[str, float]:
            raise SafetyError("Clef недоступен")

    monkeypatch.setattr(profile_checks, "ClefClient", _FakeClef)
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(media, "frame_png", lambda path, seconds, *, timeout=20.0: b"png")
    check = ProfileCheck(id="clef_copy", kind="clef", enabled=True, stage="qc")

    run = profile_checks.run_profile_checks([check], _check_context(tmp_path), settings=_settings())

    assert run.passed is False and run.transient is True
    assert "Clef" in (run.reason or "")


def test_profile_vision_adapter_sends_frames_and_parses_custom_verdict(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(
        media, "frame_png", lambda path, seconds, *, timeout=20.0: f"png-{seconds}".encode()
    )
    requests: list[dict[str, Any]] = []
    answer = json.dumps(
        {
            "scores": {"clarity": 9, "watermark": 8},
            "reasons": {"clarity": "ясно", "watermark": "нет"},
        },
        ensure_ascii=False,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        assert request.headers["Authorization"] == "Bearer secret"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": answer}}]}, request=request
        )

    check = ProfileCheck(
        id="vision_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity", "watermark"),
        criteria_prompts={"clarity": "кадр читается"},
        floors={"clarity": 7, "watermark": 7},
        pass_score=70,
        model="vision-model",
        frames=2,
        timeout_seconds=30,
        artifact="video",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        run = profile_checks.run_profile_checks(
            [check],
            _vision_context(tmp_path),
            settings=_settings(),
            vision_client=http,
        )

    assert run.passed is True
    assert len(requests) == 1
    payload = requests[0]
    assert payload["model"] == "vision-model"
    assert payload["temperature"] == 0
    user = payload["messages"][1]["content"]
    images = [part for part in user if part["type"] == "image_url"]
    assert len(images) == 2
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "clarity" in payload["messages"][0]["content"]


def test_profile_vision_adapter_rejects_bad_verdict_and_http_errors(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        media,
        "probe",
        lambda path, *, timeout=20.0: media._MediaInfo(
            path=path,
            duration=4.0,
            width=512,
            height=896,
            has_video=True,
            has_audio=False,
            size=20_000,
        ),
    )
    monkeypatch.setattr(media, "frame_png", lambda path, seconds, *, timeout=20.0: b"png")
    check = ProfileCheck(
        id="vision_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        model="vision-model",
        frames=1,
        artifact="video",
    )
    low = json.dumps({"scores": {"clarity": 2}, "reasons": {"clarity": "плохо"}})

    def fail_quality(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": low}}]}, request=request
        )

    with httpx.Client(transport=httpx.MockTransport(fail_quality)) as http:
        run = profile_checks.run_profile_checks(
            [check], _vision_context(tmp_path), settings=_settings(), vision_client=http
        )

    assert run.passed is False and run.transient is False and run.permanent is False

    def no_vision(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "images unsupported"}, request=request)

    with httpx.Client(transport=httpx.MockTransport(no_vision)) as http:
        run = profile_checks.run_profile_checks(
            [check], _vision_context(tmp_path), settings=_settings(), vision_client=http
        )

    assert run.passed is False and run.transient is True
    assert all(result.status == "error" for result in run.results)


def test_profile_llm_video_check_rejected_for_profile_with_text_step(
    tmp_path: Path, monkeypatch
) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    (tmp_path / "copy.mp4").write_bytes(b"video")

    def no_probe(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("кадры не должны извлекаться при наличии text-шага")

    monkeypatch.setattr(media, "probe", no_probe)
    check = ProfileCheck(
        id="vision_qc",
        kind="llm",
        enabled=True,
        stage="qc",
        criteria=("clarity",),
        pass_score=70,
        artifact="video",
    )

    run = profile_checks.run_profile_checks(
        [check], _vision_context(tmp_path, with_text=True), settings=_settings()
    )

    assert run.passed is False and run.transient is False and run.permanent is False
    assert "text" in (run.reason or "")


def test_profile_check_combinations_run_in_declaration_order(tmp_path: Path, monkeypatch) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    context = _check_context(tmp_path)
    clef = ProfileCheck(id="clef_qc", kind="clef", enabled=True, stage="qc")
    llm = ProfileCheck(id="llm_qc", kind="llm", enabled=True, stage="qc")
    deterministic = ProfileCheck(id="mp4", kind="deterministic", enabled=True, stage="qc")
    calls: list[str] = []

    def fake_one(check, ctx, *, settings, vision_client, text_client):
        calls.append(check.id)

    monkeypatch.setattr(profile_checks, "_run_one", fake_one)
    for checks, expected in (
        ((), []),
        ((clef,), ["clef_qc"]),
        ((llm,), ["llm_qc"]),
        ((clef, llm), ["clef_qc", "llm_qc"]),
        ((deterministic, clef, llm), ["mp4", "clef_qc", "llm_qc"]),
    ):
        calls.clear()
        run = profile_checks.run_profile_checks(checks, context, settings=_settings())
        assert run.passed is True
        assert calls == expected
        assert len(run.results) == len(expected)


def test_uniq_qc_profile_combinations_select_only_enabled_stage_checks(tmp_path: Path) -> None:
    from content_factory.schemas.profiles.checks import ProfileCheck
    from content_factory.services.generator import profile_checks

    checks = (
        ProfileCheck(id="clef_off", kind="clef", enabled=False, stage="qc"),
        ProfileCheck(id="clef_qc", kind="clef", enabled=True, stage="qc"),
        ProfileCheck(id="llm_uniq", kind="llm", enabled=True, stage="uniq"),
        ProfileCheck(id="judge_text", kind="llm", enabled=True, stage="text"),
        ProfileCheck(id="mp4", kind="deterministic", enabled=True, stage="qc"),
    )

    selected = profile_checks.selected_checks(checks)

    assert [(check.id, check.kind) for check in selected] == [
        ("clef_qc", "clef"),
        ("llm_uniq", "llm"),
        ("mp4", "deterministic"),
    ]
