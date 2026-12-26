"""Universal LLM cube: prompts, images, schema, verdict and HTTP mapping."""

from __future__ import annotations

import base64
import json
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
from content_factory.services.cubes import LlmCube, resolve

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))


def _settings(**overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "OPENAI_BASE_URL": "http://llm.test/v1",
        "OPENAI_API_KEY": "super-secret-key",
        "model": "writer-model",
        "judge_model": "judge-model",
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _config(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {"prompt": "Привет, {name}!"}
    values.update(overrides)
    return values


def _outcome(result: CubeResult) -> CubeOutcome:
    assert len(result.outcomes) == 1
    return result.outcomes[0]


def _image(path: Path, fmt: str = "PNG") -> Path:
    Image.new("RGB", (2, 2), (10, 20, 30)).save(path, format=fmt)
    return path


class _FakeTransport:
    """LLM transport returning scripted answers and recording payloads."""

    def __init__(self, answers: list[Any]) -> None:
        self._answers = answers
        self.payloads: list[dict[str, Any]] = []

    def complete(self, payload: dict[str, Any]) -> str:
        self.payloads.append(payload)
        index = min(len(self.payloads) - 1, len(self._answers) - 1)
        answer = self._answers[index]
        if isinstance(answer, Exception):
            raise answer
        return str(answer)


def test_passport_and_registry_builtin() -> None:
    cube = resolve("llm")
    assert cube.passport.name == "llm"
    assert cube.passport.work_type is WorkType.LLM
    assert "судейство" in cube.passport.description.lower() or "LLM" in cube.passport.description


@pytest.mark.parametrize(
    "config",
    [
        [],
        {"role": "other"},
        {"role": True},
        {"role": []},
        {"model": ""},
        {"model": 5},
        {"temperature": "0.5"},
        {"temperature": True},
        {"temperature": float("nan")},
        {"system": ""},
        {"system": "   "},
        {"system": 5},
        {"prompt": ""},
        {"prompt": 5},
        {"image_input": ""},
        {"image_input": 5},
        {"schema": []},
        {"schema": {"a": []}},
        {"schema": {"a": {}}},
        {"schema": {"a": {"type": "nope"}}},
        {"schema": {"a": {"type": "string", "required": "yes"}}},
        {"schema": {"a": {"type": "number", "min": "0"}}},
        {"schema": {"a": {"type": "number", "min": float("nan")}}},
        {"schema": {"a": {"type": "number", "min": 5, "max": 1}}},
        {"schema": {"a": {"type": "string", "min": 1}}},
        {"schema": {"a": {"type": "string", "enum": []}}},
        {"schema": {"a": {"type": "string", "enum": "x"}}},
        {"schema": {"a": {"type": "string", "enum": [set()]}}},
        {"verdict": []},
        {"verdict": {}},
        {"verdict": {"scores": {}, "pass_score": 80}},
        {"verdict": {"scores": {"a": {"max": 0}}, "pass_score": 80}},
        {"verdict": {"scores": {"a": {"max": True}}, "pass_score": 80}},
        {"verdict": {"scores": {"a": {"max": 10, "floor": 11}}, "pass_score": 80}},
        {"verdict": {"scores": {"a": {"max": 10, "floor": -1}}, "pass_score": 80}},
        {"verdict": {"scores": {"a": {"max": 10}}, "pass_score": "80"}},
        {"verdict": {"scores": {"a": {"max": 10}}, "pass_score": 101}},
        {"verdict": {"scores": {"a": {"max": 10}}, "pass_score": float("inf")}},
        {"batch": []},
        {"batch": True},
        {"batch": {"size": "10"}},
        {"batch": {"size": True}},
        {"batch": {"size": 0}},
        {"batch": {"size": 101}},
        {"batch": {}},
        {
            "prompt": "x",
            "batch": {},
            "verdict": {"scores": {"a": {"max": 10}}, "pass_score": 80},
        },
        {"prompt": "x", "batch": {}, "image_input": "image"},
    ],
)
def test_invalid_config_raises_before_requests(config: Any) -> None:
    transport = _FakeTransport(["ok"])
    cube = LlmCube(settings=_settings(), transport=transport)
    item = CubeItem(key="k", inputs={"name": "мир"})
    with pytest.raises(CubePermanentError):
        cube.run([item], config, context=_CONTEXT)
    with pytest.raises(CubePermanentError):
        cube.run([], config, context=_CONTEXT)
    assert transport.payloads == []


def test_generate_defaults_system_prompt_and_outputs() -> None:
    transport = _FakeTransport(["Готовый текст"])
    cube = LlmCube(settings=_settings(), transport=transport)
    outcome = _outcome(
        cube.run(
            [
                CubeItem(
                    key="k",
                    inputs={"name": "Иван", "topic": "знакомство"},
                )
            ],
            {
                "system": "Ты помощник по теме {topic}.",
                "prompt": "Привет, {name}!",
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "text": "Готовый текст",
        "data": None,
        "model": "writer-model",
    }
    payload = transport.payloads[0]
    assert payload["model"] == "writer-model"
    assert payload["temperature"] == pytest.approx(0.9)
    assert payload["stream"] is False
    assert "response_format" not in payload
    assert payload["messages"] == [
        {"role": "system", "content": "Ты помощник по теме знакомство."},
        {"role": "user", "content": "Привет, Иван!"},
    ]


def test_prompt_falls_back_to_item_input_and_config_overrides() -> None:
    transport = _FakeTransport(["ok"])
    cube = LlmCube(settings=_settings(), transport=transport)
    first = _outcome(
        cube.run(
            [CubeItem(key="a", inputs={"prompt": "Текст из входа", "name": "x"})],
            {"system": "sys"},
            context=_CONTEXT,
        )
    )
    assert first.status is CubeOutcomeStatus.OK
    assert transport.payloads[-1]["messages"][1]["content"] == "Текст из входа"
    assert transport.payloads[-1]["messages"][0] == {"role": "system", "content": "sys"}
    second = _outcome(
        cube.run(
            [CubeItem(key="b", inputs={"prompt": "Из входа", "name": "x"})],
            {"prompt": "Из конфига {name}"},
            context=_CONTEXT,
        )
    )
    assert second.status is CubeOutcomeStatus.OK
    assert transport.payloads[-1]["messages"] == [{"role": "user", "content": "Из конфига x"}]


def test_json_answer_is_parsed_into_data_without_schema() -> None:
    transport = _FakeTransport(['{"title": "Привет"}'])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "ответь json"})],
            {},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["data"] == {"title": "Привет"}
    assert "verdict" not in outcome.outputs


def test_role_judge_uses_judge_model_and_zero_temperature() -> None:
    transport = _FakeTransport(["answer"])
    cube = LlmCube(settings=_settings(), transport=transport)
    outcome = _outcome(
        cube.run(
            [CubeItem(key="k", inputs={"prompt": "оцени"})],
            {"role": "judge"},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["model"] == "judge-model"
    assert transport.payloads[0]["model"] == "judge-model"
    assert transport.payloads[0]["temperature"] == pytest.approx(0.0)
    custom = _outcome(
        cube.run(
            [CubeItem(key="k", inputs={"prompt": "оцени"})],
            {"role": "judge", "model": "custom-judge", "temperature": 0.4},
            context=_CONTEXT,
        )
    )
    assert custom.outputs["model"] == "custom-judge"
    assert transport.payloads[1]["model"] == "custom-judge"
    assert transport.payloads[1]["temperature"] == pytest.approx(0.4)


@pytest.mark.parametrize(
    "item",
    [
        CubeItem(key="k", inputs={}),
        CubeItem(key="k", inputs={"prompt": ""}),
        CubeItem(key="k", inputs={"prompt": "   "}),
        CubeItem(key="k", inputs={"prompt": 5}),
    ],
)
def test_missing_or_bad_item_prompt_fails(item: CubeItem) -> None:
    transport = _FakeTransport(["ok"])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run([item], {}, context=_CONTEXT)
    )
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert transport.payloads == []


def test_missing_placeholder_fails_item() -> None:
    transport = _FakeTransport(["ok"])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"name": "x"})],
            {"prompt": "Привет, {name}! {missing}"},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "missing" in (outcome.reason or "")
    assert transport.payloads == []


def test_image_input_sends_image_url_with_data_url(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    jpeg = _image(tmp_path / "image.jpg", fmt="JPEG")
    transport = _FakeTransport(["ok"])
    cube = LlmCube(settings=_settings(), transport=transport)
    outcome = _outcome(
        cube.run(
            [CubeItem(key="a", inputs={"image": str(png), "prompt": "Опиши"})],
            {"image_input": "image"},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    content = transport.payloads[0]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Опиши"}
    image_part = content[1]
    assert image_part["type"] == "image_url"
    url = image_part["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == png.read_bytes()
    jpeg_outcome = _outcome(
        cube.run(
            [CubeItem(key="b", inputs={"image": str(jpeg), "prompt": "Опиши"})],
            {"image_input": "image"},
            context=_CONTEXT,
        )
    )
    assert jpeg_outcome.status is CubeOutcomeStatus.OK
    jpeg_url = transport.payloads[1]["messages"][0]["content"][1]["image_url"]["url"]
    assert jpeg_url.startswith("data:image/jpeg;base64,")
    mislabeled = _image(tmp_path / "actual_png.jpg", fmt="PNG")
    mislabeled_outcome = _outcome(
        cube.run(
            [CubeItem(key="c", inputs={"image": str(mislabeled), "prompt": "Опиши"})],
            {"image_input": "image"},
            context=_CONTEXT,
        )
    )
    assert mislabeled_outcome.status is CubeOutcomeStatus.OK
    mislabeled_url = transport.payloads[2]["messages"][0]["content"][1]["image_url"]["url"]
    assert mislabeled_url.startswith("data:image/png;base64,")


def test_without_image_input_no_image_is_sent(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    transport = _FakeTransport(["ok"])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"image": str(png), "prompt": "Опиши"})],
            {},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert transport.payloads[0]["messages"] == [{"role": "user", "content": "Опиши"}]


@pytest.mark.parametrize(
    "setup",
    [
        "missing",
        "unsupported",
        "empty",
        "directory",
        "broken_png",
        "broken_jpeg",
        "truncated_png",
    ],
)
def test_bad_image_input_fails_item(tmp_path: Path, setup: str) -> None:
    image_value = str(tmp_path / "missing.png")
    if setup == "unsupported":
        path = tmp_path / "image.gif"
        path.write_bytes(b"GIF89a-not-allowed")
        image_value = str(path)
    elif setup == "empty":
        path = tmp_path / "empty.png"
        path.write_bytes(b"")
        image_value = str(path)
    elif setup == "directory":
        image_value = str(tmp_path)
    elif setup == "broken_png":
        path = tmp_path / "bad.png"
        path.write_bytes(b"definitely-not-png")
        image_value = str(path)
    elif setup == "broken_jpeg":
        path = tmp_path / "bad.jpg"
        path.write_bytes(b"definitely-not-jpeg")
        image_value = str(path)
    elif setup == "truncated_png":
        full = _image(tmp_path / "full.png").read_bytes()
        path = tmp_path / "truncated.png"
        path.write_bytes(full[: len(full) // 2])
        image_value = str(path)
    transport = _FakeTransport(["ok"])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"image": image_value, "prompt": "Опиши"})],
            {"image_input": "image"},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert transport.payloads == []


def test_schema_sets_response_format_and_validates_object() -> None:
    schema = {
        "title": {"type": "string", "enum": ["Да", "Нет"]},
        "score": {"type": "number", "min": 0, "max": 10},
        "count": {"type": "integer", "required": False, "min": 1},
        "flag": {"type": "boolean"},
        "tags": {"type": "array"},
        "meta": {"type": "object"},
    }
    answer = {
        "title": "Да",
        "score": 7.5,
        "flag": True,
        "tags": ["a"],
        "meta": {"k": 1},
    }
    transport = _FakeTransport([json.dumps(answer, ensure_ascii=False)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Верни JSON"})],
            {"schema": schema},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert transport.payloads[0]["response_format"] == {"type": "json_object"}
    assert outcome.outputs["data"] == answer


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '[{"title": "Да"}]',
        '{"score": 7.5, "flag": true, "tags": [], "meta": {}}',
        '{"title": "Может", "score": 7.5, "flag": true, "tags": [], "meta": {}}',
        '{"title": "Да", "score": 11, "flag": true, "tags": [], "meta": {}}',
        '{"title": "Да", "score": "7", "flag": true, "tags": [], "meta": {}}',
        '{"title": "Да", "score": 7.5, "flag": 1, "tags": [], "meta": {}}',
        '{"title": "Да", "score": 7.5, "flag": true, "tags": "no", "meta": {}}',
        '{"title": "Да", "score": 7.5, "flag": true, "tags": [], "meta": []}',
        '{"title": "Да", "score": 7.5, "flag": true, "tags": [], "meta": {}, "count": 1.5}',
    ],
)
def test_schema_violation_and_bad_json_are_retry(raw: str) -> None:
    schema = {
        "title": {"type": "string", "enum": ["Да", "Нет"]},
        "score": {"type": "number", "min": 0, "max": 10},
        "count": {"type": "integer", "required": False, "min": 1},
        "flag": {"type": "boolean"},
        "tags": {"type": "array"},
        "meta": {"type": "object"},
    }
    transport = _FakeTransport([raw])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Верни JSON"})],
            {"schema": schema},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason


def test_verdict_pass_computes_total_and_output() -> None:
    answer = {"scores": {"quality": 9, "safety": 10, "style": 8}}
    transport = _FakeTransport([json.dumps(answer)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {
                "role": "judge",
                "verdict": {
                    "scores": {
                        "quality": {"max": 10, "floor": 6},
                        "safety": {"max": 10, "floor": 9},
                        "style": {"max": 10, "floor": 5},
                    },
                    "pass_score": 85,
                },
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert transport.payloads[0]["response_format"] == {"type": "json_object"}
    verdict = outcome.outputs["verdict"]
    assert verdict == {
        "passed": True,
        "total": 90.0,
        "scores": {"quality": 9.0, "safety": 10.0, "style": 8.0},
        "failed": [],
    }
    assert outcome.outputs["text"] == json.dumps(answer)
    assert outcome.outputs["data"] == answer
    assert outcome.outputs["model"] == "judge-model"


def test_verdict_floor_failure_rejects_with_reason_and_outputs() -> None:
    answer = {"scores": {"quality": 5, "safety": 10, "style": 10}}
    transport = _FakeTransport([json.dumps(answer)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {
                "role": "judge",
                "verdict": {
                    "scores": {
                        "quality": {"max": 10, "floor": 6},
                        "safety": {"max": 10, "floor": 5},
                        "style": {"max": 10, "floor": 5},
                    },
                    "pass_score": 80,
                },
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason is not None
    assert "quality" in outcome.reason
    assert "floor" in outcome.reason
    verdict = outcome.outputs["verdict"]
    assert verdict["passed"] is False
    assert verdict["failed"] == ["quality"]
    assert outcome.outputs["text"] == json.dumps(answer)
    assert outcome.outputs["data"] == answer
    assert outcome.outputs["model"] == "judge-model"


def test_verdict_total_failure_rejects_with_total_reason() -> None:
    answer = {"scores": {"quality": 7, "safety": 7, "style": 7}}
    transport = _FakeTransport([json.dumps(answer)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {
                "role": "judge",
                "verdict": {
                    "scores": {
                        "quality": {"max": 10, "floor": 6},
                        "safety": {"max": 10, "floor": 6},
                        "style": {"max": 10, "floor": 6},
                    },
                    "pass_score": 80,
                },
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "total" in (outcome.reason or "")
    assert outcome.outputs["verdict"]["failed"] == ["total"]
    assert outcome.outputs["verdict"]["total"] == pytest.approx(70.0)


def test_verdict_equal_weights_match_seven_field_formula() -> None:
    fields = {f"c{index}": {"max": 10} for index in range(7)}
    answer = {"scores": {f"c{index}": 8 for index in range(7)}}
    transport = _FakeTransport([json.dumps(answer)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {
                "role": "judge",
                "verdict": {"scores": fields, "pass_score": 80},
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["verdict"]["total"] == pytest.approx(80.0)


@pytest.mark.parametrize(
    "answer",
    [
        {"scores": {"quality": 9}},
        {"scores": {"quality": True, "safety": 10}},
        {"scores": {"quality": "9", "safety": 10}},
        {"scores": {"quality": 11, "safety": 10}},
        {"scores": {"quality": -1, "safety": 10}},
        {"scores": []},
        {},
    ],
)
def test_invalid_verdict_answer_is_retry(answer: Any) -> None:
    transport = _FakeTransport([json.dumps(answer)])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {
                "role": "judge",
                "verdict": {
                    "scores": {
                        "quality": {"max": 10},
                        "safety": {"max": 10},
                    },
                    "pass_score": 80,
                },
            },
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason


def test_verdict_rejects_nan_from_json() -> None:
    transport = _FakeTransport(['{"scores": {"quality": NaN}}'])
    outcome = _outcome(
        LlmCube(settings=_settings(), transport=transport).run(
            [CubeItem(key="k", inputs={"prompt": "Оцени"})],
            {"role": "judge", "verdict": {"scores": {"quality": {"max": 10}}, "pass_score": 80}},
            context=_CONTEXT,
        )
    )
    assert outcome.status is CubeOutcomeStatus.RETRY


def test_http_adapter_request_and_status_mapping() -> None:
    seen: dict[str, Any] = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ответ"}}]},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(ok)) as http:
        outcome = _outcome(
            LlmCube(settings=_settings(), client=http).run(
                [CubeItem(key="k", inputs={"prompt": "Привет"})],
                {},
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["text"] == "ответ"
    assert seen["url"] == "http://llm.test/v1/chat/completions"
    assert seen["auth"] == "Bearer super-secret-key"
    body = seen["body"]
    assert body["model"] == "writer-model"
    assert body["stream"] is False
    assert body["messages"] == [{"role": "user", "content": "Привет"}]

    def status_handler(status: int) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text="secret-body", request=request)

        return handler

    for status in (401, 403, 400, 404):
        with httpx.Client(transport=httpx.MockTransport(status_handler(status))) as http:
            outcome = _outcome(
                LlmCube(settings=_settings(), client=http).run(
                    [CubeItem(key="k", inputs={"prompt": "Привет"})],
                    {},
                    context=_CONTEXT,
                )
            )
        assert outcome.status is CubeOutcomeStatus.FAILED
        assert str(status) in (outcome.reason or "")
    for status in (408, 425, 429, 500, 503):
        calls: list[int] = []

        def retry_handler(
            request: httpx.Request,
            status: int = status,
            calls: list[int] = calls,
        ) -> httpx.Response:
            calls.append(1)
            return httpx.Response(status, text="busy", request=request)

        with httpx.Client(transport=httpx.MockTransport(retry_handler)) as http:
            outcome = _outcome(
                LlmCube(settings=_settings(), client=http).run(
                    [CubeItem(key="k", inputs={"prompt": "Привет"})],
                    {},
                    context=_CONTEXT,
                )
            )
        assert outcome.status is CubeOutcomeStatus.RETRY
        assert len(calls) == 1

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with httpx.Client(transport=httpx.MockTransport(down)) as http:
        outcome = _outcome(
            LlmCube(settings=_settings(), client=http).run(
                [CubeItem(key="k", inputs={"prompt": "Привет"})],
                {},
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.RETRY


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
        httpx.Response(200, json=[]),
    ],
)
def test_bad_model_body_is_retry(response: httpx.Response) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            response.status_code,
            content=response.content,
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        outcome = _outcome(
            LlmCube(settings=_settings(), client=http).run(
                [CubeItem(key="k", inputs={"prompt": "Привет"})],
                {},
                context=_CONTEXT,
            )
        )
    assert outcome.status is CubeOutcomeStatus.RETRY


def test_fake_transport_http_errors_map_to_outcomes() -> None:
    retry = _FakeTransport([httpx.ConnectError("down")])
    failed = _outcome(
        LlmCube(settings=_settings(), transport=retry).run(
            [CubeItem(key="k", inputs={"prompt": "x"})],
            {},
            context=_CONTEXT,
        )
    )
    assert failed.status is CubeOutcomeStatus.RETRY
    permanent = _outcome(
        LlmCube(settings=_settings(), transport=_FakeTransport([""])).run(
            [CubeItem(key="k", inputs={"prompt": "x"})],
            {},
            context=_CONTEXT,
        )
    )
    assert permanent.status is CubeOutcomeStatus.RETRY


def test_missing_env_key_and_invalid_env_are_permanent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = CubeItem(key="k", inputs={"prompt": "Привет"})
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(CubePermanentError):
        resolve("llm").run([item], {}, context=_CONTEXT)
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "not-a-url")
    with pytest.raises(CubePermanentError):
        resolve("llm").run([item], {}, context=_CONTEXT)


def test_generator_model_env_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GENERATOR_MODEL", "env-writer")
    monkeypatch.setenv("GENERATOR_JUDGE_MODEL", "env-judge")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    transport = _FakeTransport(["ok", "ok"])
    env_cube = LlmCube(transport=transport)
    _outcome(
        env_cube.run(
            [CubeItem(key="a", inputs={"prompt": "x"})],
            {"role": "generate"},
            context=_CONTEXT,
        )
    )
    _outcome(
        env_cube.run(
            [CubeItem(key="b", inputs={"prompt": "x"})],
            {"role": "judge"},
            context=_CONTEXT,
        )
    )
    assert transport.payloads[0]["model"] == "env-writer"
    assert transport.payloads[1]["model"] == "env-judge"


def test_secrets_prompts_images_and_bodies_are_not_logged(tmp_path: Path) -> None:
    png = _image(tmp_path / "image.png")
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                text="body-with-super-secret-key-and-prompt",
                request=request,
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            outcome = _outcome(
                LlmCube(settings=_settings(), client=http).run(
                    [
                        CubeItem(
                            key="k",
                            inputs={
                                "image": str(png),
                                "prompt": "Секретный промпт пользователя",
                            },
                        )
                    ],
                    {"image_input": "image"},
                    context=_CONTEXT,
                )
            )
    finally:
        logger.remove(sink_id)
    assert outcome.status is CubeOutcomeStatus.RETRY
    joined = "\n".join(messages)
    assert "super-secret-key" not in joined
    assert "Секретный промпт пользователя" not in joined
    assert base64.b64encode(png.read_bytes()).decode("ascii") not in joined


def _batch_items(count: int, *, prefix: str = "источник") -> list[CubeItem]:
    return [
        CubeItem(key=f"k{index}", inputs={"source": f"{prefix} {index}"}) for index in range(count)
    ]


def _elements(payload: dict[str, Any]) -> list[dict[str, Any]]:
    content = payload["messages"][-1]["content"]
    assert isinstance(content, str)
    return json.loads(content)


def test_batch_sends_one_request_for_whole_chunk() -> None:
    transport = _FakeTransport([json.dumps([{"text": f"текст {i}"} for i in range(10)])])
    cube = LlmCube(settings=_settings(), transport=transport)
    outcome = cube.run(
        _batch_items(10),
        {
            "prompt": "{items}",
            "batch": {"size": 10},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert len(transport.payloads) == 1
    assert len(outcome.outcomes) == 10
    assert all(item.status is CubeOutcomeStatus.OK for item in outcome.outcomes)
    assert outcome.outcomes[3].outputs == {
        "text": '{"text": "текст 3"}',
        "data": {"text": "текст 3"},
        "model": "writer-model",
    }
    payload = transport.payloads[0]
    assert payload["model"] == "writer-model"
    assert payload["temperature"] == pytest.approx(0.9)
    assert payload["stream"] is False
    assert "response_format" not in payload
    assert _elements(payload) == [
        {"id": f"k{index}", "source": f"источник {index}"} for index in range(10)
    ]


def test_batch_chunks_items_and_uses_default_size() -> None:
    answers = [
        json.dumps([{"text": f"a{i}"} for i in range(10)]),
        json.dumps([{"text": f"b{i}"} for i in range(10)]),
        json.dumps([{"text": f"c{i}"} for i in range(5)]),
    ]
    transport = _FakeTransport(answers)
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(25),
        {"prompt": "{items}", "batch": {}, "schema": {"text": {"type": "string"}}},
        context=_CONTEXT,
    )
    assert len(transport.payloads) == 3
    assert [len(_elements(payload)) for payload in transport.payloads] == [10, 10, 5]
    assert all(item.status is CubeOutcomeStatus.OK for item in outcome.outcomes)
    assert outcome.outcomes[0].outputs["data"] == {"text": "a0"}
    assert outcome.outcomes[10].outputs["data"] == {"text": "b0"}
    assert outcome.outcomes[24].outputs["data"] == {"text": "c4"}


def test_batch_shared_placeholders_render_from_inputs() -> None:
    transport = _FakeTransport([json.dumps([{"text": "a"}, {"text": "b"}])])
    items = [
        CubeItem(key="a", inputs={"rules": "без фраз", "source": "s1"}),
        CubeItem(key="b", inputs={"rules": "без фраз", "source": "s2"}),
    ]
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        items,
        {
            "prompt": "Правила: {rules}. Элементы: {items}",
            "batch": {},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert all(item.status is CubeOutcomeStatus.OK for item in outcome.outcomes)
    content = transport.payloads[0]["messages"][-1]["content"]
    assert content.startswith("Правила: без фраз. Элементы: [")
    assert '"source": "s1"' in content


def test_batch_differing_placeholder_fails_without_request() -> None:
    transport = _FakeTransport(["ok"])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(2),
        {"prompt": "Источник: {source}. {items}", "batch": {}},
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.FAILED,
        CubeOutcomeStatus.FAILED,
    ]
    assert all("source" in (item.reason or "") for item in outcome.outcomes)
    assert transport.payloads == []


def test_batch_targeted_retry_sends_only_failed_elements() -> None:
    first = json.dumps([{"text": "a"}, {"text": 5}, {"text": "c"}])
    second = json.dumps([{"text": "b"}])
    transport = _FakeTransport([first, second])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {
            "prompt": "{items}",
            "batch": {"size": 10},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert [item.outputs["data"] for item in outcome.outcomes] == [
        {"text": "a"},
        {"text": "b"},
        {"text": "c"},
    ]
    assert len(transport.payloads) == 2
    retry = _elements(transport.payloads[1])
    assert retry == [{"id": "k1", "source": "источник 1"}]


def test_batch_retry_exhaustion_keeps_successes_and_returns_retry() -> None:
    first = json.dumps([{"text": "a"}, {"text": 5}, {"text": "c"}])
    second = json.dumps([{"text": 7}])
    transport = _FakeTransport([first, second])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {
            "prompt": "{items}",
            "batch": {},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.RETRY,
        CubeOutcomeStatus.OK,
    ]
    assert outcome.outcomes[0].outputs["data"] == {"text": "a"}
    assert outcome.outcomes[2].outputs["data"] == {"text": "c"}
    assert "схеме" in (outcome.outcomes[1].reason or "")
    assert len(transport.payloads) == 2


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("not json", [CubeOutcomeStatus.RETRY] * 3),
        ('{"text": "a"}', [CubeOutcomeStatus.RETRY] * 3),
        ('["a", "b", "c"]', [CubeOutcomeStatus.RETRY] * 3),
        (
            '[{"text": "a"}, 5]',
            [CubeOutcomeStatus.OK, CubeOutcomeStatus.OK, CubeOutcomeStatus.RETRY],
        ),
        (
            '[{"text": "a"}]',
            [CubeOutcomeStatus.OK, CubeOutcomeStatus.OK, CubeOutcomeStatus.RETRY],
        ),
    ],
)
def test_batch_bad_answer_is_retry_after_targeted_round(
    answer: str,
    expected: list[CubeOutcomeStatus],
) -> None:
    transport = _FakeTransport([answer])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {
            "prompt": "{items}",
            "batch": {},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == expected
    for item in outcome.outcomes:
        if item.status is not CubeOutcomeStatus.OK:
            assert item.reason
    assert len(transport.payloads) == 2


def test_batch_partial_answer_retries_missing_elements() -> None:
    transport = _FakeTransport(
        [
            json.dumps([{"text": "a"}, {"text": "b"}]),
            json.dumps([{"text": "c"}]),
        ]
    )
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {
            "prompt": "{items}",
            "batch": {},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert outcome.outcomes[2].outputs["data"] == {"text": "c"}
    assert _elements(transport.payloads[1]) == [{"id": "k2", "source": "источник 2"}]


def test_batch_extra_answer_elements_are_ignored() -> None:
    transport = _FakeTransport(
        [json.dumps([{"text": "a"}, {"text": "b"}, {"text": "c"}, {"text": "d"}])]
    )
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {
            "prompt": "{items}",
            "batch": {},
            "schema": {"text": {"type": "string"}},
        },
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert len(transport.payloads) == 1


def test_batch_missing_schema_still_requires_objects() -> None:
    transport = _FakeTransport(
        [
            json.dumps([{"title": "a"}, "b"]),
            json.dumps([{"title": "b"}]),
        ]
    )
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(2),
        {"prompt": "{items}", "batch": {}},
        context=_CONTEXT,
    )
    assert [item.status for item in outcome.outcomes] == [
        CubeOutcomeStatus.OK,
        CubeOutcomeStatus.OK,
    ]
    assert outcome.outcomes[1].outputs["data"] == {"title": "b"}


@pytest.mark.parametrize("answer", ["", "   "])
def test_batch_empty_answer_is_retry(answer: str) -> None:
    transport = _FakeTransport([answer])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(2),
        {"prompt": "{items}", "batch": {}},
        context=_CONTEXT,
    )
    assert all(item.status is CubeOutcomeStatus.RETRY for item in outcome.outcomes)
    assert len(transport.payloads) == 1


def test_batch_network_error_is_retry() -> None:
    transport = _FakeTransport([httpx.ConnectError("down")])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(2),
        {"prompt": "{items}", "batch": {}},
        context=_CONTEXT,
    )
    assert all(item.status is CubeOutcomeStatus.RETRY for item in outcome.outcomes)
    assert len(transport.payloads) == 1


def test_batch_http_4xx_is_failed_and_5xx_is_retry() -> None:
    def handler(status: int) -> Any:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text="body", request=request)

        return respond

    for status in (401, 403, 400, 404):
        with httpx.Client(transport=httpx.MockTransport(handler(status))) as http:
            outcome = LlmCube(settings=_settings(), client=http).run(
                _batch_items(2),
                {"prompt": "{items}", "batch": {}},
                context=_CONTEXT,
            )
        assert all(item.status is CubeOutcomeStatus.FAILED for item in outcome.outcomes)
        assert all(str(status) in (item.reason or "") for item in outcome.outcomes)
    for status in (408, 425, 429, 500, 503):
        with httpx.Client(transport=httpx.MockTransport(handler(status))) as http:
            outcome = LlmCube(settings=_settings(), client=http).run(
                _batch_items(2),
                {"prompt": "{items}", "batch": {}},
                context=_CONTEXT,
            )
        assert all(item.status is CubeOutcomeStatus.RETRY for item in outcome.outcomes)


def test_single_mode_still_sends_one_request_per_item() -> None:
    transport = _FakeTransport(["a", "b", "c"])
    outcome = LlmCube(settings=_settings(), transport=transport).run(
        _batch_items(3),
        {"prompt": "Привет, {source}!"},
        context=_CONTEXT,
    )
    assert all(item.status is CubeOutcomeStatus.OK for item in outcome.outcomes)
    assert len(transport.payloads) == 3
    assert transport.payloads[0]["messages"] == [{"role": "user", "content": "Привет, источник 0!"}]
