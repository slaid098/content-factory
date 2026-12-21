"""Role data and LTX silent/voice workflow template resources."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.exceptions.generator import ProfileError
from content_factory.services.generator.workflow import build_workflow
from content_factory.services.generator.workflow_roles import (
    ROLES_PATH,
    load_roles,
    validate_roles,
)

DATA_DIR = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "content_factory"
    / "services"
    / "generator"
    / "data"
)
SECRET_RE = re.compile(r"(token|secret|api[_-]?key|password|bearer)", re.IGNORECASE)


def _load_template(name: str) -> dict[str, Any]:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


def test_shared_roles_resource_has_video_and_overlay() -> None:
    data = json.loads(ROLES_PATH.read_text(encoding="utf-8"))
    video = validate_roles(data["video"])
    overlay = validate_roles(data["overlay"])
    assert video["video_latent"] and video["sampler"] and video["output"]
    assert "audio_latent" not in overlay
    assert load_roles("video") == video


def test_roles_require_mandatory_entries() -> None:
    with pytest.raises(ProfileError):
        validate_roles({"video_latent": "1"})
    with pytest.raises(ProfileError):
        validate_roles({"video_latent": 5})
    with pytest.raises(ProfileError):
        validate_roles("nope")


@pytest.mark.parametrize("name", ["ltx_silent.json", "ltx_voice.json"])
def test_ltx_template_resources_are_secret_free_and_patchable(name: str) -> None:
    template = _load_template(name)
    raw = json.dumps(template, ensure_ascii=False)
    assert SECRET_RE.search(raw) is None
    roles = validate_roles(template["roles"])
    graph = template["graph"]
    assert roles["audio_latent"] in graph
    item = SimpleNamespace(seed=42, filename="clip.mp4", frames=97, look=None)
    profile = SimpleNamespace(
        workflow=graph,
        workflow_roles=roles,
        width=704,
        height=1280,
        fps=25,
        negative_prompt="негатив",
        cfg=3.0,
    )
    built = build_workflow(profile, item, "сцена")
    video = built[roles["video_latent"]]["inputs"]
    audio = built[roles["audio_latent"]]["inputs"]
    assert video["width"] == 704 and video["height"] == 1280
    assert video["length"] == audio["frames_number"] == item.frames
    assert built[roles["prompt"]]["inputs"]["text"] == "сцена"
    assert built[roles["negative"]]["inputs"]["text"] == "негатив"
    assert built[roles["sampler"]]["inputs"]["seed"] == 42
    assert built[roles["sampler"]]["inputs"]["cfg"] == 3.0
    assert built[roles["conditioning"]]["inputs"]["frame_rate"] == 25
    assert built[roles["output"]]["inputs"]["filename_prefix"] == "clip"
    assert built[roles["output"]]["inputs"]["save_metadata"] is False


def test_renumbered_graph_uses_role_map() -> None:
    template = _load_template("ltx_silent.json")
    mapping = {
        "1": "21",
        "2": "22",
        "5": "51",
        "6": "61",
        "8": "81",
        "9": "91",
        "10": "101",
        "11": "111",
        "12": "121",
        "15": "151",
    }
    renumbered = {mapping[k]: v for k, v in template["graph"].items()}
    roles = {role: mapping[node] for role, node in template["roles"].items()}
    item = SimpleNamespace(seed=7, filename="x.mp4", frames=50, look=None)
    profile = SimpleNamespace(
        workflow=renumbered,
        workflow_roles=roles,
        width=10,
        height=20,
        fps=24,
        negative_prompt="",
        cfg=None,
    )
    built = build_workflow(profile, item, "текст")
    assert set(built) == set(renumbered)
    assert built[roles["video_latent"]]["inputs"]["length"] == 50
    assert built[roles["audio_latent"]]["inputs"]["frames_number"] == 50
    assert built[roles["prompt"]]["inputs"]["text"] == "текст"
    assert built[roles["sampler"]]["inputs"]["cfg"] == 3.0
    assert built[roles["output"]]["inputs"]["save_metadata"] is False


def test_optional_roles_are_skipped_when_absent() -> None:
    template = _load_template("ltx_silent.json")
    graph = {k: v for k, v in template["graph"].items() if k not in {"6", "9"}}
    roles = {
        role: node
        for role, node in template["roles"].items()
        if role not in {"audio_latent", "negative"}
    }
    item = SimpleNamespace(seed=1, filename="x.mp4", frames=10, look=None)
    profile = SimpleNamespace(
        workflow=graph,
        workflow_roles=roles,
        width=10,
        height=20,
        fps=24,
        negative_prompt="neg",
        cfg=1.0,
    )
    built = build_workflow(profile, item, "text")
    assert "6" not in built and "9" not in built


def test_missing_required_role_or_node_raises() -> None:
    template = _load_template("ltx_silent.json")
    roles = {role: node for role, node in template["roles"].items() if role != "sampler"}
    item = SimpleNamespace(seed=1, filename="x.mp4", frames=10, look=None)
    profile = SimpleNamespace(
        workflow=template["graph"],
        workflow_roles=roles,
        width=10,
        height=20,
        fps=24,
        negative_prompt="",
        cfg=1.0,
    )
    with pytest.raises(ProfileError):
        build_workflow(profile, item, "text")
    profile.workflow_roles = template["roles"]
    profile.workflow = {k: v for k, v in template["graph"].items() if k != "11"}
    with pytest.raises(ProfileError):
        build_workflow(profile, item, "text")


def test_renumbered_overlay_graph_uses_role_map() -> None:
    from types import SimpleNamespace

    from content_factory.services.generator.overlay_plan import build_overlay_workflow

    template = _load_template("ltx_silent.json")
    roles = {
        "video_latent": "95",
        "prompt": "98",
        "negative": "99",
        "conditioning": "90",
        "sampler": "91",
        "output": "97",
    }
    graph = {
        "95": {"inputs": {"width": 1, "height": 1, "length": 1}},
        "98": {"inputs": {"text": ""}},
        "99": {"inputs": {"text": ""}},
        "90": {"inputs": {"frame_rate": 1}},
        "91": {"inputs": {"seed": 0}},
        "97": {"inputs": {"frame_rate": 1}},
    }
    profile = SimpleNamespace(
        workflow=graph,
        workflow_roles=roles,
        width=704,
        height=1280,
        fps=25,
        negative_prompt="",
        cfg=None,
    )
    item = SimpleNamespace(frames=97, prompt="сцена", filename="clip.mp4")
    built = build_overlay_workflow(profile, item, 123)
    assert built["95"]["inputs"]["length"] == 97
    assert built["98"]["inputs"]["text"] == "сцена"
    assert built["99"]["inputs"]["text"] == ""
    assert built["91"]["inputs"] == {"seed": 123}
    assert built["90"]["inputs"]["frame_rate"] == 25
    assert built["97"]["inputs"]["save_metadata"] is False
    assert "audio_latent" in template["roles"] and template["roles"] != roles
