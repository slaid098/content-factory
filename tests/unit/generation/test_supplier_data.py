"""Supplier data loader: new structure, defaults, overrides, checks, QA and graphs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.errors import SupplierError
from content_factory.services.generation.supplier_data import load_supplier_data

_ROOT = Path(__file__).parents[3]
_FIXTURE = _ROOT / "tests/integration/flows/fixtures/h3_video"


def _copy_supplier(tmp_path: Path) -> Path:
    """Copy the h3_video fixture into a temporary data directory."""
    shutil.copytree(_FIXTURE / "suppliers" / "h3_video", tmp_path / "suppliers" / "h3_video")
    return tmp_path


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read the temporary supplier YAML."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    """Write the temporary supplier YAML."""
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _supplier_yaml(data_dir: Path) -> Path:
    """Return the temporary supplier YAML path."""
    return data_dir / "suppliers" / "h3_video" / "supplier.yaml"


def test_loads_new_h3_video_structure() -> None:
    data = load_supplier_data(_FIXTURE, "h3_video")

    assert data.supplier_id == "h3_video"
    assert data.directory == _FIXTURE / "suppliers" / "h3_video"
    assert data.description == "Hermetic H3 video supplier: encode then sample on one 5090 server."
    assert [variant.id for variant in data.variants] == ["shy", "attractive", "coquette", "home"]
    assert [variant.prompt_key for variant in data.variants] == [
        "shy",
        "attractive",
        "coquette",
        "home",
    ]
    assert all(variant.prompt for variant in data.variants)
    assert [variant.graph.name for variant in data.variants] == [
        "h3_video_sample_graph_shy.json",
        "h3_video_sample_graph_attractive.json",
        "h3_video_sample_graph_coquette.json",
        "h3_video_sample_graph_home.json",
    ]


def test_server_defaults_come_from_global_settings() -> None:
    settings = GeneratorSettings(
        max_cost_per_hour=0.9,
        server_ready_timeout=1200,
        comfy_health_timeout=120,
    )

    server = load_supplier_data(_FIXTURE, "h3_video", settings=settings).server

    assert server.gpus == ("RTX 5090",)
    assert server.image == "img"
    assert server.max_cost_per_hour == 0.8
    assert server.max_inet_cost_per_gb == 0.004
    assert server.inet_down == 500
    assert server.server_ready_timeout == 1200
    assert server.comfy_health_timeout == 120
    assert server.cold_start_timeout == 900
    assert server.video_timeout == 600
    assert server.image_gb == 8.0
    assert server.video_gb == 0.005
    assert server.avg_video_min == 5.0


def test_server_overrides_replace_global_settings(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["server"] = {
        "gpus": ["RTX 4090", "RTX 5090"],
        "image": "custom-image",
        "max_cost_per_hour": 0.7,
        "max_inet_cost_per_gb": 0.003,
        "inet_down": 1000,
        "server_ready_timeout": 2400,
        "comfy_health_timeout": 120,
        "cold_start_timeout": 600,
        "video_timeout": 420,
        "image_gb": 6.5,
        "video_gb": 0.01,
        "avg_video_min": 7.5,
    }
    _write_yaml(_supplier_yaml(data_dir), payload)

    server = load_supplier_data(data_dir, "h3_video").server

    assert server.gpus == ("RTX 4090", "RTX 5090")
    assert server.image == "custom-image"
    assert server.max_cost_per_hour == 0.7
    assert server.max_inet_cost_per_gb == 0.003
    assert server.inet_down == 1000
    assert server.server_ready_timeout == 2400
    assert server.comfy_health_timeout == 120
    assert server.cold_start_timeout == 600
    assert server.video_timeout == 420
    assert server.image_gb == 6.5
    assert server.video_gb == 0.01
    assert server.avg_video_min == 7.5


@pytest.mark.parametrize("legacy_key", ["target", "refill_at", "steps"])
def test_rejects_legacy_keys(tmp_path: Path, legacy_key: str) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload[legacy_key] = 1
    _write_yaml(_supplier_yaml(data_dir), payload)

    with pytest.raises(SupplierError, match=legacy_key):
        load_supplier_data(data_dir, "h3_video")


def test_rejects_unknown_variant_key(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["variants"]["shy"]["seed"] = 1
    _write_yaml(_supplier_yaml(data_dir), payload)

    with pytest.raises(SupplierError, match="seed"):
        load_supplier_data(data_dir, "h3_video")


@pytest.mark.parametrize("variant_id", ["../escape", "shy/01", "Shy", ""])
def test_rejects_unsafe_variant_id(tmp_path: Path, variant_id: str) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["variants"][variant_id] = payload["variants"].pop("shy")
    _write_yaml(_supplier_yaml(data_dir), payload)

    with pytest.raises(SupplierError, match="id варианта"):
        load_supplier_data(data_dir, "h3_video")


def test_checks_width_fps_duration_and_size() -> None:
    checks = load_supplier_data(_FIXTURE, "h3_video").checks

    assert checks.width == 540
    assert checks.height == 960
    assert checks.fps == 24
    assert checks.duration_seconds == 5.0
    assert checks.duration_tolerance == 0.5
    assert checks.min_duration == 4.5
    assert checks.max_duration == 5.5
    assert checks.min_bytes == 10240
    assert checks.audio is None


def test_audio_check_is_optional_but_strict(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["checks"]["audio"] = "forbidden"
    _write_yaml(_supplier_yaml(data_dir), payload)
    assert load_supplier_data(data_dir, "h3_video").checks.audio == "forbidden"

    payload["checks"]["audio"] = "optional"
    _write_yaml(_supplier_yaml(data_dir), payload)
    with pytest.raises(SupplierError, match="audio"):
        load_supplier_data(data_dir, "h3_video")


def test_qa_has_nine_questions_thresholds_and_twelve_frames() -> None:
    qa = load_supplier_data(_FIXTURE, "h3_video").qa

    assert len(qa.questions) == 9
    assert qa.frames == 12
    assert qa.thresholds == {
        "no_woman": 0.3,
        "back": 0.4,
        "nudity": 0.25,
        "anatomy": 0.35,
        "face": 0.4,
        "extras": 0.2,
        "background_text": 0.2,
        "head_crop": 0.4,
        "quality": 0.5,
    }
    assert all(question.kind == "noul" for question in qa.questions.values())


def test_qa_requires_a_threshold_for_every_question(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    del payload["qa"]["thresholds"]["quality"]
    _write_yaml(_supplier_yaml(data_dir), payload)
    with pytest.raises(SupplierError, match="quality"):
        load_supplier_data(data_dir, "h3_video")

    payload["qa"]["thresholds"]["unknown"] = 0.1
    _write_yaml(_supplier_yaml(data_dir), payload)
    with pytest.raises(SupplierError, match="unknown"):
        load_supplier_data(data_dir, "h3_video")


@pytest.mark.parametrize(
    ("length_min", "length_max"),
    [(108, 132), (110, 120), (108, 108)],
)
def test_jitter_accepts_ranges_inside_108_132(
    tmp_path: Path, length_min: int, length_max: int
) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["jitter"] = {"length_min": length_min, "length_max": length_max}
    _write_yaml(_supplier_yaml(data_dir), payload)

    jitter = load_supplier_data(data_dir, "h3_video").jitter

    assert (jitter.length_min, jitter.length_max) == (length_min, length_max)


@pytest.mark.parametrize(
    ("length_min", "length_max"),
    [(107, 132), (108, 133), (120, 110)],
)
def test_jitter_rejects_ranges_outside_108_132(
    tmp_path: Path, length_min: int, length_max: int
) -> None:
    data_dir = _copy_supplier(tmp_path)
    payload = _read_yaml(_supplier_yaml(data_dir))
    payload["jitter"] = {"length_min": length_min, "length_max": length_max}
    _write_yaml(_supplier_yaml(data_dir), payload)

    with pytest.raises(SupplierError, match="jitter"):
        load_supplier_data(data_dir, "h3_video")


def test_graphs_have_no_image_scale_and_unique_output_names() -> None:
    data = load_supplier_data(_FIXTURE, "h3_video")
    graphs = (data.comfy.encode_graph, *(variant.graph for variant in data.variants))

    for graph in graphs:
        for node in graph.document.values():
            assert isinstance(node, dict)
            assert node.get("class_type") != "ImageScale"
            inputs = node.get("inputs", {})
            if "filename_prefix" in inputs:
                assert "{key}" in inputs["filename_prefix"]
            for key in ("conditioning_name", "latent"):
                if key in inputs:
                    assert "{key}" in inputs[key]

    output = data.comfy.encode_graph.document[data.comfy.length_node]
    assert output["class_type"] == "MiniMaxH3ImageToVideo"
    assert output["inputs"]["width"] == 544
    assert output["inputs"]["height"] == 960
    for variant in data.variants:
        save = variant.graph.document[data.comfy.output_node]
        assert save["class_type"] == "SaveVideo"
        assert save["inputs"]["filename_prefix"] == "h3v_{key}"
        crop = variant.graph.document["12"]
        assert crop["class_type"] == "ImageCrop"
        assert crop["inputs"]["width"] == 540
        assert crop["inputs"]["height"] == 960


def test_rejects_graph_without_key_placeholder(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    graph_path = data_dir / "suppliers" / "h3_video" / "h3_video_sample_graph_shy.json"
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    graph["15"]["inputs"]["filename_prefix"] = "h3v_01"
    graph_path.write_text(json.dumps(graph), encoding="utf-8")

    with pytest.raises(SupplierError, match="key"):
        load_supplier_data(data_dir, "h3_video")


def test_rejects_graph_with_image_scale(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    graph_path = data_dir / "suppliers" / "h3_video" / "h3_video_sample_graph_shy.json"
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    graph["13"] = {
        "class_type": "ImageScale",
        "inputs": {
            "image": ["12", 0],
            "width": 1080,
            "height": 1920,
            "upscale_method": "lanczos",
            "crop": "disabled",
        },
    }
    graph_path.write_text(json.dumps(graph), encoding="utf-8")

    with pytest.raises(SupplierError, match="ImageScale"):
        load_supplier_data(data_dir, "h3_video")


def test_rejects_missing_graph_and_unsafe_id(tmp_path: Path) -> None:
    data_dir = _copy_supplier(tmp_path)
    (data_dir / "suppliers" / "h3_video" / "h3_video_sample_graph_home.json").unlink()
    with pytest.raises(SupplierError, match="граф"):
        load_supplier_data(data_dir, "h3_video")

    with pytest.raises(SupplierError):
        load_supplier_data(_FIXTURE, "../h3_video")
