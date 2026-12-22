"""Plan and ComfyUI graph of one overlay batch.

The plan is deterministic: the same prompts always give the same seeds and
file names, so a rerun after a crash continues the same batch instead of
producing a second set of clips. The graph is the shared overlay graph
without the audio branch; only size, prompt, seed, frame rate and output
prefix are edited.
"""

from __future__ import annotations

import copy
import hashlib
import random
from collections.abc import Callable, Mapping
from typing import Any

from content_factory.schemas.generator.overlay import OverlayPlan, OverlayPlanItem, OverlayProfile
from content_factory.services.generator.plan import (
    _jitter_frames,
    _unique_seeds,
    attempt_seed,
)
from content_factory.services.generator.workflow import _update
from content_factory.services.generator.workflow_roles import resolve_roles


def _overlay_roles(profile: OverlayProfile, roles: Mapping[str, Any] | None) -> dict[str, str]:
    """Resolve explicit roles, roles stored on the profile, or shared data."""
    if roles is not None:
        return resolve_roles("overlay", roles)
    embedded = getattr(profile, "workflow_roles", None)
    if embedded is not None:
        return resolve_roles("overlay", embedded)
    embedded = getattr(profile, "roles", None)
    if embedded is not None:
        return resolve_roles("overlay", embedded)
    return resolve_roles("overlay")


def plan_overlay(profile: OverlayProfile, run_id: str) -> OverlayPlan:
    """Build the deterministic plan of an overlay profile.

    Args:
        profile: Loaded overlay profile.
        run_id: Identifier of the run used in reports and the server journal.

    Returns:
        One item per prompt with a unique seed and a stable file name.
    """
    randomizer = random.Random(_seed_from(profile.prompts))
    seeds = _unique_seeds(profile.count, randomizer)
    items = tuple(
        OverlayPlanItem(
            seq=index,
            filename=f"{profile.slug}_{index:03d}.mp4",
            prompt=profile.prompts[index - 1],
            seed=seeds[index - 1],
            frames=_jitter_frames(profile.frames, profile.frames_jitter, randomizer),
        )
        for index in range(1, profile.count + 1)
    )
    return OverlayPlan(
        profile=profile.name,
        run_id=run_id,
        width=profile.width,
        height=profile.height,
        fps=profile.fps,
        items=items,
        seconds=profile.seconds,
        max_cost=profile.max_cost,
    )


def build_overlay_workflow(
    profile: OverlayProfile,
    item: OverlayPlanItem,
    seed: int,
    roles: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the ComfyUI graph of one overlay clip.

    Node IDs come from the role map (explicit, profile data or the packaged
    shared overlay roles); the optional negative role is absent from
    templates without a negative branch.

    Args:
        profile: Loaded overlay profile with the shared graph.
        item: Planned clip with prompt, length and file name.
        seed: Seed of this attempt.
        roles: Optional role map overriding the shared JSON roles.

    Returns:
        Fresh graph ready to post to ComfyUI.

    Raises:
        ProfileError: The shared graph has no edited node, lacks a required
            role or its inputs are not an object.
    """
    role_map = _overlay_roles(profile, roles)
    graph: dict[str, Any] = copy.deepcopy(dict(profile.workflow))
    _update(
        graph,
        role_map["video_latent"],
        {"width": profile.width, "height": profile.height, "length": item.frames},
    )
    _update(graph, role_map["prompt"], {"text": item.prompt})
    negative_node = role_map.get("negative")
    if profile.negative_prompt and negative_node is not None and negative_node in graph:
        _update(graph, negative_node, {"text": profile.negative_prompt})
    sampler: dict[str, Any] = {"seed": seed}
    if profile.cfg is not None:
        sampler["cfg"] = profile.cfg
    _update(graph, role_map["sampler"], sampler)
    _update(graph, role_map["conditioning"], {"frame_rate": profile.fps})
    _update(
        graph,
        role_map["output"],
        {
            "frame_rate": profile.fps,
            "filename_prefix": item.filename.removesuffix(".mp4"),
            "save_metadata": False,
        },
    )
    return graph


def overlay_builder(profile: OverlayProfile) -> Callable[[OverlayPlanItem, int], dict[str, Any]]:
    """Return a builder that gives every attempt a new seed."""

    def build(item: OverlayPlanItem, attempt: int) -> dict[str, Any]:
        return build_overlay_workflow(profile, item, attempt_seed(item.seed, attempt))

    return build


def _seed_from(prompts: tuple[str, ...]) -> int:
    """Derive a stable random seed from the prompt list."""
    digest = hashlib.sha256("\n".join(prompts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


__all__ = ["build_overlay_workflow", "overlay_builder", "plan_overlay"]
