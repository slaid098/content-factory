"""Cube batch contract, registry and pure local cubes."""

from content_factory.services.cubes.clef import ClefCube
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.llm import LlmCube
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.cubes.runner import enqueue_items, run_step_pass
from content_factory.services.cubes.server import ServerCube
from content_factory.services.cubes.service import (
    CubeError,
    CubePermanentError,
    CubeRegistry,
    CubeTransientError,
    available,
    default_registry,
    register,
    reset,
    resolve,
    run_batch,
    run_cube,
)

__all__ = (
    "ClefCube", "ComfyCube", "CubeError", "CubePermanentError",
    "CubeRegistry", "CubeTransientError", "DownloadCube", "LlmCube",
    "ServerCube", "available", "default_registry", "enqueue_items",
    "plan_variants", "read_variants", "register", "reset", "resolve",
    "run_batch", "run_cube", "run_step_pass",
)  # fmt: skip
