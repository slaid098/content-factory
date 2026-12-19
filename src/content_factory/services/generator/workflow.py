"""ComfyUI graph assembly: dimensions, prompt, seed and output node."""

from __future__ import annotations

import copy
import random
import threading
from collections.abc import Callable
from typing import Any

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.prompt import ScenePrompt
from content_factory.services.generator import profiles
from content_factory.services.generator.plan import _PlannedItem, attempt_seed
from content_factory.services.generator.profiles import _Profile

_VIDEO_LATENT_NODE = "5"
_AUDIO_LATENT_NODE = "6"
_PROMPT_NODE = "8"
_NEGATIVE_NODE = "9"
_CONDITIONING_NODE = "10"
_SAMPLER_NODE = "11"
_OUTPUT_NODE = "15"


def build_workflow(
    profile: _Profile,
    item: _PlannedItem,
    prompt: str,
    seed: int | None = None,
) -> dict[str, Any]:
    """Build the graph of one video from the profile template.

    Both latent nodes receive the same length: a desynchronized video and
    audio latent gives a broken file. The sampler receives *seed* or, when it
    is absent, the planned seed; the output node receives the file prefix and
    frame rate.

    Args:
        profile: Loaded profile with the graph template.
        item: Planned video with seed, length and file name.
        prompt: Final scene prompt.
        seed: Seed of this generation attempt; defaults to ``item.seed``.

    Returns:
        Fresh graph ready to be posted to ComfyUI.

    Raises:
        ProfileError: The template lacks one of the required nodes.
    """
    graph: dict[str, Any] = copy.deepcopy(dict(profile.workflow))
    prefix = item.filename.removesuffix(".mp4")
    _update(
        graph,
        _VIDEO_LATENT_NODE,
        {"width": profile.width, "height": profile.height, "length": item.frames},
    )
    _update(
        graph,
        _AUDIO_LATENT_NODE,
        {"frames_number": item.frames, "frame_rate": profile.fps},
    )
    _update(graph, _PROMPT_NODE, {"text": prompt})
    negative = profile.negative_prompt
    if negative:
        _update(graph, _NEGATIVE_NODE, {"text": negative})
    sampler: dict[str, Any] = {"seed": item.seed if seed is None else seed}
    if profile.cfg is not None:
        sampler["cfg"] = profile.cfg
    _update(graph, _SAMPLER_NODE, sampler)
    _update(graph, _CONDITIONING_NODE, {"frame_rate": profile.fps})
    _update(
        graph,
        _OUTPUT_NODE,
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


def extract_scene_prompt(graph: object) -> ScenePrompt | None:
    """Read the exact prompt, negative prompt and seed from an assembled graph.

    The values are taken from the nodes that ComfyUI actually executes: node
    ``8`` carries the scene prompt, node ``9`` the optional negative prompt and
    node ``11`` the attempt seed. A graph without a usable prompt or seed
    yields ``None`` instead of guessed values.

    Args:
        graph: Assembled ComfyUI graph.

    Returns:
        Prompt values of the graph, or ``None`` when the graph is incomplete.
    """
    if not isinstance(graph, dict):
        return None
    prompt = _node_text(graph, _PROMPT_NODE)
    if prompt is None or not prompt.strip():
        return None
    negative = _node_text(graph, _NEGATIVE_NODE)
    if negative is not None and not negative.strip():
        negative = None
    seed = _node_seed(graph, _SAMPLER_NODE)
    if seed is None:
        return None
    return ScenePrompt(prompt=prompt, negative_prompt=negative, seed=seed)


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
