"""ComfyUI graph assembly: dimensions, prompt, seed and output node."""

from __future__ import annotations

import copy
import random
import threading
from collections.abc import Callable, Mapping
from typing import Any

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.prompt import ScenePrompt
from content_factory.services.generator import profiles
from content_factory.services.generator.plan import _PlannedItem, attempt_seed
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.workflow_roles import resolve_roles


def _roles_from(profile: object, roles: Mapping[str, Any] | None) -> dict[str, str]:
    """Resolve explicit roles, roles stored on the profile, or shared data."""
    if roles is not None:
        return resolve_roles("video", roles)
    embedded = getattr(profile, "workflow_roles", None)
    if embedded is not None:
        return resolve_roles("video", embedded)
    embedded = getattr(profile, "roles", None)
    if embedded is not None:
        return resolve_roles("video", embedded)
    return resolve_roles("video")


def build_workflow(
    profile: _Profile,
    item: _PlannedItem,
    prompt: str,
    seed: int | None = None,
    roles: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the graph of one video from the profile template.

    Node IDs come from the role map (explicit, profile data or the packaged
    shared roles). Both latent nodes receive the same length: a
    desynchronized video and audio latent gives a broken file. The audio
    branch is optional: a template without the role is left untouched. The
    sampler receives *seed* or, when it is absent, the planned seed; the
    output node receives the file prefix and frame rate.

    Args:
        profile: Loaded profile with the graph template.
        item: Planned video with seed, length and file name.
        prompt: Final scene prompt.
        seed: Seed of this generation attempt; defaults to ``item.seed``.
        roles: Optional role map overriding the shared JSON roles.

    Returns:
        Fresh graph ready to be posted to ComfyUI.

    Raises:
        ProfileError: The template lacks one of the required nodes or roles.
    """
    role_map = _roles_from(profile, roles)
    graph: dict[str, Any] = copy.deepcopy(dict(profile.workflow))
    prefix = item.filename.removesuffix(".mp4")
    _update(
        graph,
        role_map["video_latent"],
        {"width": profile.width, "height": profile.height, "length": item.frames},
    )
    audio_node = role_map.get("audio_latent")
    if audio_node is not None and audio_node in graph:
        _update(
            graph,
            audio_node,
            {"frames_number": item.frames, "frame_rate": profile.fps},
        )
    _update(graph, role_map["prompt"], {"text": prompt})
    negative = profile.negative_prompt
    negative_node = role_map.get("negative")
    if negative and negative_node is not None and negative_node in graph:
        _update(graph, negative_node, {"text": negative})
    sampler: dict[str, Any] = {"seed": item.seed if seed is None else seed}
    if profile.cfg is not None:
        sampler["cfg"] = profile.cfg
    _update(graph, role_map["sampler"], sampler)
    _update(graph, role_map["conditioning"], {"frame_rate": profile.fps})
    _update(
        graph,
        role_map["output"],
        {"frame_rate": profile.fps, "filename_prefix": prefix, "save_metadata": False},
    )
    return graph


def workflow_builder(
    profile: _Profile,
    rng: random.Random,
    lock: threading.Lock | None = None,
) -> Callable[[_PlannedItem, int], dict[str, Any]]:
    """Return a thread-safe workflow builder for one profile.

    The shared random source is guarded while a scene prompt is generated:
    several ComfyUI jobs call the builder from different threads.
    """
    guard = lock or threading.Lock()

    def build(item: _PlannedItem, attempt: int) -> dict[str, Any]:
        with guard:
            prompt = profiles.build_prompt(profile, item.look, rng)
        return build_workflow(profile, item, prompt, seed=attempt_seed(item.seed, attempt))

    return build


def extract_scene_prompt(
    graph: object, roles: Mapping[str, Any] | None = None
) -> ScenePrompt | None:
    """Read the exact prompt, negative prompt and seed from an assembled graph.

    The values are taken from the role-mapped nodes that ComfyUI actually
    executes: the prompt role carries the scene prompt, the optional negative
    role the negative prompt and the sampler role the attempt seed. A graph
    without a usable prompt or seed yields ``None`` instead of guessed values.

    Args:
        graph: Assembled ComfyUI graph.
        roles: Optional role map overriding the shared JSON roles.

    Returns:
        Prompt values of the graph, or ``None`` when the graph is incomplete.
    """
    if not isinstance(graph, dict):
        return None
    role_map = resolve_roles("video", roles)
    prompt = _node_text(graph, role_map["prompt"])
    if prompt is None or not prompt.strip():
        return None
    negative_node = role_map.get("negative")
    negative = _node_text(graph, negative_node) if negative_node is not None else None
    if negative is not None and not negative.strip():
        negative = None
    seed = _node_seed(graph, role_map["sampler"])
    if seed is None:
        return None
    return ScenePrompt(prompt=prompt, negative_prompt=negative, seed=seed)


def _scene_from_history(
    history: object, roles: Mapping[str, Any] | None = None
) -> ScenePrompt | None:
    """Read scene values from a ComfyUI history item's stored prompt graph."""
    if not isinstance(history, dict):
        return None
    return _scene_from_graph_candidate(history.get("prompt"), roles)


def _scene_from_graph_candidate(
    value: object, roles: Mapping[str, Any] | None = None
) -> ScenePrompt | None:
    """Extract scene values from a graph or a ComfyUI prompt wrapper."""
    scene = extract_scene_prompt(value, roles)
    if scene is not None:
        return scene
    if isinstance(value, list) and len(value) > 2:
        scene = extract_scene_prompt(value[2], roles)
        if scene is not None:
            return scene
    if isinstance(value, dict):
        nested = value.get("prompt")
        if nested is not None and nested is not value:
            return _scene_from_graph_candidate(nested, roles)
    return None


def _node_text(graph: dict[str, Any], node_id: str) -> str | None:
    """Return the raw text input of one graph node when it is a string."""
    inputs = _node_inputs(graph, node_id)
    if inputs is None:
        return None
    value = inputs.get("text")
    return value if isinstance(value, str) else None


def _node_seed(graph: dict[str, Any], node_id: str) -> int | None:
    """Return the integer seed input of one graph node when it is valid."""
    inputs = _node_inputs(graph, node_id)
    if inputs is None:
        return None
    value = inputs.get("seed")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        seed = int(value)
    except ValueError:
        return None
    return seed if seed >= 0 else None


def _node_inputs(graph: dict[str, Any], node_id: str) -> dict[str, Any] | None:
    """Return the inputs mapping of one graph node when present."""
    node = graph.get(node_id)
    if not isinstance(node, dict):
        return None
    inputs = node.get("inputs")
    return inputs if isinstance(inputs, dict) else None


def _update(graph: dict[str, Any], node_id: str, values: dict[str, Any]) -> None:
    """Merge *values* into the inputs of one node."""
    try:
        inputs = graph[node_id]["inputs"]
    except (KeyError, TypeError) as ex:
        raise ProfileError(f"в workflow нет узла {node_id}: {ex}") from ex
    if not isinstance(inputs, dict):
        raise ProfileError(f"у узла {node_id} в workflow нет словаря inputs")
    inputs.update(values)
