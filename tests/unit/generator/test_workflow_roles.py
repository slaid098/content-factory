"""Role data and LTX silent/voice workflow template resources."""

from __future__ import annotations

import json
import random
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

    profile.workflow_roles = template["roles"]
    broken = {k: v for k, v in template["graph"].items() if k not in {"6", "9"}}
    profile.workflow = broken
    built_again = build_workflow(profile, item, "text")
    assert "6" not in built_again and "9" not in built_again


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


@pytest.mark.parametrize(
    ("broken", "expected"),
    [
        ({}, None),
        ({"class_type": "KSampler"}, None),
        ({"class_type": "KSampler", "inputs": ["bad"]}, None),
        ("not-a-node", None),
    ],
)
def test_broken_node_shapes_raise_profile_error(broken: object, expected: object) -> None:
    roles = {
        "video_latent": "5",
        "prompt": "8",
        "conditioning": "10",
        "sampler": "11",
        "output": "15",
    }
    graph: dict[str, Any] = {
        "5": {"inputs": {"width": 1}},
        "8": {"inputs": {"text": ""}},
        "10": {"inputs": {"frame_rate": 25}},
        "11": broken,
        "15": {"inputs": {"save_metadata": False}},
    }
    profile = SimpleNamespace(
        workflow=graph,
        workflow_roles=roles,
        width=10,
        height=20,
        fps=24,
        negative_prompt="",
        cfg=None,
    )
    item = SimpleNamespace(seed=1, filename="x.mp4", frames=10, look=None)
    with pytest.raises(ProfileError):
        build_workflow(profile, item, "text")
    assert expected is None


def test_broken_overlay_node_shapes_raise_profile_error() -> None:
    from content_factory.services.generator.overlay_plan import build_overlay_workflow

    roles = {
        "video_latent": "5",
        "prompt": "8",
        "conditioning": "10",
        "sampler": "11",
        "output": "15",
    }
    for broken in ({}, "not-a-node", {"inputs": ["bad"]}):
        graph = {
            "5": {"inputs": {"width": 1}},
            "8": {"inputs": {"text": ""}},
            "10": {"inputs": {"frame_rate": 25}},
            "11": broken,
            "15": {"inputs": {"save_metadata": False}},
        }
        profile = SimpleNamespace(
            workflow=graph,
            workflow_roles=roles,
            width=10,
            height=20,
            fps=24,
            negative_prompt="",
            cfg=None,
        )
        item = SimpleNamespace(frames=10, prompt="text", filename="x.mp4")
        with pytest.raises(ProfileError):
            build_overlay_workflow(profile, item, 1)


def _renumber_roles() -> tuple[dict[str, str], dict[str, str]]:
    mapping = {
        "5": "50",
        "6": "60",
        "8": "80",
        "9": "90",
        "10": "100",
        "11": "110",
        "15": "150",
    }
    roles = {
        "video_latent": "50",
        "audio_latent": "60",
        "prompt": "80",
        "negative": "90",
        "conditioning": "100",
        "sampler": "110",
        "output": "150",
    }
    return mapping, roles


def _renumber_graph(graph: dict[str, Any]) -> dict[str, Any]:
    mapping, _ = _renumber_roles()
    return {mapping.get(key, key): value for key, value in graph.items()}


def test_load_profile_reads_embedded_roles_and_unpacks_graph(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import SHARED_WORKFLOW, make_profile

    from content_factory.services.generator.plan import plan_batch
    from content_factory.services.generator.profiles import load_profile

    root = tmp_path / "profiles"
    directory = make_profile(root, workflow=True)
    _, roles = _renumber_roles()
    graph = _renumber_graph(SHARED_WORKFLOW)
    (directory / "workflow.json").write_text(
        json.dumps({"roles": roles, "graph": graph}), encoding="utf-8"
    )
    profile = load_profile("dating/profile_2", root)
    assert profile.workflow == graph
    assert dict(profile.workflow_roles or {}) == roles
    item = plan_batch(profile, 1, "run", rng=random.Random(1))[0]
    built = build_workflow(profile, item, "промпт")
    assert built["50"]["inputs"]["length"] == item.frames
    assert built["110"]["inputs"]["seed"] == item.seed


def test_load_profile_reads_companion_roles_and_rejects_broken(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import SHARED_WORKFLOW, make_profile

    from content_factory.services.generator.plan import plan_batch
    from content_factory.services.generator.profiles import load_profile

    root = tmp_path / "profiles"
    directory = make_profile(root, workflow=True)
    _, roles = _renumber_roles()
    graph = _renumber_graph(SHARED_WORKFLOW)
    (directory / "workflow.json").write_text(json.dumps(graph), encoding="utf-8")
    companion = directory / "workflow_roles.json"
    companion.write_text(json.dumps(roles), encoding="utf-8")
    profile = load_profile("dating/profile_2", root)
    assert dict(profile.workflow_roles or {}) == roles
    item = plan_batch(profile, 1, "run", rng=random.Random(1))[0]
    assert build_workflow(profile, item, "промпт")["80"]["inputs"]["text"] == "промпт"

    companion.write_text("{broken", encoding="utf-8")
    with pytest.raises(ProfileError, match="ролей workflow"):
        load_profile("dating/profile_2", root)
    companion.write_text("[1]", encoding="utf-8")
    with pytest.raises(ProfileError, match="должен быть объектом"):
        load_profile("dating/profile_2", root)


def test_load_profile_falls_back_to_shared_roles(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import make_profile

    from content_factory.services.generator.profiles import load_profile

    root = tmp_path / "profiles"
    make_profile(root, workflow=False)
    profile = load_profile("dating/profile_2", root)
    assert profile.workflow_roles is None


def test_overlay_real_profile_reads_roles_and_allows_missing_negative(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import OVERLAY_GRAPH, make_overlay_profile

    from content_factory.services.generator.overlay_plan import (
        build_overlay_workflow,
        overlay_builder,
        plan_overlay,
    )
    from content_factory.services.generator.overlay_profiles import load_overlay_profile

    root = tmp_path / "profiles"
    directory = make_overlay_profile(root)
    graph = {key: value for key, value in OVERLAY_GRAPH.items() if key != "9"}
    roles = {
        "video_latent": "5",
        "prompt": "8",
        "conditioning": "10",
        "sampler": "11",
        "output": "15",
    }
    shared = root / "_shared" / "workflows" / "workflow-overlay.json"
    shared.write_text(json.dumps({"roles": roles, "graph": graph}), encoding="utf-8")
    (directory / "negative_prompt.txt").write_text("негатив", encoding="utf-8")
    profile = load_overlay_profile("overlay/profile_1", root)
    assert dict(profile.workflow_roles or {}) == roles
    assert "9" not in profile.workflow
    item = plan_overlay(profile, "run").items[0]
    built = build_overlay_workflow(profile, item, seed=7)
    assert "9" not in built
    assert built["8"]["inputs"]["text"] == item.prompt
    assert overlay_builder(profile)(item, 2)["11"]["inputs"]["seed"] != item.seed


def test_overlay_profile_companion_roles_and_broken_roles(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import OVERLAY_GRAPH, make_overlay_profile

    from content_factory.services.generator.overlay_plan import build_overlay_workflow
    from content_factory.services.generator.overlay_profiles import load_overlay_profile

    root = tmp_path / "profiles"
    directory = make_overlay_profile(root)
    mapping = {
        "5": "51",
        "8": "81",
        "9": "91",
        "10": "101",
        "11": "111",
        "15": "151",
    }
    graph = {mapping[key]: value for key, value in OVERLAY_GRAPH.items()}
    roles = {
        "video_latent": "51",
        "prompt": "81",
        "conditioning": "101",
        "sampler": "111",
        "output": "151",
    }
    shared = root / "_shared" / "workflows" / "workflow-overlay.json"
    shared.write_text(json.dumps(graph), encoding="utf-8")
    companion = directory / "workflow_roles.json"
    companion.write_text(json.dumps(roles), encoding="utf-8")
    profile = load_overlay_profile("overlay/profile_1", root)
    assert dict(profile.workflow_roles or {}) == roles
    item = SimpleNamespace(frames=89, prompt="сцена", filename="x.mp4")
    built = build_overlay_workflow(profile, item, 5)
    assert built["51"]["inputs"]["length"] == 89
    assert built["111"]["inputs"]["seed"] == 5

    companion.write_text("{broken", encoding="utf-8")
    with pytest.raises(ProfileError, match="роли overlay"):
        load_overlay_profile("overlay/profile_1", root)


def test_overlay_profile_missing_required_role_node_raises(tmp_path: Any) -> None:
    from tests.unit.generator.helpers import OVERLAY_GRAPH, make_overlay_profile

    from content_factory.services.generator.overlay_profiles import load_overlay_profile

    root = tmp_path / "profiles"
    make_overlay_profile(root)
    graph = {key: value for key, value in OVERLAY_GRAPH.items() if key != "11"}
    shared = root / "_shared" / "workflows" / "workflow-overlay.json"
    shared.write_text(json.dumps(graph), encoding="utf-8")
    with pytest.raises(ProfileError, match="sampler"):
        load_overlay_profile("overlay/profile_1", root)


def test_renumbered_profile_submit_and_scene_extraction_use_profile_roles(
    tmp_path: Any,
) -> None:
    from tests.unit.generator.helpers import SHARED_WORKFLOW, make_profile

    from content_factory.services.generator.comfy import (
        find_prompt_scene,
        run_jobs,
    )
    from content_factory.services.generator.plan import plan_batch
    from content_factory.services.generator.profiles import load_profile

    root = tmp_path / "profiles"
    directory = make_profile(root, workflow=True)
    _, roles = _renumber_roles()
    graph_template = _renumber_graph(SHARED_WORKFLOW)
    (directory / "workflow.json").write_text(
        json.dumps({"roles": roles, "graph": graph_template}), encoding="utf-8"
    )
    profile = load_profile("dating/profile_2", root)
    item = plan_batch(profile, 1, "run", rng=random.Random(3))[0]

    def build(planned: Any, attempt: int) -> dict[str, Any]:
        return build_workflow(profile, planned, "сцена", seed=planned.seed + attempt)

    seen: list[tuple[int, str, Any]] = []

    class _Transport:
        def __init__(self) -> None:
            self.submitted: list[dict[str, Any]] = []

        def submit(self, graph: dict[str, Any]) -> str:
            self.submitted.append(graph)
            return "p1"

        def history(self, _prompt_id: str) -> Any:
            return {
                "status": {"completed": True},
                "outputs": {},
                "prompt": [1, "p1", self.submitted[0], {}, {}],
            }

        def queue(self) -> dict[str, Any]:
            return {}

        def history_all(self) -> dict[str, Any]:
            return {}

    transport = _Transport()

    def on_submit(
        planned: Any,
        attempt: int,
        prompt_id: str,
        scene: Any,
    ) -> None:
        del planned
        seen.append((attempt, prompt_id, scene))

    run_jobs(
        transport,
        (item,),
        build,
        tmp_path / "source",
        store=lambda path, content: path.write_bytes(content),
        on_submit=on_submit,
        roles=roles,
    )
    assert seen and seen[0][0] == 1
    scene = seen[0][2]
    assert scene is not None
    assert scene.prompt == "сцена"
    assert scene.seed == item.seed + 1

    found = find_prompt_scene(transport, item, "p1", roles=roles)
    assert found is not None
    assert found[1] is not None and found[1].prompt == "сцена"
